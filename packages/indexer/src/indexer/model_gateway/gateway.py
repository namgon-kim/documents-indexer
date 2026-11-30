"""`model_gateway`: the single path for model calls (contract 1.10, 1.7, 11.1; plan F-06).

A caller passes the task type, its request policy, the source documents of the input and any model
selection. The gateway combines the policies, applies the decision rules, resolves the credential, calls the
adapter under the provider's concurrency cap and the model's circuit breaker, and returns the result with
the `ModelUsage` to record. Callers never see providers, credentials or adapters' connection details.

Question-path input must already have passed access judgment and pre-delivery assessment (contract 4.9);
the gateway only enforces the external-transfer policy of that input's source documents.
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

import httpx

from indexer.contract.common import DataPolicy, DocumentId
from indexer.contract.model_refs import ModelRef, ModelSelection, ModelUsage, TaskType
from indexer.contract.model_registry import ModelType
from indexer.model_gateway.adapters.catalog import ProviderAdapters
from indexer.model_gateway.decision import Decision, Phase, RegistryView, check, decide, decide_all
from indexer.model_gateway.embedding import embedding_contract
from indexer.model_gateway.limits import CircuitBreaker, ProviderLimiter
from indexer.model_gateway.policy import DocumentPolicies, combine_input_policy
from indexer.model_registry.errors import ModelError, model_error
from indexer.model_registry.secrets import SecretUnavailable
from indexer.model_registry.service import ModelRegistryService

T = TypeVar("T")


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
        return RegistryView(get_model=store.get_model, get_provider=store.get_provider, spec=self.adapters.spec,
                            task_default=self.registry.task_default, breaker_open=self.breaker.is_open)

    def decide(self, call: ModelCall) -> Decision:
        return decide(call.task_type, policy=self.policy(call), view=self._view(), phase=call.phase,
                      request_selection=call.request_selection, document_selection=call.document_selection)

    def decide_embeddings(self, call: ModelCall) -> list[Decision]:
        """Rule 5: every selected embedding model (or the default one), each with its own space."""
        if call.task_type != TaskType.EMBEDDING:
            raise model_error("INVALID_REQUEST", "embedding decisions need the embedding task type")
        return decide_all(call.task_type, policy=self.policy(call), view=self._view(), phase=call.phase,
                          request_selection=call.request_selection, document_selection=call.document_selection)

    def embedding_contract(self, decision: Decision) -> str:
        return embedding_contract(decision.provider, decision.model)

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

    def run(self, decision: Decision, call: ModelCall, operation: Callable[[object], T]) -> GatewayResult[T]:
        """Call the decided model. Throttling (429, timeout) is retried with backoff under the provider's cap;
        a failure that remains counts for the circuit breaker and becomes `DEPENDENCY_UNAVAILABLE` or
        `DEADLINE_EXCEEDED`. Other errors (rejected request, invalid response) reach the caller unchanged."""
        try:
            secret = self.registry.credential(decision.provider)
        except SecretUnavailable:
            raise model_error("MODEL_UNAVAILABLE", "the model's credential is not available",
                              model_id=decision.model.model_id) from None
        adapter = self.adapters.create(decision.provider, decision.model, secret)
        key = decision.breaker_key
        self.breaker.begin(key)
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
            self.breaker.success(key)
            raise
        except httpx.TransportError as error:
            self.breaker.failure(key)
            raise model_error("DEPENDENCY_UNAVAILABLE", "the model provider could not be reached",
                              model_id=decision.model.model_id) from error
        self.breaker.success(key)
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
        """Rule 5 at search time: each space is called separately; a failed space is reported, never
        replaced by another model or space. Keyed by `embedding_contract`."""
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
        return results
