"""Adapter catalog: declarations (`AdapterSpec`), connection validation and adapter construction.

Allowed `settings` keys per adapter (contract 13.1, decided while porting); `SPECS` declares their types and
which are required, and registration refuses settings that do not match:
- `openai_compatible` llm: `context_tokens` (int); embedding: `document_model`, `query_model` (str, required),
  `dimension_count` (int, required), `max_input_bytes`, `batch_size` (int) (the existing `EmbeddingProfile`
  fields)
- `upstage`, `paddle_vl` document_parser: `mode` (str), `options` (str, the existing `key=value;...` text),
  `sync_timeout` (int)
- `cohere` reranker: none
"""
from collections.abc import Callable
from typing import Any

import httpx

from indexer.contract.model_registry import ModelCapability as Cap
from indexer.contract.model_registry import ModelProvider, ModelType, RegisteredModel
from indexer.contracts import IndexerError
from indexer.dense_index import EmbeddingClient, EmbeddingProfile
from indexer.model_registry.catalog import AdapterSpec, Setting, ValidationOutcome
from indexer.model_registry.errors import model_error
from indexer.model_registry.secrets import Secret
from indexer.parsing.contracts import Parser, ParserConfig
from indexer.parsing.registry import build_registry
from indexer.parsing.settings import parse_options
from indexer.reranker import CohereReranker
from indexer.search_engine import SearchHit

_PARSER_CAPS = frozenset({Cap.LAYOUT_ANALYSIS, Cap.TEXT_RECOGNITION})
_INT, _STR = Setting((int,)), Setting((str,))
_PARSER_SETTINGS = {"mode": _STR, "options": _STR, "sync_timeout": _INT}
EMBEDDING_SETTINGS = {"document_model": Setting((str,), required=True), "query_model": Setting((str,), required=True),
                      "dimension_count": Setting((int,), required=True), "max_input_bytes": _INT, "batch_size": _INT}

SPECS: dict[str, AdapterSpec] = {
    "openai_compatible": AdapterSpec(
        "openai_compatible",
        {ModelType.LLM: frozenset({Cap.TEXT_GENERATION, Cap.STRUCTURED_OUTPUT}),
         ModelType.EMBEDDING: frozenset({Cap.DOCUMENT_EMBEDDING, Cap.QUERY_EMBEDDING})},
        {ModelType.LLM: {"context_tokens": _INT}, ModelType.EMBEDDING: EMBEDDING_SETTINGS},
        requires_credential=False),
    "upstage": AdapterSpec("upstage", {ModelType.DOCUMENT_PARSER: _PARSER_CAPS},
                           {ModelType.DOCUMENT_PARSER: _PARSER_SETTINGS}),
    "paddle_vl": AdapterSpec("paddle_vl", {ModelType.DOCUMENT_PARSER: _PARSER_CAPS},
                             {ModelType.DOCUMENT_PARSER: _PARSER_SETTINGS}, requires_credential=False),
    "cohere": AdapterSpec("cohere", {ModelType.RERANKER: frozenset({Cap.RERANKING})}),
}

# Errors an adapter raises when the stored settings do not fit it (registration checks the declared keys and
# types, but values can still be out of range, or a stored row may predate or bypass that check).
CONSTRUCTION_ERRORS = (ValueError, KeyError, TypeError, IndexerError)


def _bearer(secret: Secret | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret.reveal()}"} if secret else {}


class OpenAICompatibleLLM:
    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model_name: str):
        self._client, self._url, self._secret, self.model_name = client, base_url.rstrip("/"), secret, model_name

    def complete(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        response = self._client.post(self._url + "/chat/completions", headers=_bearer(self._secret),
                                     json={**payload, "model": self.model_name}, timeout=timeout)
        response.raise_for_status()
        return response.json()


class OpenAICompatibleEmbedding:
    """`EmbeddingClient` with the registered model's settings; `profile_id` is the model id (X-06)."""

    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model: RegisteredModel):
        settings = model.settings
        profile = EmbeddingProfile(model.model_id, str(settings["document_model"]), str(settings["query_model"]),
                                   int(settings["dimension_count"]), int(settings.get("max_input_bytes", 3800)),
                                   int(settings.get("batch_size", 24)))
        self._client = EmbeddingClient(client, base_url, secret.reveal() if secret else "", profile)
        self.dimension_count, self.batch_size = profile.dimensions, profile.batch_size
        self.max_input_bytes = profile.max_input_bytes

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        return self._client.embed(texts, query=query)


class CohereRerankerAdapter:
    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model_name: str):
        self._client, self._url, self._secret, self.model_name = client, base_url, secret, model_name

    def rerank(self, query: str, candidates: list[SearchHit], limit: int,
               load_text: Callable[[str], str]) -> list[SearchHit]:
        reranker = CohereReranker(self._client, self._url, self._secret.reveal() if self._secret else "",
                                  self.model_name, load_text)
        return reranker.rerank(query, candidates, limit)


class RegistryParser:
    """A parser from the existing `ParserRegistry` factory with the registered model's settings."""

    def __init__(self, client: httpx.Client, provider: ModelProvider, secret: Secret | None,
                 model: RegisteredModel, *, remote_timeout: int, job_timeout: int):
        settings = model.settings
        self._config = ParserConfig(
            provider=provider.provider_kind, base_url=provider.base_url, api_key=secret.reveal() if secret else "",
            model=model.provider_model_name, mode=str(settings.get("mode", "")),
            options=parse_options(str(settings.get("options", ""))),
            sync_timeout=int(settings.get("sync_timeout", 900)), profile_id=model.model_id)
        self._registry = build_registry(client, remote_timeout=remote_timeout, job_timeout=job_timeout)

    def parser(self) -> Parser:
        return self._registry.create(self._config)


class ProviderAdapters:
    """`AdapterCatalog` for `model_registry` and the adapter factory for `model_gateway`."""

    def __init__(self, client: httpx.Client, *, remote_timeout: int = 90, job_timeout: int = 900,
                 specs: dict[str, AdapterSpec] | None = None):
        self.client, self.remote_timeout, self.job_timeout = client, remote_timeout, job_timeout
        self.specs = SPECS if specs is None else specs

    def spec(self, provider_kind: str) -> AdapterSpec | None:
        return self.specs.get(provider_kind)

    def validate(self, provider: ModelProvider, credential: Secret | None,
                 model: RegisteredModel | None = None) -> ValidationOutcome:
        """`openai_compatible`: `GET {base_url}/models` must succeed. The other adapters have no probe that
        avoids sending a document or query, so they are checked structurally (adapter, credential,
        settings); a real call failure is handled as a call error with the circuit breaker."""
        if model is not None:
            try:
                adapter = self.create(provider, model, credential)
                if isinstance(adapter, RegistryParser):
                    adapter.parser()
            except CONSTRUCTION_ERRORS:
                return ValidationOutcome(False, error=model_error(
                    "PROVIDER_VALIDATION_FAILED", "model settings are not accepted by the adapter",
                    scope="model").error)
        if provider.provider_kind != "openai_compatible":
            return ValidationOutcome(True)
        try:
            response = self.client.get(provider.base_url.rstrip("/") + "/models", headers=_bearer(credential),
                                       timeout=min(self.remote_timeout, 30))
        except httpx.HTTPError:
            return ValidationOutcome(False, error=model_error(
                "PROVIDER_VALIDATION_FAILED", "the provider could not be reached").error)
        if response.status_code >= 400:
            return ValidationOutcome(False, error=model_error(
                "PROVIDER_VALIDATION_FAILED", "the provider rejected the connection check",
                status=response.status_code).error)
        return ValidationOutcome(True)

    def create(self, provider: ModelProvider, model: RegisteredModel, secret: Secret | None):
        kind, model_type = provider.provider_kind, model.model_type
        if kind == "openai_compatible" and model_type == ModelType.LLM:
            return OpenAICompatibleLLM(self.client, provider.base_url, secret, model.provider_model_name)
        if kind == "openai_compatible" and model_type == ModelType.EMBEDDING:
            return OpenAICompatibleEmbedding(self.client, provider.base_url, secret, model)
        if kind == "cohere" and model_type == ModelType.RERANKER:
            return CohereRerankerAdapter(self.client, provider.base_url, secret, model.provider_model_name)
        if kind in {"upstage", "paddle_vl"} and model_type == ModelType.DOCUMENT_PARSER:
            return RegistryParser(self.client, provider, secret, model, remote_timeout=self.remote_timeout,
                                  job_timeout=self.job_timeout)
        raise model_error("MODEL_TYPE_MISMATCH", "the provider's adapter does not serve this model type")
