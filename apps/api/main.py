"""HTTP API over the ingestion services (contract 10.1, 10.2, 10.5).

Endpoints of this stage: upload registration, progress status, ingestion control (3.14), deletion and the
individual source file (4.9), and question runs (10.2: runs, their events, conversations, one citation). Every
endpoint takes the request context (`apps.api.request_context`) and calls the same services `ingest-worker`,
`run-worker` and other entrypoints use (`indexer.ingestion.assembly.Ingestion`, `indexer.agent.service`). The API
runs no ingestion jobs (`ingest-worker` leases them) and, unless `inline_runs` (development, memory stores), no
question runs (`run-worker` leases them; `wait = true` waits for the result).
"""
import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from indexer.agent.assembly import assemble_agent
from indexer.agent.service import AgentError, AgentService
from indexer.auth_store import AuthStore
from indexer.config import Config
from indexer.contract.base import CONTRACT_VERSION
from indexer.contract.common import ConversationId, DocumentId, RunId, permissions_for
from indexer.contract.documents import PageOcr, SourceReading, SourceReadingChange
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.model_refs import ModelSelection
from indexer.contracts import IndexerError
from indexer.datasets.access import close_shared
from indexer.ingestion.assembly import Ingestion, assemble, memory_stores, postgres_stores, vector_index
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.runtime import IngestionSettings
from indexer.ingestion.source import open_source
from indexer.ingestion.upload import UploadRequest
from indexer.model_gateway.factory import build_gateway
from indexer.model_registry import ModelError, ModelRegistryService
from indexer.observability import log_context
from indexer.security import BaseInstructions, SecurityServiceError
from indexer.security.gateway_assessor import GatewayAssessor
from indexer.store.errors import StoreError
from indexer.store.objects.interface import CHUNK_SIZE
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from apps.api.auth import Auth, EmbedExchange, Login
from apps.api.base_path import StripBasePath, with_base_tag
from apps.api.deps import BASE_NOT_LOADED, Services
from apps.api.errors import contract_response, indexer_error_response
from apps.api.request_context import RequestContextDep, development_context
from apps.api.routes import documents as document_routes
from apps.api.routes import models as model_routes
from apps.api.routes import security as security_routes

LOG = logging.getLogger(__name__)
_MODEL_SELECTION = TypeAdapter(ModelSelection)
_SOURCE_READING = TypeAdapter(SourceReading)
_PAGE_OCR = TypeAdapter(PageOcr)
_TAGS = TypeAdapter(list[Annotated[str, Field(min_length=1, max_length=128)]])
# Multipart framing around the file (boundaries, headers, the context and option parts).
_UPLOAD_FRAMING_BYTES = 65536


class DocumentPolicy(BaseModel):
    """10.2 upload `document_policy`: may only tighten the document's policy (1.7)."""
    model_config = ConfigDict(extra="forbid")
    external_transfer: Literal["denied"] | None = None


_DOCUMENT_POLICY = TypeAdapter(DocumentPolicy)


class RunBody(BaseModel):
    """10.2 `POST /v1/runs`."""
    model_config = ConfigDict(extra="forbid")
    context: dict[str, Any] | None = None
    question: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=256)
    requested_scope: dict[str, Any] | None = None
    answer_options: dict[str, Any] | None = None
    model_options: dict[str, Any] | None = None
    wait: bool = False


class ContextBody(BaseModel):
    """`{ context }` of 10.2 cancel."""
    model_config = ConfigDict(extra="forbid")
    context: dict[str, Any] | None = None


class ControlBody(BaseModel):
    """10.2 `{ context, reason? }`. `context` is read by the request-context dependency."""
    model_config = ConfigDict(extra="forbid")
    context: dict[str, Any] | None = None
    reason: str | None = Field(default=None, max_length=1000)


class RetryBody(ControlBody):
    """10.2 retry: `{ context, reason?, source_reading? }`. `source_reading` (2.4): a change to how the source is
    read before it is read again — a field left out keeps, `auto` takes a declaration back. `page_ocr` (2.4): the same
    for the OCR of the page reading."""
    source_reading: SourceReadingChange | None = None
    page_ocr: PageOcr | Literal["auto"] | None = None


# Store codes that are internal signals (store.errors): never shown to API callers.
_INTERNAL_STORE_CODES = frozenset({
    "STATE_VERSION_MISMATCH", "RUN_CANCEL_REQUESTED", "GENERATION_NOT_PREPARING", "DATASET_NOT_PREPARING",
    "DATASET_BATCH_CONFLICT", "DATASET_INCOMPLETE", "PHASE_MISMATCH", "DOCUMENT_PAUSED", "PUBLICATION_NOT_PREPARING",
    "STALE_WORKER", "INTERNAL_ERROR"})


# --- wiring --------------------------------------------------------------------------------------------------


def _base_instructions(config: Config) -> BaseInstructions:
    if config.base_instructions_file is None:
        # The API registers uploads and controls documents; it starts no assessment, so the base instructions
        # are not read here. `ingest-worker --base-instructions` is where they matter.
        return BaseInstructions(version=BASE_NOT_LOADED, text="")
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
    gateway = build_gateway(registry, stores.documents, secrets_dir=config.secrets_root, client=client)
    resources.closers.append(lambda: close_shared(stores))  # the query processes of table datasets
    # The API checks content before providing it (citations of a finished run, direct reads): content not yet
    # assessed is assessed here, with the same assessor as the workers (`GatewayAssessor`).
    return assemble(stores, IngestionSettings(), _base_instructions(config), assessor=GatewayAssessor(gateway),
                    gateway=gateway), kind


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


def _show_info_logs() -> None:
    """The application's INFO logs on stderr, as the workers have them. uvicorn configures only its own loggers,
    so without a root handler only warnings reached the terminal (Python's last-resort handler). A host that
    configured logging itself keeps its configuration."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.INFO)
        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per HTTP request


def create_app(config: Config | None = None, *, ingestion: Ingestion | None = None, agent: AgentService | None = None,
               inline_runs: bool | None = None, models: ModelRegistryService | None = None) -> FastAPI:
    """`models`: the model registry of the settings API; by default the registry behind the ingestion gateway."""
    config = config or Config.from_env()
    _show_info_logs()
    dev_context = development_context(config.dev_actor, config.dev_auth)  # refused outside development
    auth = Auth(config, AuthStore(config.data_dir))
    resources = _Resources()
    store_kind = "provided"
    if ingestion is None:
        ingestion, store_kind = build_ingestion(config, resources)
    if agent is None:
        runtime = ingestion.runtime
        agent = assemble_agent(runtime.stores, ingestion.search, runtime.security, runtime.gateway,
                               clock=runtime.clock)
    if inline_runs is None:
        inline_runs = config.inline_runs or store_kind == "memory"
    runner = f"api-{uuid4()}"
    upload_limit = ingestion.runtime.settings.max_upload_bytes

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            resources.close()

    if models is None:
        models = getattr(ingestion.runtime.gateway, "registry", None)
    app = FastAPI(title="DocumentIndexer", version="0.2.0", lifespan=lifespan)
    app.state.ingestion = ingestion
    app.state.agent = agent
    app.state.services = Services(config, auth, ingestion, agent, models, inline_runs, runner)
    app.state.dev_context = dev_context
    app.state.is_local = auth.local
    if dev_context is not None:
        LOG.warning("INDEXER_DEV_ACTOR is set: loopback requests without a context act as the development user")

    @app.exception_handler(IndexerError)
    async def handle_indexer(request: Request, error: IndexerError):
        return indexer_error_response(request, error)

    @app.exception_handler(AgentError)
    async def handle_agent(request: Request, error: AgentError):
        return contract_response(request, error.error)

    @app.exception_handler(IngestionError)
    async def handle_ingestion(request: Request, error: IngestionError):
        return contract_response(request, error.error)

    @app.exception_handler(SecurityServiceError)
    async def handle_security(request: Request, error: SecurityServiceError):
        return contract_response(request, error.error)

    @app.exception_handler(ModelError)
    async def handle_model(request: Request, error: ModelError):
        return contract_response(request, error.error)

    @app.exception_handler(StoreError)
    async def handle_store(request: Request, error: StoreError):
        if error.code not in _INTERNAL_STORE_CODES and error.error.category != ErrorCategory.INTERNAL:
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
            requested = request.headers.get("x-contract-version")
            if requested and requested.split(".")[0] != CONTRACT_VERSION.split(".")[0]:
                # Contract 0.4 / plan X-02: another major version is refused; no header is not checked.
                response = contract_response(request, make_error(
                    "UNSUPPORTED_CONTRACT_VERSION", "지원하지 않는 계약 버전입니다."))
            else:
                response = await handle_request(request, call_next)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Contract-Version"] = CONTRACT_VERSION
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
                    "LENGTH_REQUIRED", "업로드 크기 정보가 필요합니다."))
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

    @app.get("/v1/context", dependencies=[Depends(auth.require)])
    def request_context_view(context: RequestContextDep):
        """The requester as this API received it and the permissions derived from its role (contract 1.7). The
        web decides which menus to show from these permissions; every endpoint still checks on its own."""
        return {"actor": context.actor.to_contract(),
                "permissions": sorted(permission.value for permission in permissions_for(context.actor)),
                "collection_ids": context.access_scope.collection_ids,
                "development": dev_context is not None}

    # --- ingestion (10.2) ---

    signed_in = [Depends(auth.require)]

    @app.post("/v1/ingest", status_code=202, dependencies=signed_in)
    async def ingest(context: RequestContextDep, file: Annotated[UploadFile, File()],
                     collection_id: Annotated[str | None, Form(min_length=1, max_length=256)] = None,
                     tags: Annotated[str | None, Form()] = None,
                     model_selection: Annotated[str | None, Form()] = None,
                     document_policy: Annotated[str | None, Form()] = None,
                     source_reading: Annotated[str | None, Form()] = None,
                     page_ocr: Annotated[str | None, Form()] = None,
                     conversation_id: Annotated[str | None, Form(min_length=1, max_length=256)] = None,
                     allow_duplicate: Annotated[bool, Form()] = False):
        """Multipart: `file`, `context` (JSON), optional `collection_id` (omitted: the single allowed collection,
        D-10), `tags` (JSON array),
        `model_selection` (JSON object, 1.10), `document_policy` (JSON `{external_transfer?: "denied"}`),
        `source_reading` (JSON `{text_encoding?, delimiter?, header?}`, 2.4: how a text source is read),
        `page_ocr` (JSON `{ocr?: auto|force, dpi?}`, 2.4: the OCR of the page reading),
        `conversation_id`, `allow_duplicate` (10.4)."""
        policy = _parse_json_part(document_policy, _DOCUMENT_POLICY, "document_policy")
        request = UploadRequest(
            context=context, file_name=file.filename or "", stream=file.file, collection_id=collection_id,
            tags=_parse_json_part(tags, _TAGS, "tags") or (),
            model_selection=_parse_json_part(model_selection, _MODEL_SELECTION, "model_selection"),
            document_external_transfer=policy.external_transfer if policy else None,
            source_reading=_parse_json_part(source_reading, _SOURCE_READING, "source_reading"),
            page_ocr=_parse_json_part(page_ocr, _PAGE_OCR, "page_ocr"),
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
    def retry(context: RequestContextDep, document_id: UUID, body: RetryBody):
        return ingestion.control.retry(context, DocumentId(str(document_id)),
                                       body.source_reading, body.page_ocr).model_dump(mode="json")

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

    # --- question runs (10.2) ---

    def finished_view(context, run_id: str, wait: bool) -> dict:
        if wait and inline_runs:
            agent.execute(RunId(run_id), runner)
        elif wait:
            agent.wait(RunId(run_id), config.run_wait_seconds)
        return agent.view(context, RunId(run_id))

    @app.post("/v1/runs", dependencies=signed_in)
    async def create_run(context: RequestContextDep, body: RunBody, background: BackgroundTasks):
        run = await run_in_threadpool(
            agent.create_run, context, body.question, conversation_id=body.conversation_id,
            requested_scope=body.requested_scope, answer_options=body.answer_options,
            model_options=body.model_options)
        if not body.wait:
            if inline_runs:
                background.add_task(agent.execute, run.run_id, runner)
            LOG.info("run %s queued (%s)", run.run_id, "run here" if inline_runs else "a run-worker leases it")
            return JSONResponse(status_code=202, content={"run_id": run.run_id})
        return await run_in_threadpool(finished_view, context, run.run_id, True)

    @app.get("/v1/runs/{run_id}", dependencies=signed_in)
    def get_run(context: RequestContextDep, run_id: str):
        return agent.view(context, RunId(run_id))

    @app.post("/v1/runs/{run_id}/cancel", dependencies=signed_in)
    def cancel_run(context: RequestContextDep, run_id: str, body: ContextBody):
        return agent.cancel(context, RunId(run_id), runner)

    @app.get("/v1/runs/{run_id}/events", dependencies=signed_in)
    async def run_events(context: RequestContextDep, run_id: str,
                         last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None):
        after = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        first = await run_in_threadpool(agent.events, context, RunId(run_id), after)  # 404 before streaming

        async def stream():
            position, batch = after, first
            for _ in range(int(config.run_wait_seconds * 2) + 1):
                for event_id, name, data in batch:
                    position = event_id
                    yield f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                run = await run_in_threadpool(agent.runs.get_run, RunId(run_id))
                if run is None or run.status.value in ("completed", "cancelled", "failed"):
                    rest = await run_in_threadpool(agent.events, context, RunId(run_id), position)
                    for event_id, name, data in rest:
                        yield f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    return
                await asyncio.sleep(0.5)
                batch = await run_in_threadpool(agent.events, context, RunId(run_id), position)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/v1/conversations/{conversation_id}", dependencies=signed_in)
    def get_conversation(context: RequestContextDep, conversation_id: str, cursor: str | None = None):
        return agent.conversation(context, ConversationId(conversation_id), cursor)

    @app.get("/v1/citations/{run_id}/{number}", dependencies=signed_in)
    def open_citation(context: RequestContextDep, run_id: str, number: int):
        opened = agent.open_citation(context, RunId(run_id), number)
        opened["citation"]["region_image_available"] = document_routes.region_image_available(
            app.state.services, opened["citation"]["evidence_ref"])
        return opened

    for module in (document_routes, security_routes, model_routes):
        app.include_router(module.router)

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
        @app.get("/documents", include_in_schema=False)
        @app.get("/reviews", include_in_schema=False)
        def web():
            ancestors = " ".join(["'self'", *config.frame_origins])
            document = (config.web_dir / "index.html").read_text(encoding="utf-8")
            return HTMLResponse(with_base_tag(document, config.public_base_path), headers={
                "Content-Security-Policy": f"frame-ancestors {ancestors}", "Cache-Control": "no-cache"})

    if config.public_base_path:
        app.add_middleware(StripBasePath, base_path=config.public_base_path)
    return app
