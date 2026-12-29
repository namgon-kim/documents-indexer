"""Contract 1.10 model decision rules 1–5, 1.7 DataPolicy combination, ModelUsage, limits (plan F-06 gateway)."""
import logging
import threading

import httpx
import pytest
from indexer.contract.common import DataPolicy
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.model_gateway.decision import validate_selection
from indexer.model_gateway.embedding import embedding_contract
from indexer.model_gateway.gateway import ModelCall
from indexer.model_gateway.limits import CircuitBreaker
from indexer.model_gateway.policy import combine_input_policy, store_document_policies
from indexer.model_registry.errors import ModelError
from indexer.model_registry.service import ModelRegistryService
from indexer.store.registration import register_document

from tests.support.contract_suite import implementations
from tests.support.models import ALLOWED, DENIED, SECRET, make_world, model, provider
from tests.support.store_data import ADMIN, USER, meta
from tests.support.stores import memory_stores, postgres_stores

A, Q, E = TaskType.ANSWER_GENERATION, TaskType.QUERY_REWRITE, TaskType.EMBEDDING
stores = implementations(memory=memory_stores, postgres=postgres_stores)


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
    s.put_task_default(E, "emb-ext", [], ADMIN, None)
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
    # The service refuses such a list, so it is put into the store directly: the gateway must not use it either.
    stored = world.service.task_default(E)
    world.service.store.put_task_defaults(stored.model_copy(update={"fallback_model_ids": ["emb-loc"]}),
                                          stored.updated_at)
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
    reference = world.service.provider("ext").credential_ref
    (world.secrets_dir / reference.removeprefix("file:")).unlink()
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



# Review fixes R06, R07, R09, R13 --------------------------------------------------------------------------

def test_1_7_run_rechecks_the_input_policy_right_before_the_call(world):
    """R06: a decision made for other input (or before a policy change) is not used for a denied input."""
    policies = {"d1": ALLOWED, "d2": DataPolicy(external_transfer="denied", policy_version="x")}
    gateway = world.gateway(policies)
    decision = gateway.decide(call(source_document_ids=("d1",)))
    assert decision.provider.data_location == "external"
    sent = len(world.http.requests)
    with pytest.raises(ModelError) as caught:
        gateway.run(decision, call(source_document_ids=("d1", "d2")), lambda llm: llm.complete({}, timeout=5))
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED"
    assert caught.value.error.details["reason"] == "call_policy_mismatch"
    policies["d1"] = DataPolicy(external_transfer="denied", policy_version="changed")  # changed after deciding
    with pytest.raises(ModelError) as caught:
        gateway.run(decision, call(source_document_ids=("d1",)), lambda llm: llm.complete({}, timeout=5))
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED" and len(world.http.requests) == sent
    with pytest.raises(ModelError) as caught:  # a decision of another task type
        gateway.run(decision, call(Q), lambda llm: llm.complete({}, timeout=5))
    assert caught.value.code == "INVALID_REQUEST"
    local = gateway.decide(call(source_document_ids=("d1",)))
    assert local.provider.data_location == "local"  # local connections may take denied input
    world.http.responses["/chat/completions"] = [(200, {"choices": []})]
    assert gateway.run(local, call(source_document_ids=("d1",)), lambda llm: llm.complete({}, timeout=5)).value


def test_1_7_deleted_source_document_counts_as_denied(stores):
    """R06: `store_document_policies` leaves deleted documents out (fail closed)."""
    register_document(stores.db, stores.documents, stores.security, meta("d1", owner=USER))
    lookup = store_document_policies(stores.documents)
    assert combine_input_policy(ALLOWED, ["d1"], lookup).external_transfer == "allowed"
    stores.documents.mark_deleted("d1", USER)
    assert lookup(["d1"]) == {}
    assert combine_input_policy(ALLOWED, ["d1"], lookup).external_transfer == "denied"


def test_1_10_rule5_errors_of_one_space_do_not_stop_the_others(world):
    """R07: invalid input/response (ValueError) and rejected requests (HTTPStatusError) become contract errors
    of that space only."""
    gateway = world.gateway()
    decisions = gateway.decide_embeddings(call(E, request_selection={E: ["emb-ext", "emb-loc"]}))
    ok = {"model": "query", "data": [{"index": 0, "embedding": [0, 1, 0]}]}
    for local_reply, code in (({"model": "query", "data": [{"index": 0, "embedding": [1, 0]}]}, "INVALID_REQUEST"),
                              ({"error": "bad"}, "INVALID_REQUEST")):
        def handler(request, local_reply=local_reply):
            if request.url.host == "llm.internal":
                status = 400 if "error" in local_reply else 200
                return httpx.Response(status, json=local_reply)
            return httpx.Response(200, json=ok)
        world.adapters.client = httpx.Client(transport=httpx.MockTransport(handler))
        results = gateway.embed_with(decisions, call(E), ["질문"], query=True)
        ext, loc = (results[gateway.embedding_contract(item)] for item in decisions)
        assert ext.value == [[0, 1, 0]] and isinstance(loc, ModelError) and loc.code == code
    results = gateway.embed_with(decisions, call(E), ["가" * 5000], query=True)  # over max_input_bytes everywhere
    assert all(isinstance(value, ModelError) and value.code == "INVALID_REQUEST" for value in results.values())


def test_1_10_half_open_breaker_allows_one_trial_at_a_time():
    """R09: the trial permission is taken atomically; concurrent callers are refused while it runs."""
    now = [0.0]
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=10, clock=lambda: now[0])
    breaker.failure("k")
    assert breaker.acquire("k") == "refused"
    now[0] = 11
    barrier, permits = threading.Barrier(8), []

    def take():
        barrier.wait()
        permits.append(breaker.acquire("k"))
    threads = [threading.Thread(target=take) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(permits) == ["refused"] * 7 + ["trial"] and breaker.is_open("k")
    breaker.release("k")  # ended without a verdict
    assert breaker.acquire("k") == "trial"
    breaker.success("k")
    assert breaker.acquire("k") == "call" and not breaker.is_open("k")


def test_1_10_unexpected_error_in_a_trial_call_does_not_leave_the_breaker_stuck(world):
    """R09: a non-provider exception ends the trial (finally) without counting as a provider failure."""
    gateway = world.gateway()
    world.http.responses["/chat/completions"] = [(503, {})]
    for _ in range(2):
        with pytest.raises(ModelError):
            gateway.invoke(call(request_selection={A: ["ext-1"]}), lambda llm: llm.complete({}, timeout=5))
    assert gateway.breaker.is_open("ext/ext-1")
    world.tick[0] = 11
    decision = gateway.decide(call(request_selection={A: ["ext-1"]}))

    def broken(llm):
        raise KeyError("caller bug")
    with pytest.raises(KeyError):
        gateway.run(decision, call(), broken)
    assert not gateway.breaker.is_open("ext/ext-1")  # the next call may try again
    world.http.responses["/chat/completions"] = [(200, {"choices": []})]
    gateway.run(decision, call(), lambda llm: llm.complete({}, timeout=5))
    assert gateway.breaker.acquire("ext/ext-1") == "call"


def test_1_10_rule4_error_names_the_causes_and_request_only_restriction(world):
    """R13: selection failures carry their causes; only a restriction added by the request is request-only."""
    S = TaskType.SECURITY_ASSESSMENT
    gateway = world.gateway({"doc": ALLOWED, "denied-doc": DataPolicy(external_transfer="denied",
                                                                       policy_version="d")})
    error = rejected(world, task=S)
    assert error.code == "MODEL_UNAVAILABLE" and error.details["causes"] == "NO_TASK_DEFAULT"
    world.service.put_task_default(S, "ext-1", ["loc-1"], ADMIN, None)
    query = call(S, DENIED, source_document_ids=("doc",))
    world.service.set_model_enabled("loc-1", False)
    with pytest.raises(ModelError) as caught:
        gateway.decide(query)
    assert caught.value.code == "EXTERNAL_PROCESSING_DISABLED"
    assert caught.value.error.details["causes"] == "EXTERNAL_PROCESSING_DISABLED,MODEL_UNAVAILABLE"
    assert gateway.request_only_restriction(query)  # the document alone could use ext-1
    assert not gateway.request_only_restriction(call(S, DENIED, source_document_ids=("denied-doc",)))
    world.service.set_model_enabled("ext-1", False)  # every candidate disabled: a real failure
    assert not gateway.request_only_restriction(query)
    world.service.set_model_enabled("ext-1", True)
    world.service.put_model(model("ext-1", "ext", capabilities=["text_generation"]))  # capability missing
    with pytest.raises(ModelError) as caught:
        gateway.decide(call(S, ALLOWED, source_document_ids=("doc",)))
    assert caught.value.error.details["causes"] == "MODEL_TYPE_MISMATCH,MODEL_UNAVAILABLE"
    assert not gateway.request_only_restriction(query)


def test_1_10_rule5_adapter_construction_failure_is_that_spaces_error(stores, tmp_path):
    """R07-1: settings the adapter cannot be built from (e.g. changed in the store, bypassing registration)
    are that space's contract error; the other spaces still run."""
    world = make_world(tmp_path)
    service = ModelRegistryService(stores.registry, world.adapters, world.service.secrets,
                                   secret_writer=world.service.secret_writer, clock=world.clock.now)
    service.put_provider(provider("ext"), credential=SECRET)
    service.put_provider(provider("loc", data_location="local", base_url="http://llm.internal/v1"))
    service.put_model(model("emb-ext", "ext", "embedding"))
    good = service.put_model(model("emb-loc", "loc", "embedding"))
    world.service = service
    gateway = world.gateway()
    world.http.responses["/embeddings"] = [(200, {"model": "query", "data": [{"index": 0, "embedding": [0, 1, 0]}]})]
    for broken in ({k: v for k, v in good.settings.items() if k != "dimension_count"},  # KeyError
                   good.settings | {"dimension_count": "three"}):  # ValueError
        stores.registry.put_model(good.model_copy(update={"settings": broken}))
        decisions = gateway.decide_embeddings(call(E, request_selection={E: ["emb-ext", "emb-loc"]}))
        results = gateway.embed_with(decisions, call(E), ["질문"], query=True)
        ext, loc = (results[gateway.embedding_contract(item)] for item in decisions)
        assert ext.value == [[0, 1, 0]]
        assert isinstance(loc, ModelError) and loc.code == "MODEL_UNAVAILABLE"
        assert loc.error.details == {"model_id": "emb-loc", "reason": "adapter_settings_rejected"}
        with pytest.raises(ModelError) as caught:  # the single-model path converts it the same way
            gateway.run(decisions[1], call(E), lambda adapter: adapter.embed(["질문"]))
        assert caught.value.code == "MODEL_UNAVAILABLE"
