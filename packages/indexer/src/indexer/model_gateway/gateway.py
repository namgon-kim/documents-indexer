"""`model_gateway`: the single path for model calls (contract 1.10, 1.7, 11.1; plan F-06).

A caller passes the task type, its request policy, the source documents of the input and any model
selection. The gateway combines the policies, applies the decision rules, resolves the credential, calls the
adapter under the provider's concurrency cap and the model's circuit breaker, and returns the result with
the `ModelUsage` to record. Callers never see providers, credentials or adapters' connection details.

Question-path input must already have passed access judgment and pre-delivery assessment (contract 4.9);
the gateway only enforces the external-transfer policy of that input's source documents.
"""
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TypeVar

import httpx

from indexer.contract.common import DataPolicy, DocumentId
from indexer.contract.documents import PageOcr
from indexer.contract.model_refs import ModelRef, ModelSelection, ModelUsage, TaskType
from indexer.contract.model_registry import ModelType, PageOcrSupport
from indexer.model_gateway.adapters.catalog import CONSTRUCTION_ERRORS, ProviderAdapters
from indexer.model_gateway.decision import Decision, Phase, RegistryView, check, decide, decide_all
from indexer.model_gateway.embedding import embedding_contract
from indexer.model_gateway.limits import CircuitBreaker, ProviderLimiter
from indexer.model_gateway.policy import DocumentPolicies, combine_input_policy
from indexer.model_registry.errors import ModelError, model_error
from indexer.model_registry.secrets import SecretUnavailable
from indexer.model_registry.service import ModelRegistryService

T = TypeVar("T")
LOG = logging.getLogger(__name__)


_TOO_LONG = re.compile(r"too long|too many tokens|maximum context|context length|max(imum)?[ _]?(input|sequence|token)|"
                       r"token limit|exceeds? the (maximum|limit)|input length", re.IGNORECASE)


def input_too_long(error: BaseException) -> bool:
    """A provider's refusal of an input for its length (HTTP 400/413/422 whose message says so)."""
    if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code not in (400, 413, 422):
        return False
    try:
        text = error.response.text
    except Exception:  # noqa: BLE001 - an unreadable body is not a length error
        return False
    return bool(_TOO_LONG.search(text or ""))


@dataclass(frozen=True)

class ModelCall:
    """One model call's inputs to the decision (internal call interface, contract 11.1)."""
    task_type: TaskType
    data_policy: DataPolicy
    source_document_ids: tuple[DocumentId, ...] = ()
    request_selection: ModelSelection | None = None
    document_selection: ModelSelection | None = None
    phase: Phase = "request"


@dataclass(frozen=True)
class EmbeddingSpaceInfo:
    """What a caller indexing or querying a space needs, without provider details (contract 4.2, 4.4)."""
    embedding_contract: str
    embedding_model_id: str
    model: ModelRef
    connection_version: int
    dimension_count: int
    max_input_bytes: int | None  # the model's input limit (UTF-8 bytes); None: not limited


@dataclass(frozen=True)
class GatewayResult[V]:
    value: V
    usage: ModelUsage


@dataclass
class ModelGateway:
    registry: ModelRegistryService
    adapters: ProviderAdapters
    document_policies: DocumentPolicies
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    limiter: ProviderLimiter = field(default_factory=ProviderLimiter)
    usage_sink: Callable[[ModelUsage, ModelCall], None] | None = None

    def policy(self, call: ModelCall) -> DataPolicy:
        return combine_input_policy(call.data_policy, call.source_document_ids, self.document_policies)

    def _view(self) -> RegistryView:
        store = self.registry.store
        return RegistryView(get_model_with_provider=store.get_model_with_provider, spec=self.adapters.spec,
                            task_default=self.registry.task_default, breaker_open=self.breaker.is_open)

    def decide(self, call: ModelCall) -> Decision:
        return decide(call.task_type, policy=self.policy(call), view=self._view(), phase=call.phase,
                      request_selection=call.request_selection, document_selection=call.document_selection)

    def operator_page_ocr(self) -> PageOcr | None:
        """The operator default of the page reading, kept with the `layout_analysis` task default (contract 2.4)."""
        default = self.registry.task_default(TaskType.LAYOUT_ANALYSIS)
        return default.page_ocr if default is not None else None

    def page_ocr_support(self, decision: Decision) -> PageOcrSupport:
        """What the adapter declares about the page OCR of the decided model (nothing when it declares none)."""
        spec = self.adapters.spec(decision.provider.provider_kind)
        return (spec.page_ocr.get(decision.model.model_type) if spec is not None else None) or PageOcrSupport()

    def decide_embeddings(self, call: ModelCall) -> list[Decision]:
        """Rule 5: every selected embedding model (or the default one), each with its own space."""
        if call.task_type != TaskType.EMBEDDING:
            raise model_error("INVALID_REQUEST", "embedding decisions need the embedding task type")
        return decide_all(call.task_type, policy=self.policy(call), view=self._view(), phase=call.phase,
                          request_selection=call.request_selection, document_selection=call.document_selection)

    def request_only_restriction(self, call: ModelCall) -> bool:
        """True when no model can be decided for `call` only because of its request policy: the decision
        fails, and the same call under its source documents' policies alone (request policy `allowed`) has a
        model. Security assessment uses this to keep a question's or direct read's restriction from being
        recorded as the document's assessment failure (contract 1.10 rule 4, 3.13). Any other cause —
        unregistered, disabled or unfit models, no default, the documents' own policy — gives False."""
        try:
            self.decide(call)
            return False
        except ModelError as error:
            if error.code != "EXTERNAL_PROCESSING_DISABLED" or call.data_policy.external_transfer != "denied":
                return False
        documents_only = replace(call, data_policy=DataPolicy(external_transfer="allowed",
                                                              policy_version=call.data_policy.policy_version))
        try:
            self.decide(documents_only)
        except ModelError:
            return False
        return True

    def embedding_contract(self, decision: Decision) -> str:
        return embedding_contract(decision.provider, decision.model)

    def embedding_space(self, decision: Decision) -> EmbeddingSpaceInfo:
        settings = decision.model.settings
        return EmbeddingSpaceInfo(
            self.embedding_contract(decision), decision.model.model_id,
            ModelRef(model_id=decision.model.model_id, model_version=decision.model.model_version),
            decision.provider.connection_version, int(settings["dimension_count"]),
            int(settings["max_input_bytes"]) if settings.get("max_input_bytes") else None)

    def embed_texts(self, decision: Decision, call: ModelCall, texts: list[str], *, query: bool = False
                    ) -> GatewayResult[list[list[float]]]:
        """Embeddings in the adapter's batch size under one call of the decided model; `query` selects the query
        encoder (documents and queries keep their own encoders, one batching rule).

        A provider rejecting an input as too long (`input_too_long`) is `INVALID_REQUEST` with
        `details.reason = "input_too_long"`, so the caller can split further instead of failing the space."""
        def operation(adapter) -> list[list[float]]:
            size = max(1, int(getattr(adapter, "batch_size", 24)))
            vectors: list[list[float]] = []
            for start in range(0, len(texts), size):
                vectors += adapter.embed(texts[start:start + size], query=query)
            return vectors
        try:
            return self.run(decision, call, operation)
        except httpx.HTTPStatusError as error:
            if input_too_long(error):
                raise model_error("INVALID_REQUEST", "the embedding provider rejected an input as too long",
                                  model_id=decision.model.model_id, reason="input_too_long") from error
            raise

    def embed_documents(self, decision: Decision, call: ModelCall, texts: list[str]) -> GatewayResult[list[list[float]]]:
        """Document embeddings (`embed_texts` with the document encoder)."""
        return self.embed_texts(decision, call, texts)

    def pinned(self, call: ModelCall, model_ref: ModelRef, connection_version: int,
               expected_embedding_contract: str | None = None, selected_by: str = "request") -> Decision:
        """A version-fixed decision (plan F-06 버전 고정 호출): the model version and connection version a
        snapshot or record refers to, not the latest settings. Current `enabled`, availability and policy
        still apply; an `embedding_contract` that differs from the expected one is refused."""
        store = self.registry.store
        model = store.get_model(model_ref)
        provider = store.get_provider(model.provider_id, connection_version) if model else None
        if model is not None and provider is None:
            raise model_error("PROVIDER_NOT_FOUND", "the referenced connection version is not registered")
        policy = self.policy(call)
        spec = self.adapters.spec(provider.provider_kind) if provider else None
        failed = check(call.task_type, model, provider, spec, policy, self.breaker.is_open)
        if failed:
            raise model_error(failed[0], failed[1], task_type=call.task_type.value, model_id=model_ref.model_id,
                              rule=3)
        decision = Decision(call.task_type, model, provider, selected_by, policy)
        if expected_embedding_contract is not None and self.embedding_contract(decision) != expected_embedding_contract:
            raise model_error("MODEL_UNAVAILABLE", "the model no longer matches the embedding space",
                              model_id=model_ref.model_id, reason="embedding_contract_mismatch")
        return decision

    def _verify_call(self, decision: Decision, call: ModelCall) -> None:
        """Re-check, right before the call, that this input may go to the decided model (contract 1.7, 1.10
        rule 2). The input's source documents and their current policies are read again (a deleted or missing
        source counts as `denied`), so a decision made earlier or for another input cannot carry content whose
        sources forbid external transfer to an external connection."""
        if decision.task_type != call.task_type:
            raise model_error("INVALID_REQUEST", "the decision was made for another task type",
                              task_type=call.task_type.value)
        current = self.policy(call)
        if decision.provider.data_location == "external" and "denied" in (
                current.external_transfer, decision.policy.external_transfer):
            raise model_error("EXTERNAL_PROCESSING_DISABLED",
                              "the data policy forbids sending this input to an external model",
                              model_id=decision.model.model_id, reason="call_policy_mismatch")

    def run(self, decision: Decision, call: ModelCall, operation: Callable[[object], T]) -> GatewayResult[T]:
        """Call the decided model. The input's policy is checked again first (`_verify_call`); settings the
        adapter cannot be built from become `MODEL_UNAVAILABLE` for this model. Throttling (429,
        timeout) is retried with backoff under the provider's cap; a failure that remains counts for the
        circuit breaker and becomes `DEPENDENCY_UNAVAILABLE` or `DEADLINE_EXCEEDED`. Other errors (rejected
        request, invalid response) reach the caller unchanged and say nothing about the provider's health."""
        self._verify_call(decision, call)
        # The operator's trace of which registered versions served the call (never the credential): a connection
        # or model edited in the settings shows here as its new version. Embedding batches are many: debug.
        LOG.log(logging.DEBUG if call.task_type == TaskType.EMBEDDING else logging.INFO,
                "model call: task=%s model=%s v%s connection=%s v%s (%s)", call.task_type.value,
                decision.model.model_id, decision.model.model_version, decision.provider.provider_id,
                decision.provider.connection_version, decision.selected_by)
        try:
            secret = self.registry.credential(decision.provider)
        except SecretUnavailable:
            raise model_error("MODEL_UNAVAILABLE", "the model's credential is not available",
                              model_id=decision.model.model_id) from None
        try:
            adapter = self.adapters.create(decision.provider, decision.model, secret)
        except CONSTRUCTION_ERRORS:  # stored settings the adapter cannot use: this model's error, not the call's
            raise model_error("MODEL_UNAVAILABLE", "the model's settings are not accepted by its adapter",
                              model_id=decision.model.model_id, reason="adapter_settings_rejected") from None
        key = decision.breaker_key
        permit = self.breaker.acquire(key)
        if permit == "refused":
            raise model_error("DEPENDENCY_UNAVAILABLE", "model calls are failing; try again later",
                              model_id=decision.model.model_id)
        try:
            value = self.limiter.run(decision.provider.provider_id, lambda: operation(adapter))
        except httpx.TimeoutException as error:
            self.breaker.failure(key)
            raise model_error("DEADLINE_EXCEEDED", "the model call timed out",
                              model_id=decision.model.model_id) from error
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status == 429 or status >= 500:
                self.breaker.failure(key)
                raise model_error("DEPENDENCY_UNAVAILABLE", "the model provider failed",
                                  model_id=decision.model.model_id, status=status) from error
            self.breaker.success(key)  # the provider answered: the request itself was rejected
            raise
        except httpx.TransportError as error:
            self.breaker.failure(key)
            raise model_error("DEPENDENCY_UNAVAILABLE", "the model provider could not be reached",
                              model_id=decision.model.model_id) from error
        else:
            self.breaker.success(key)
        finally:
            if permit == "trial":
                self.breaker.release(key)  # no-op after a verdict; ends a trial an unexpected error left open
        usage = decision.usage()
        if self.usage_sink is not None:
            self.usage_sink(usage, call)
        return GatewayResult(value, usage)

    def invoke(self, call: ModelCall, operation: Callable[[object], T]) -> GatewayResult[T]:
        if call.task_type == TaskType.EMBEDDING and len((call.request_selection or {}).get(TaskType.EMBEDDING, [])) > 1:
            raise model_error("INVALID_REQUEST", "use decide_embeddings and run for several embedding models")
        return self.run(self.decide(call), call, operation)

    def embed_with(self, decisions: Sequence[Decision], call: ModelCall, texts: list[str], *, query: bool = False
                   ) -> dict[str, GatewayResult[list[list[float]]] | ModelError]:
        """Rule 5 at search time: each space is called separately; a failed space is reported as a contract
        error and the other spaces still run, never replaced by another model or space. Keyed by
        `embedding_contract`."""
        results: dict[str, GatewayResult | ModelError] = {}
        for decision in decisions:
            if decision.model.model_type != ModelType.EMBEDDING:
                raise model_error("MODEL_TYPE_MISMATCH", "not an embedding model")
            space = self.embedding_contract(decision)
            if space in results:
                continue  # same space under another id: vectors are interchangeable (contract 1.10)
            try:
                results[space] = self.run(decision, call, lambda adapter: adapter.embed(texts, query=query))
            except ModelError as error:
                results[space] = error
            except httpx.HTTPStatusError as error:  # a rejected request (4xx other than 429)
                results[space] = model_error("INVALID_REQUEST", "the embedding provider rejected the request",
                                             model_id=decision.model.model_id, status=error.response.status_code)
            except httpx.HTTPError:
                results[space] = model_error("DEPENDENCY_UNAVAILABLE", "the embedding provider failed",
                                             model_id=decision.model.model_id)
            except ValueError:  # input over the space's limits, or a response that is not a valid vector set
                results[space] = model_error("INVALID_REQUEST",
                                             "the embedding space could not embed this input or returned an "
                                             "invalid result", model_id=decision.model.model_id,
                                             reason="embedding_rejected")
        return results
