"""Adapter catalog: declarations (`AdapterSpec`), connection validation and adapter construction.

Allowed `settings` keys per adapter (contract 13.1, decided while porting); `SPECS` declares their types and
which are required, and registration refuses settings that do not match:
- `openai_compatible` llm: `context_tokens` (int), `reasoning_effort` (str, sent as is), `temperature` (number),
  `max_output_tokens` (int, caps `max_tokens`) — sampling and reasoning parameters are sent only when set,
  since models differ in what they accept (a reasoning model refuses `temperature = 0`); embedding: `document_model`, `query_model` (str, required),
  `dimension_count` (int, required), `max_input_bytes`, `batch_size` (int) (the existing `EmbeddingProfile`
  fields)
- `upstage`, `paddle_vl` document_parser: `mode` (str), `options` (str, the existing `key=value;...` text),
  `sync_timeout` (int); `upstage` ocr (the OCR API): `sync_timeout` (int)
- `openai_compatible` vlm (a vision model as the whole-document parser and as the image parser): `layout_prompt`
  (str), `ocr_prompt` (str), `max_output_tokens` (int), `temperature` (number), `reasoning_effort` (str),
  `sync_timeout` (int)
- `cohere` reranker: none
"""
import logging
import re
from typing import Any

import httpx

from indexer.contract.model_registry import ModelCapability as Cap
from indexer.contract.model_registry import ModelProvider, ModelType, PageOcrSupport, RegisteredModel
from indexer.contracts import IndexerError
from indexer.model_gateway.adapters.clients import (
    CohereReranker,
    EmbeddingClient,
    EmbeddingProfile,
    read_answer,
)
from indexer.model_registry.catalog import AdapterSpec, Setting, ValidationOutcome
from indexer.model_registry.errors import model_error
from indexer.model_registry.secrets import Secret
from indexer.observability import log_event
from indexer.parsing.contracts import Parser, ParserConfig
from indexer.parsing.registry import build_registry
from indexer.parsing.settings import parse_options

LOG = logging.getLogger(__name__)
_PARSER_CAPS = frozenset({Cap.LAYOUT_ANALYSIS, Cap.TEXT_RECOGNITION})
_INT, _STR, _NUMBER = Setting((int,)), Setting((str,)), Setting((int, float))
LLM_SETTINGS = {"context_tokens": _INT, "reasoning_effort": _STR, "temperature": _NUMBER, "max_output_tokens": _INT}
_PARSER_SETTINGS = {"mode": _STR, "options": _STR, "sync_timeout": _INT}
_OCR_SETTINGS = {"sync_timeout": _INT}
# an OpenAI-compatible vision model as either parser: the instruction of each task and the sampling parameters it takes
_VLM_SETTINGS = {"layout_prompt": _STR, "ocr_prompt": _STR, "max_output_tokens": _INT, "temperature": _NUMBER,
                 "reasoning_effort": _STR, "sync_timeout": _INT}
EMBEDDING_SETTINGS = {"document_model": Setting((str,), required=True), "query_model": Setting((str,), required=True),
                      "dimension_count": Setting((int,), required=True), "max_input_bytes": _INT, "batch_size": _INT}

SPECS: dict[str, AdapterSpec] = {
    "openai_compatible": AdapterSpec(
        "openai_compatible",
        {ModelType.LLM: frozenset({Cap.TEXT_GENERATION, Cap.STRUCTURED_OUTPUT}),
         ModelType.EMBEDDING: frozenset({Cap.DOCUMENT_EMBEDDING, Cap.QUERY_EMBEDDING}),
         ModelType.VLM: frozenset({Cap.IMAGE_INPUT, Cap.LAYOUT_ANALYSIS, Cap.TEXT_RECOGNITION})},
        {ModelType.LLM: LLM_SETTINGS, ModelType.EMBEDDING: EMBEDDING_SETTINGS, ModelType.VLM: _VLM_SETTINGS},
        requires_credential=False,
        # a vision model reads a page at a dpi it renders it at, and has no forced OCR (it always reads the picture)
        page_ocr={ModelType.VLM: PageOcrSupport(forced_ocr=False, dpi_range=(50, 600))}),
    # Upstage serves two model types over one connection: Document Parse (a page reader) and the OCR API (an image
    # reader). They are registered, validated and chosen apart.
    "upstage": AdapterSpec("upstage", {ModelType.DOCUMENT_PARSER: frozenset({Cap.LAYOUT_ANALYSIS, Cap.TEXT_RECOGNITION}),
                                       ModelType.OCR: frozenset({Cap.TEXT_RECOGNITION})},
                           {ModelType.DOCUMENT_PARSER: _PARSER_SETTINGS, ModelType.OCR: _OCR_SETTINGS},
                           page_ocr={ModelType.DOCUMENT_PARSER: PageOcrSupport(forced_ocr=True, dpi_range=(50, 600),
                                                                dpi_with_forced_ocr_only=True)}),
    # PaddleOCR-VL reads pages and images by itself: it takes neither a forced OCR mode nor a DPI.
    "paddle_vl": AdapterSpec("paddle_vl", {ModelType.DOCUMENT_PARSER: _PARSER_CAPS},
                             {ModelType.DOCUMENT_PARSER: _PARSER_SETTINGS}, requires_credential=False,
                             page_ocr={ModelType.DOCUMENT_PARSER: PageOcrSupport()}),
    "cohere": AdapterSpec("cohere", {ModelType.RERANKER: frozenset({Cap.RERANKING})}),
}

# Errors an adapter raises when the stored settings do not fit it (registration checks the declared keys and
# types, but values can still be out of range, or a stored row may predate or bypass that check).
CONSTRUCTION_ERRORS = (ValueError, KeyError, TypeError, IndexerError)


def _bearer(secret: Secret | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret.reveal()}"} if secret else {}


# Output caps a provider stated when it refused a larger `max_tokens` ("supports at most N completion tokens"),
# per (base URL, model name): later calls of this process send the cap at once instead of being refused first.
_OUTPUT_CAPS: dict[tuple[str, str], int] = {}
_AT_MOST = re.compile(r"at most (\d+)")


def _stated_output_cap(error: httpx.HTTPStatusError) -> int | None:
    """The cap a 400 refusal of `max_tokens` states, if it states one."""
    if error.response.status_code != 400:
        return None
    try:
        text = error.response.text
    except Exception:  # noqa: BLE001 - an unreadable body states nothing
        return None
    if "max_tokens" not in text:
        return None
    match = _AT_MOST.search(text)
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


class OpenAICompatibleLLM:
    """`/chat/completions` with the registered model's parameters (`LLM_SETTINGS`): `reasoning_effort` and
    `temperature` are added only when the model sets them, and `max_tokens` is capped by `max_output_tokens` or by
    the cap the provider stated when it refused a larger value (the call is then sent once more with it)."""

    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model_name: str,
                 settings: dict[str, Any] | None = None):
        self._client, self._url, self._secret, self.model_name = client, base_url.rstrip("/"), secret, model_name
        self._settings = settings or {}

    def _body(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = {**payload, "model": self.model_name}
        for key in ("reasoning_effort", "temperature"):
            if self._settings.get(key) not in (None, ""):
                body[key] = self._settings[key]
        caps = [cap for cap in (self._settings.get("max_output_tokens"), _OUTPUT_CAPS.get((self._url, self.model_name)))
                if isinstance(cap, int) and cap > 0]
        if isinstance(body.get("max_tokens"), int) and caps:
            body["max_tokens"] = min(body["max_tokens"], *caps)
        return body

    def _post(self, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        response = self._client.post(self._url + "/chat/completions", headers=_bearer(self._secret), json=body,
                                     timeout=timeout)
        response.raise_for_status()
        return read_answer(response)

    def complete(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        body = self._body(payload)
        try:
            return self._post(body, timeout)
        except httpx.HTTPStatusError as error:
            cap = _stated_output_cap(error)
            if cap is None or not isinstance(body.get("max_tokens"), int) or body["max_tokens"] <= cap:
                raise
            _OUTPUT_CAPS[(self._url, self.model_name)] = cap
            log_event(LOG,
                      "the model accepts fewer output tokens; sending the call again with that cap (set max_output_tokens on the model to skip this)",
                      logging.WARNING, model=self.model_name, cap=cap)
            return self._post({**body, "max_tokens": cap}, timeout)


class OpenAICompatibleEmbedding:
    """`EmbeddingClient` with the registered model's settings; `profile_id` is the model id (X-06)."""

    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model: RegisteredModel):
        settings = model.settings
        profile = EmbeddingProfile(model.model_id, str(settings["document_model"]), str(settings["query_model"]),
                                   int(settings["dimension_count"]),
                                   int(settings["max_input_bytes"]) if settings.get("max_input_bytes") else None,
                                   int(settings.get("batch_size", 24)))
        self._client = EmbeddingClient(client, base_url, secret.reveal() if secret else "", profile)
        self.dimension_count, self.batch_size = profile.dimensions, profile.batch_size
        self.max_input_bytes = profile.max_input_bytes

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        return self._client.embed(texts, query=query)


class CohereRerankerAdapter:
    def __init__(self, client: httpx.Client, base_url: str, secret: Secret | None, model_name: str):
        self._client, self._url, self._secret, self.model_name = client, base_url, secret, model_name

    def rerank(self, query: str, documents: list[str], limit: int) -> list[tuple[int, float]]:
        reranker = CohereReranker(self._client, self._url, self._secret.reveal() if self._secret else "",
                                  self.model_name)
        return reranker.rerank(query, documents, limit)


class RegistryParser:
    """A parser from the existing `ParserRegistry` factory with the registered model's settings."""

    def __init__(self, client: httpx.Client, provider: ModelProvider, secret: Secret | None,
                 model: RegisteredModel, *, remote_timeout: int, job_timeout: int,
                 page_ocr_support: PageOcrSupport | None = None):
        self.page_ocr_support = page_ocr_support or PageOcrSupport()  # what the adapter declares (contract 2.4)
        settings = model.settings
        self._config = ParserConfig(
            provider=provider.provider_kind, base_url=provider.base_url, api_key=secret.reveal() if secret else "",
            model=model.provider_model_name, mode=str(settings.get("mode", "")),
            options=parse_options(str(settings.get("options", ""))),
            sync_timeout=int(settings.get("sync_timeout", 900)), profile_id=model.model_id)
        self._registry = build_registry(client, remote_timeout=remote_timeout, job_timeout=job_timeout)

    def parser(self) -> Parser:
        return self._registry.create(self._config)


class RegistryOcr:
    """The OCR API of a connection (`ocr` model type): reads one image at a time. Not a document parser."""

    def __init__(self, client: httpx.Client, provider: ModelProvider, secret: Secret | None, model: RegisteredModel):
        from indexer.parsing.upstage_ocr_adapter import UpstageOcrReader

        self._reader = UpstageOcrReader(ParserConfig(
            provider=provider.provider_kind, base_url=provider.base_url, api_key=secret.reveal() if secret else "",
            model=model.provider_model_name, sync_timeout=int(model.settings.get("sync_timeout", 900)),
            profile_id=model.model_id), client)

    def parser(self) -> Parser:
        return self._reader


class RegistryVlm:
    """An OpenAI-compatible vision model: the whole-document parser (`parser()`, a page at a time) and the image
    parser (`image_parser()`, an image at a time) in one registered model; the task decides which one reads."""

    def __init__(self, client: httpx.Client, provider: ModelProvider, secret: Secret | None, model: RegisteredModel,
                 page_ocr_support: PageOcrSupport | None = None):
        from indexer.parsing.openai_vision_adapter import OpenAIVisionOcrReader, OpenAIVisionPageReader

        self.page_ocr_support = page_ocr_support or PageOcrSupport()
        arguments = (provider.base_url, secret.reveal() if secret else "", model.provider_model_name,
                     dict(model.settings), client)
        self._pages, self._images = OpenAIVisionPageReader(*arguments), OpenAIVisionOcrReader(*arguments)
        self._chat = OpenAICompatibleLLM(client, provider.base_url, secret, model.provider_model_name,
                                         dict(model.settings))

    def complete(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """A question about page images (3.16 `image_review`)."""
        return self._chat.complete(payload, timeout=timeout)

    def parser(self) -> Parser:
        return self._pages

    def image_parser(self) -> Parser:
        return self._images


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
                if isinstance(adapter, RegistryParser | RegistryOcr | RegistryVlm):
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
            return OpenAICompatibleLLM(self.client, provider.base_url, secret, model.provider_model_name,
                                       dict(model.settings))
        if kind == "openai_compatible" and model_type == ModelType.EMBEDDING:
            return OpenAICompatibleEmbedding(self.client, provider.base_url, secret, model)
        if kind == "cohere" and model_type == ModelType.RERANKER:
            return CohereRerankerAdapter(self.client, provider.base_url, secret, model.provider_model_name)
        if kind == "openai_compatible" and model_type == ModelType.VLM:
            spec = self.spec(kind)
            return RegistryVlm(self.client, provider, secret, model,
                               spec.page_ocr.get(model_type) if spec is not None else None)
        if kind == "upstage" and model_type == ModelType.OCR:
            return RegistryOcr(self.client, provider, secret, model)
        if kind in {"upstage", "paddle_vl"} and model_type == ModelType.DOCUMENT_PARSER:
            spec = self.spec(kind)
            return RegistryParser(self.client, provider, secret, model, remote_timeout=self.remote_timeout,
                                  job_timeout=self.job_timeout,
                                  page_ocr_support=spec.page_ocr.get(model_type) if spec is not None else None)
        raise model_error("MODEL_TYPE_MISMATCH", "the provider's adapter does not serve this model type")
