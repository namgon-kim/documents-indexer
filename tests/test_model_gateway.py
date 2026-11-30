"""Contract 1.10 model decision rules 1–5, 1.7 DataPolicy combination, ModelUsage, limits (plan F-06 gateway)."""
import logging

import httpx
import pytest
from indexer.contract.common import DataPolicy
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.model_gateway.decision import validate_selection
from indexer.model_gateway.embedding import embedding_contract, legacy_compatibility
from indexer.model_gateway.gateway import ModelCall
from indexer.model_gateway.policy import combine_input_policy
from indexer.model_registry.errors import ModelError

from tests.support.models import ALLOWED, DENIED, SECRET, make_world, model, provider
from tests.support.store_data import ADMIN

A, Q, E = TaskType.ANSWER_GENERATION, TaskType.QUERY_REWRITE, TaskType.EMBEDDING


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    s = w.service
    s.put_provider(provider("ext"), credential=SECRET)
    s.put_provider(provider("loc", data_location="local", base_url="http://llm.internal/v1"))
    for model_id, provider_id in (("ext-1", "ext"), ("ext-2", "ext"), ("loc-1", "loc"), ("loc-2", "loc")):
        s.put_model(model(model_id, provider_id))
    s.put_model(model("emb-ext", "ext", "embedding"))
    s.put_model(model("emb-loc", "loc", "embedding"))
    s.put_task_default(A, "ext-1", ["ext-2", "loc-1"], ADMIN, None)
    s.put_task_default(E, "emb-ext", ["emb-loc"], ADMIN, None)
    return w


def call(task=A, policy=ALLOWED, **changes):
    return ModelCall(task_type=task, data_policy=policy, **changes)


def decided(world, **changes):
    decision = world.gateway().decide(call(**changes))
    return decision.model.model_id, decision.selected_by


def rejected(world, gateway=None, **changes):
    with pytest.raises(ModelError) as caught:
        (gateway or world.gateway()).decide(call(**changes))
    return caught.value.error


# Rule 1: candidate order ---------------------------------------------------------------------------------

def test_1_10_rule1_request_then_document_then_default(world):
    assert decided(world) == ("ext-1", "task_default")
    assert decided(world, document_selection={A: ["loc-2"]}) == ("loc-2", "document")
    assert decided(world, request_selection={A: ["loc-1"]}, document_selection={A: ["loc-2"]}) == ("loc-1", "request")


def test_1_10_rule1_fallbacks_in_order_for_default_only(world):
    world.service.set_model_enabled("ext-1", False)
    assert decided(world) == ("ext-2", "fallback")
    world.service.set_model_enabled("ext-2", False)
    assert decided(world) == ("loc-1", "fallback")


# Rule 2/3: explicit selection is never substituted -------------------------------------------------------

@pytest.mark.parametrize("prepare, selection, code", [
    (lambda s: s.set_model_enabled("loc-1", False), "loc-1", "MODEL_UNAVAILABLE"),
    (lambda s: s.set_provider_enabled("loc", False), "loc-1", "MODEL_UNAVAILABLE"),
    (lambda s: None, "emb-loc", "MODEL_TYPE_MISMATCH"),
    (lambda s: None, "missing", "MODEL_NOT_FOUND"),
])
def test_1_10_rule3_explicit_failure_rejects_without_substitute(world, prepare, selection, code):
    prepare(world.service)
    error = rejected(world, request_selection={A: [selection]})
    assert error.code == code and error.details["rule"] == 3 and error.details["selected_by"] == "request"
    assert "deferred" not in error.details


def test_1_10_rule3_explicit_external_model_refused_when_external_transfer_denied(world):
    error = rejected(world, request_selection={A: ["ext-2"]}, policy=DENIED)
    assert error.code == "EXTERNAL_PROCESSING_DISABLED" and error.category == "policy_denied"


def test_1_10_rule3_document_selection_during_processing_is_deferred(world):
    world.service.set_model_enabled("loc-2", False)
    error = rejected(world, document_selection={A: ["loc-2"]}, phase="processing")
    assert error.code == "MODEL_UNAVAILABLE" and error.details["deferred"] is True


# Rule 2/4: policy and data_location on defaults -----------------------------------------------------------

def test_1_10_rule2_external_denied_skips_external_defaults(world):
    assert decided(world, policy=DENIED) == ("loc-1", "fallback")
    world.service.set_model_enabled("loc-1", False)
    error = rejected(world, policy=DENIED)
    assert error.code == "EXTERNAL_PROCESSING_DISABLED" and error.details["rule"] == 4


def test_1_10_rule4_no_candidate_or_no_default(world):
    for model_id in ("ext-1", "ext-2", "loc-1"):
        world.service.set_model_enabled(model_id, False)
    assert rejected(world).code == "MODEL_UNAVAILABLE"
    error = rejected(world, task=Q)
    assert error.code == "MODEL_UNAVAILABLE" and error.details["rule"] == 4


def test_1_10_rule2_open_breaker_moves_to_next_candidate_only_for_defaults(world):
    gateway = world.gateway()
    gateway.breaker.failure("ext/ext-1")
    gateway.breaker.failure("ext/ext-1")
    assert gateway.decide(call()).model.model_id == "ext-2"
    error = rejected(world, gateway, request_selection={A: ["ext-1"]})
    assert error.code == "DEPENDENCY_UNAVAILABLE" and error.retryable
    world.tick[0] = 11  # cooldown over: one trial call is allowed
    assert gateway.decide(call()).model.model_id == "ext-1"


# Rule 5: embedding ----------------------------------------------------------------------------------------

def test_1_10_rule5_embedding_explicit_models_each_checked_and_default_has_no_fallback(world):
    gateway = world.gateway()
    decisions = gateway.decide_embeddings(call(E, request_selection={E: ["emb-ext", "emb-loc"]}))
    assert [item.model.model_id for item in decisions] == ["emb-ext", "emb-loc"]
    with pytest.raises(ModelError) as caught:
        gateway.decide_embeddings(call(E, DENIED, request_selection={E: ["emb-ext", "emb-loc"]}))
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED"
    with pytest.raises(ModelError) as caught:  # the fallback would be another embedding space
        gateway.decide_embeddings(call(E, DENIED))
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED"
    assert [item.model.model_id for item in gateway.decide_embeddings(call(E))] == ["emb-ext"]


def test_1_10_selection_task_types_per_request():
    validate_selection({TaskType.LAYOUT_ANALYSIS: ["p"], E: ["a", "b"]}, "upload")
    validate_selection({A: ["m"], E: ["a"]}, "question")
    for selection, kind in (({TaskType.SECURITY_ASSESSMENT: ["m"]}, "question"), ({A: ["m"]}, "upload"),
                            ({A: ["m", "n"]}, "question"), ({E: []}, "question")):
        with pytest.raises(ModelError) as caught:
            validate_selection(selection, kind)
        assert caught.value.code == "INVALID_REQUEST"


# DataPolicy combination (contract 1.7) --------------------------------------------------------------------

def test_1_7_policy_combines_request_and_every_source_document():
    documents = {"d1": ALLOWED, "d2": DataPolicy(external_transfer="denied", policy_version="d2v")}
    lookup = lambda ids: {i: documents[i] for i in ids if i in documents}
    assert combine_input_policy(ALLOWED, [], lookup) == ALLOWED
    assert combine_input_policy(ALLOWED, ["d1"], lookup).external_transfer == "allowed"
    assert combine_input_policy(ALLOWED, ["d1", "d2"], lookup).external_transfer == "denied"
    assert combine_input_policy(DENIED, ["d1"], lookup).external_transfer == "denied"
    assert combine_input_policy(ALLOWED, ["d1", "gone"], lookup).external_transfer == "denied"  # fail closed
    first = combine_input_policy(ALLOWED, ["d1", "d2"], lookup)
    assert first == combine_input_policy(ALLOWED, ["d2", "d1", "d1"], lookup)  # order-independent version


def test_1_7_case10_denied_source_document_keeps_derived_input_from_external_models(world):
    """Confirmation case 10: content derived from a denied document is not sent to an external model."""
    gateway = world.gateway({"d1": ALLOWED, "d2": DataPolicy(external_transfer="denied", policy_version="x")})
    assert gateway.decide(call(source_document_ids=("d1",))).model.model_id == "ext-1"
    decision = gateway.decide(call(source_document_ids=("d1", "d2")))
    assert decision.model.model_id == "loc-1" and decision.policy.external_transfer == "denied"
    with pytest.raises(ModelError) as caught:
        gateway.decide(call(source_document_ids=("d2",), request_selection={A: ["ext-1"]}))
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED"


# Calls, ModelUsage, limits ---------------------------------------------------------------------------------

def test_1_10_invoke_records_model_usage_with_versions(world):
    sink = []
    gateway = world.gateway(usage_sink=lambda usage, c: sink.append(usage))
    world.http.responses["/chat/completions"] = [(200, {"choices": [{"message": {"content": "ok"}}]})]
    result = gateway.invoke(call(), lambda llm: llm.complete({"messages": []}, timeout=5))
    assert result.value["choices"][0]["message"]["content"] == "ok"
    sent = world.http.requests[-1]
    assert sent.headers["authorization"] == f"Bearer {SECRET}" and b'"model":"ext-1"' in sent.content
    usage = result.usage
    assert usage.model == ModelRef(model_id="ext-1", model_version=1) and usage.provider_id == "ext"
    assert usage.connection_version == 1 and usage.selected_by == "task_default"
    assert usage.settings_hash == world.service.get_model("ext-1").settings_hash and sink == [usage]


def test_1_10_throttling_backs_off_then_failures_open_the_breaker(world, caplog):
    caplog.set_level(logging.DEBUG)
    gateway = world.gateway()
    world.http.responses["/chat/completions"] = [(429, {}), (200, {"choices": []})]
    gateway.invoke(call(), lambda llm: llm.complete({}, timeout=5))
    assert world.sleeps == [0.5]
    world.http.responses["/chat/completions"] = [(503, {"error": "down"})]
    for _ in range(2):
        with pytest.raises(ModelError) as caught:
            gateway.invoke(call(request_selection={A: ["ext-1"]}), lambda llm: llm.complete({}, timeout=5))
        assert caught.value.code == "DEPENDENCY_UNAVAILABLE"
        for text in (str(caught.value), caught.value.error.model_dump_json(), repr(caught.value.__cause__)):
            assert SECRET not in text
    assert gateway.decide(call()).model.model_id == "ext-2"  # breaker open → next default candidate
    world.http.responses["/chat/completions"] = [(400, {"error": "rejected"})]
    with pytest.raises(httpx.HTTPStatusError):  # a rejected request reaches the caller unchanged
        gateway.invoke(call(request_selection={A: ["loc-1"]}), lambda llm: llm.complete({}, timeout=5))
    assert SECRET not in caplog.text


def test_1_10_missing_credential_is_unavailable_without_value(world):
    (world.secrets_dir / "provider-ext").unlink()
    with pytest.raises(ModelError) as caught:
        world.gateway().invoke(call(), lambda llm: llm.complete({}, timeout=5))
    assert caught.value.code == "MODEL_UNAVAILABLE"


# Embedding space identity and version-fixed calls -----------------------------------------------------------

def test_1_10_embedding_contract_and_version_fixed_query_encoder(world):
    gateway = world.gateway()
    old = gateway.decide_embeddings(call(E))[0]
    space = gateway.embedding_contract(old)
    batch_only = world.service.put_model(model("emb-ext", "ext", "embedding", settings={
        **old.model.settings, "batch_size": 16}))
    assert batch_only.model_version == 2
    assert embedding_contract(old.provider, batch_only) == space  # batch size does not change vectors
    changed = world.service.put_model(model("emb-ext", "ext", "embedding", settings={
        **old.model.settings, "query_model": "query-2"}))
    assert embedding_contract(old.provider, changed) != space
    pinned = gateway.pinned(call(E), ModelRef(model_id="emb-ext", model_version=1), 1, space)
    assert pinned.model.settings["query_model"] == "query" and pinned.usage().model.model_version == 1
    world.http.responses["/embeddings"] = [(200, {"model": "query", "data": [{"index": 0, "embedding": [1, 0, 0]}]})]
    result = gateway.run(pinned, call(E), lambda adapter: adapter.embed(["질문"], query=True))
    assert result.value == [[1, 0, 0]] and result.usage.model.model_version == 1
    with pytest.raises(ModelError) as caught:
        gateway.pinned(call(E), ModelRef(model_id="emb-ext", model_version=3), 1, space)
    assert caught.value.error.details["reason"] == "embedding_contract_mismatch"
    world.service.set_model_enabled("emb-ext", False)
    with pytest.raises(ModelError) as caught:  # a pinned call does not bypass disabling
        gateway.pinned(call(E), ModelRef(model_id="emb-ext", model_version=1), 1, space)
    assert caught.value.code == "MODEL_UNAVAILABLE"


def test_1_10_search_embeds_each_space_separately_without_substitution(world):
    gateway = world.gateway()
    decisions = gateway.decide_embeddings(call(E, request_selection={E: ["emb-ext", "emb-loc"]}))
    world.http.responses["/embeddings"] = [(200, {"model": "query", "data": [{"index": 0, "embedding": [0, 1, 0]}]})]

    def handler(request):
        if request.url.host == "llm.internal":
            return httpx.Response(503, json={})
        return world.http.handler(request)
    world.adapters.client = httpx.Client(transport=httpx.MockTransport(handler))
    results = gateway.embed_with(decisions, call(E), ["질문"], query=True)
    ext, loc = (results[gateway.embedding_contract(item)] for item in decisions)
    assert ext.value == [[0, 1, 0]] and isinstance(loc, ModelError) and loc.code == "DEPENDENCY_UNAVAILABLE"


def test_1_10_legacy_embedding_profile_compatibility(world):
    decision = world.gateway().decide_embeddings(call(E))[0]
    import hashlib

    from indexer.embedding_input import PREPROCESSING_VERSION
    legacy = {"profile_id": "old-id", "document_model": "doc", "query_model": "query", "dimensions": 3,
              "endpoint_sha256": hashlib.sha256(b"https://ext.example/v1").hexdigest(),
              "adapter": "indexer.dense_index.EmbeddingClient", "representation": "chunk-text-v1",
              "preprocessing": PREPROCESSING_VERSION, "distance": "cosine"}
    assert legacy_compatibility(legacy, decision.provider, decision.model) == ("unknown", ["max_input_bytes"])
    assert legacy_compatibility(legacy, decision.provider, decision.model, max_input_bytes_used=3800) == (
        "compatible", [])
    assert legacy_compatibility(legacy | {"dimensions": 4}, decision.provider, decision.model,
                                max_input_bytes_used=3800) == ("incompatible", ["dimensions"])
