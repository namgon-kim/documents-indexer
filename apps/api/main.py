"""HTTP API over the ingestion services (contract 10.1, 10.2, 10.5).

Endpoints of this stage: upload registration, progress status, ingestion control (3.14), deletion and the
individual source file (4.9). Every endpoint takes the request context (`apps.api.request_context`) and calls the
same services `ingest-worker` and other entrypoints use (`indexer.ingestion.assembly.Ingestion`). The API runs no
ingestion jobs: `ingest-worker` (`indexer.ingestion.cli`) leases them from the same database.
"""
import hashlib
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, FastAPI, File, Form, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from indexer.auth_store import AuthStore
from indexer.config import Config
from indexer.contract.common import DocumentId
from indexer.contract.errors import Error, ErrorCategory, http_status, make_error
from indexer.contract.model_refs import ModelSelection
from indexer.contracts import IndexerError
from indexer.ingestion.assembly import Ingestion, assemble, memory_stores, postgres_stores, vector_index
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.runtime import IngestionSettings
from indexer.ingestion.source import open_source
from indexer.ingestion.upload import UploadRequest
from indexer.model_gateway.factory import build_gateway
from indexer.observability import log_context
from indexer.security import BaseInstructions
from indexer.store.errors import StoreError
from indexer.store.objects.interface import CHUNK_SIZE
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from apps.api.auth import Auth, EmbedExchange, Login
from apps.api.base_path import StripBasePath, with_base_tag
from apps.api.request_context import RequestContextDep

LOG = logging.getLogger(__name__)
_MODEL_SELECTION = TypeAdapter(ModelSelection)
_TAGS = TypeAdapter(list[Annotated[str, Field(min_length=1, max_length=128)]])
# Multipart framing around the file (boundaries, headers, the context and option parts).
_UPLOAD_FRAMING_BYTES = 65536


class DocumentPolicy(BaseModel):
    """10.2 upload `document_policy`: may only tighten the document's policy (1.7)."""
    model_config = ConfigDict(extra="forbid")
    external_transfer: Literal["denied"] | None = None


_DOCUMENT_POLICY = TypeAdapter(DocumentPolicy)


class ControlBody(BaseModel):
    """10.2 `{ context, reason? }`. `context` is read by the request-context dependency."""
    model_config = ConfigDict(extra="forbid")
    context: dict[str, Any]
    reason: str | None = Field(default=None, max_length=1000)


# --- errors (10.5) -------------------------------------------------------------------------------------------

_STATUS_CATEGORIES = {401: ErrorCategory.POLICY_DENIED, 403: ErrorCategory.POLICY_DENIED,
                      404: ErrorCategory.NOT_FOUND, 409: ErrorCategory.CONFLICT, 411: ErrorCategory.INVALID_REQUEST,
                      413: ErrorCategory.LIMIT_EXCEEDED, 503: ErrorCategory.UNAVAILABLE}


def error_body(request: Request, error: Error) -> dict:
    body = {"code": error.code, "message": error.message, "request_id": getattr(request.state, "request_id", None),
            "category": error.category.value, "retryable": error.retryable}
    if error.retry_after_ms is not None:
        body["retry_after_ms"] = error.retry_after_ms
    if error.details:
        body["details"] = error.details
    return {"error": body}


def contract_response(request: Request, error: Error, status: int | None = None) -> JSONResponse:
    status = status or http_status(error, size_limit=error.code == "UPLOAD_LIMIT")
    return JSONResponse(status_code=status, content=error_body(request, error))


def indexer_error_response(request: Request, error: IndexerError) -> JSONResponse:
    """`IndexerError` of the API's own checks (authentication, request context) keeps its status."""
    contract = getattr(error, "error", None)
    if contract is None:
        category = _STATUS_CATEGORIES.get(error.status, ErrorCategory.INVALID_REQUEST)
        contract = Error(code=error.code, category=category, message=error.message, retryable=error.retryable)
    return contract_response(request, contract, error.status)


# --- wiring --------------------------------------------------------------------------------------------------


def _base_instructions(config: Config) -> BaseInstructions:
    if config.base_instructions_file is None:
        # The API registers uploads and controls documents; it starts no assessment, so the base instructions
        # are not read here. `ingest-worker --base-instructions` is where they matter.
        return BaseInstructions(version="not-loaded", text="")
    text = config.base_instructions_file.read_text(encoding="utf-8")
    return BaseInstructions(version=hashlib.sha256(text.encode()).hexdigest()[:16], text=text)


class _Resources:
    """What `create_app` opened itself (closed at shutdown)."""

    def __init__(self):
        self.closers: list = []

    def close(self) -> None:
        for close in reversed(self.closers):
            try:
                close()
            except Exception:  # shutdown continues with the rest
                LOG.exception("closing an API resource failed")


def build_ingestion(config: Config, resources: _Resources) -> tuple[Ingestion, str]:
    """PostgreSQL stores when `INDEXER_DATABASE_URL` is set, else memory stores (development only)."""
    client = httpx.Client()
    resources.closers.append(client.close)
    if config.database_url:
        from indexer.store.db import Database, migrate
        from indexer.store.registry.postgres import PostgresModelRegistryStore

        db = Database.from_url(config.database_url)
        resources.closers.append(db.close)
        migrate(db)
        stores = postgres_stores(db, config.objects_root,
                                 vectors=vector_index(config.qdrant_url) if config.qdrant_url else None)
        registry, kind = PostgresModelRegistryStore(db), "postgres"
    else:
        from indexer.store.registry.memory import MemoryModelRegistryStore

        LOG.warning("INDEXER_DATABASE_URL is not set: memory stores (nothing persists, no worker sees uploads)")
        stores = memory_stores(config.objects_root)
        registry, kind = MemoryModelRegistryStore(stores.db), "memory"
    gateway = build_gateway(registry, stores.documents, secrets_dir=config.secrets_dir, client=client)
    return assemble(stores, IngestionSettings(), _base_instructions(config), gateway=gateway), kind


def _parse_json_part(value: str | None, adapter: TypeAdapter, name: str):
    if value is None or value == "":
        return None
    try:
        return adapter.validate_json(value)
    except ValidationError as error:
        raise IndexerError("INVALID_REQUEST", f"{name} 값을 확인해 주세요.") from error


def _content_disposition(file_name: str) -> str:
    fallback = "".join(char if char.isascii() and char.isprintable() and char not in '"\\' else "_"
                       for char in file_name) or "source"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(file_name, safe='')}"


def create_app(config: Config | None = None, *, ingestion: Ingestion | None = None) -> FastAPI:
    config = config or Config.from_env()
    auth = Auth(config, AuthStore(config.data_dir))
    resources = _Resources()
    store_kind = "provided"
    if ingestion is None:
        ingestion, store_kind = build_ingestion(config, resources)
    upload_limit = ingestion.runtime.settings.max_upload_bytes

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            resources.close()

    app = FastAPI(title="DocumentIndexer", version="0.2.0", lifespan=lifespan)
    app.state.ingestion = ingestion

    @app.exception_handler(IndexerError)
    async def handle_indexer(request: Request, error: IndexerError):
        return indexer_error_response(request, error)

    @app.exception_handler(IngestionError)
    async def handle_ingestion(request: Request, error: IngestionError):
        return contract_response(request, error.error)

    @app.exception_handler(StoreError)
    async def handle_store(request: Request, error: StoreError):
        if error.error.category == ErrorCategory.NOT_FOUND:
            return contract_response(request, error.error)
        LOG.error("store rejected an API request: %s", error.code)
        return contract_response(request, make_error("INTERNAL_ERROR", "요청을 처리하지 못했습니다."))

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, error: RequestValidationError):
        return contract_response(request, make_error("INVALID_REQUEST", "요청 입력값을 확인해 주세요."))

    @app.middleware("http")
    async def request_headers(request: Request, call_next):
        request.state.request_id = str(uuid4())
        # Plan F-11: the response's X-Request-ID is the `request_id` field of every log record of the request.
        with log_context(request_id=request.state.request_id):
            response = await handle_request(request, call_next)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def handle_request(request: Request, call_next):
        if request.method == "POST" and request.url.path == "/v1/ingest":
            # Refused before the body is read: no size, too large, or not signed in.
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return indexer_error_response(request, IndexerError(
                    "LENGTH_REQUIRED", "업로드 크기 정보가 필요합니다.", 411))
            if int(length) > upload_limit + _UPLOAD_FRAMING_BYTES:
                return contract_response(request, ingestion_error("UPLOAD_LIMIT", "파일 크기 제한을 초과했습니다."))
            try:
                auth.require(request)
            except IndexerError as error:
                return indexer_error_response(request, error)
        try:
            return await call_next(request)
        except Exception:
            LOG.exception("unhandled API error")
            return contract_response(request, make_error("INTERNAL_ERROR", "요청을 처리하지 못했습니다."))

    # --- health and authentication ---

    @app.get("/health")
    def health():
        return {"status": "ok", "stores": store_kind}

    @app.get("/v1/auth/config")
    def auth_config(request: Request):
        return {"dev_login": auth.local(request) and not config.access_key, "frame_origins": list(config.frame_origins)}

    @app.post("/v1/auth/login")
    def login(request: Request, response: Response, body: Login):
        token, csrf, secure = auth.login(request, body.access_key)
        response.set_cookie("indexer_session", token, httponly=True, secure=secure, samesite="lax", max_age=28800)
        return {"csrf_token": csrf}

    @app.get("/v1/auth/session")
    def session(request: Request):
        return {"csrf_token": auth.session(request)["csrf"]}

    @app.post("/v1/auth/embed/exchange")
    def embed_exchange(request: Request, body: EmbedExchange):
        return auth.exchange(request, body)

    # --- ingestion (10.2) ---

    signed_in = [Depends(auth.require)]

    @app.post("/v1/ingest", status_code=202, dependencies=signed_in)
    async def ingest(context: RequestContextDep, file: Annotated[UploadFile, File()],
                     collection_id: Annotated[str | None, Form(min_length=1, max_length=256)] = None,
                     tags: Annotated[str | None, Form()] = None,
                     model_selection: Annotated[str | None, Form()] = None,
                     document_policy: Annotated[str | None, Form()] = None,
                     conversation_id: Annotated[str | None, Form(min_length=1, max_length=256)] = None,
                     allow_duplicate: Annotated[bool, Form()] = False):
        """Multipart: `file`, `context` (JSON), optional `collection_id` (omitted: the single allowed collection,
        D-10), `tags` (JSON array),
        `model_selection` (JSON object, 1.10), `document_policy` (JSON `{external_transfer?: "denied"}`),
        `conversation_id`, `allow_duplicate` (10.4)."""
        policy = _parse_json_part(document_policy, _DOCUMENT_POLICY, "document_policy")
        request = UploadRequest(
            context=context, file_name=file.filename or "", stream=file.file, collection_id=collection_id,
            tags=_parse_json_part(tags, _TAGS, "tags") or (),
            model_selection=_parse_json_part(model_selection, _MODEL_SELECTION, "model_selection"),
            document_external_transfer=policy.external_transfer if policy else None,
            conversation_id=conversation_id, allow_duplicate=allow_duplicate)
        result = await run_in_threadpool(ingestion.upload.register, request)
        view = await run_in_threadpool(ingestion.control.status, context, result.document_id)
        return {"document_id": result.document_id, "job_id": result.job_id, "format": result.format.value,
                "size_bytes": result.size_bytes, "sha256": result.sha256, "processing": view.model_dump(mode="json")}

    @app.get("/v1/documents/{document_id}/processing", dependencies=signed_in)
    def processing(context: RequestContextDep, document_id: UUID):
        return ingestion.control.status(context, DocumentId(str(document_id))).model_dump(mode="json")

    @app.post("/v1/documents/{document_id}/cancel", status_code=202, dependencies=signed_in)
    def cancel(context: RequestContextDep, document_id: UUID, body: ControlBody):
        ingestion.control.cancel(context, DocumentId(str(document_id)))
        return {"document_id": str(document_id), "accepted": True}

    @app.post("/v1/documents/{document_id}/pause", dependencies=signed_in)
    def pause(context: RequestContextDep, document_id: UUID, body: ControlBody):
        return ingestion.control.pause(context, DocumentId(str(document_id))).model_dump(mode="json")

    @app.post("/v1/documents/{document_id}/resume", dependencies=signed_in)
    def resume(context: RequestContextDep, document_id: UUID, body: ControlBody):
        return ingestion.control.resume(context, DocumentId(str(document_id))).model_dump(mode="json")

    @app.post("/v1/documents/{document_id}/retry", dependencies=signed_in)
    def retry(context: RequestContextDep, document_id: UUID, body: ControlBody):
        return ingestion.control.retry(context, DocumentId(str(document_id))).model_dump(mode="json")

    @app.delete("/v1/ingest/{document_id}", status_code=202, dependencies=signed_in)
    def delete_document(context: RequestContextDep, document_id: UUID):
        """Same processing as `cancel` (10.2, 3.14, 4.6)."""
        ingestion.control.cancel(context, DocumentId(str(document_id)))
        return {"document_id": str(document_id), "accepted": True}

    @app.get("/v1/ingest/{document_id}/source", dependencies=signed_in)
    def source(context: RequestContextDep, document_id: UUID):
        provided = open_source(ingestion.runtime, context, DocumentId(str(document_id)))

        def chunks():
            try:
                while chunk := provided.stream.read(CHUNK_SIZE):
                    yield chunk
            finally:
                provided.stream.close()

        return StreamingResponse(iterate_in_threadpool(chunks()), media_type=provided.file.media_type, headers={
            "Content-Disposition": _content_disposition(provided.file.file_name),
            "Content-Length": str(provided.file.size_bytes), "Cache-Control": "private, no-store"})

    # --- web app ---

    if config.web_dir.is_dir():
        assets = config.web_dir / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/", include_in_schema=False)
        @app.get("/embed", include_in_schema=False)
        @app.get("/chat", include_in_schema=False)
        @app.get("/search", include_in_schema=False)
        @app.get("/settings", include_in_schema=False)
        def web():
            ancestors = " ".join(["'self'", *config.frame_origins])
            document = (config.web_dir / "index.html").read_text(encoding="utf-8")
            return HTMLResponse(with_base_tag(document, config.public_base_path), headers={
                "Content-Security-Policy": f"frame-ancestors {ancestors}", "Cache-Control": "no-cache"})

    if config.public_base_path:
        app.add_middleware(StripBasePath, base_path=config.public_base_path)
    return app
