"""Model registry and gateway fixtures over memory stores and a mock HTTP transport (no real provider calls)."""
from dataclasses import dataclass, field

import httpx
from indexer.contract.common import DataPolicy
from indexer.contract.model_registry import ModelProvider, RegisteredModel
from indexer.model_gateway.adapters import ProviderAdapters
from indexer.model_gateway.gateway import ModelGateway
from indexer.model_gateway.limits import CircuitBreaker, ProviderLimiter
from indexer.model_registry.secrets import (
    EnvironmentSecretProvider,
    MountedFileSecretProvider,
    SchemeSecretProvider,
)
from indexer.model_registry.service import ModelRegistryService
from indexer.store.base import MemoryDatabase
from indexer.store.registry.memory import MemoryModelRegistryStore

from tests.support.faults import FakeClock
from tests.support.store_data import TS

SECRET = "sk-test-NEVER-PRINT-123456"
ALLOWED = DataPolicy(external_transfer="allowed", policy_version="p1")
DENIED = DataPolicy(external_transfer="denied", policy_version="p1")


def _response(status: int, body) -> httpx.Response:
    """A `str` body is sent as it is (an answer that is not JSON), anything else as JSON."""
    return httpx.Response(status, text=body) if isinstance(body, str) else httpx.Response(status, json=body)


@dataclass
class Http:
    """Records requests; `responses` maps a path suffix to a list of (status, json) consumed in order."""
    responses: dict[str, list[tuple[int, dict]]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    # path suffix → callable(request) -> (status, json): computed replies (e.g. deterministic fake embeddings)
    handlers: dict = field(default_factory=dict)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for suffix, reply in self.handlers.items():
            if request.url.path.endswith(suffix):
                return _response(*reply(request))
        for suffix, queue in self.responses.items():
            if request.url.path.endswith(suffix) and queue:
                status, body = queue.pop(0) if len(queue) > 1 else queue[0]
                return _response(status, body)
        return httpx.Response(200, json={"data": []})


@dataclass
class ModelWorld:
    service: ModelRegistryService
    adapters: ProviderAdapters
    http: Http
    clock: FakeClock
    secrets_dir: object
    sleeps: list[float]
    tick: list[float]

    def gateway(self, policies=None, **changes) -> ModelGateway:
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=10, clock=lambda: self.tick[0])
        limiter = ProviderLimiter(attempts=3, sleep=self.sleeps.append)
        return ModelGateway(self.service, self.adapters, lambda ids: {i: policies[i] for i in ids if i in (policies or {})},
                            **({"breaker": breaker, "limiter": limiter} | changes))


def make_world(tmp_path) -> ModelWorld:
    http, clock = Http(), FakeClock()
    adapters = ProviderAdapters(httpx.Client(transport=httpx.MockTransport(http.handler)))
    files = MountedFileSecretProvider(tmp_path / "secrets")
    secrets = SchemeSecretProvider(EnvironmentSecretProvider({}), files)
    store = MemoryModelRegistryStore(MemoryDatabase(), clock=clock.now)
    service = ModelRegistryService(store, adapters, secrets, secret_writer=files, clock=clock.now)
    return ModelWorld(service, adapters, http, clock, tmp_path / "secrets", [], [0.0])


def provider(provider_id="ext", **changes) -> ModelProvider:
    return ModelProvider.model_validate({
        "provider_id": provider_id, "provider_kind": "openai_compatible", "display_name": provider_id,
        "base_url": f"https://{provider_id}.example/v1", "credential_ref": None, "data_location": "external",
        "enabled": True, "connection_version": 0, "updated_at": TS} | changes)


def model(model_id, provider_id="ext", model_type="llm", **changes) -> RegisteredModel:
    settings = {"document_model": "doc", "query_model": "query", "dimension_count": 3, "max_input_bytes": 3800,
                "batch_size": 8} if model_type == "embedding" else {}
    return RegisteredModel.model_validate({
        "model_id": model_id, "model_version": 0, "provider_id": provider_id, "model_type": model_type,
        "provider_model_name": model_id, "display_name": model_id, "settings": settings, "capabilities": [],
        "enabled": True, "availability": {"state": "ready", "checked_at": None}, "settings_hash": ""} | changes)


def put_task_default(service, task_type, model_id, fallback_model_ids, actor, expected_updated_at, page_ocr=None):
    """One task default, compare-and-set on `expected_updated_at` (None: none stored yet)."""
    [saved] = service.put_task_defaults([(task_type, model_id, fallback_model_ids, page_ocr)], actor,
                                        expected={task_type: expected_updated_at})
    return saved
