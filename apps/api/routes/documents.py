"""Document endpoints of contract 10.2 besides upload and control: the document list (4.9 문서 목록), progress
events (10.3), source units, regions, the element view, reprocessing (3.12) and tags/access tags.

Access names are those of 4.9: progress status (`can_view_status`), content (`can_access` and
provision, or the approval review path for `document_approval`), change requests
(`IngestionControl`, `check_change_request`). A missing and an inaccessible document give the same 404.
"""
import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import Response, StreamingResponse
from indexer.access import (
    DocumentFacts,
    build_status_view,
    can_access,
    can_review_approval,
    can_view_security_state,
    can_view_status,
    is_owner,
    is_processing,
    not_found_error,
)
from indexer.contract.common import Permission, RequestContext, access_fingerprint
from indexer.contract.documents import Document, PageOcr, SourceReadingChange
from indexer.contract.errors import make_error
from indexer.contract.values import Continuation, ElementRange, Page
from indexer.ingestion import region_image as region_images
from indexer.ingestion.assembly import dataset_access
from indexer.ingestion.conversion import generation_object
from indexer.ingestion.errors import IngestionError
from indexer.store.base import cursor_binding, decode_cursor, encode_cursor
from indexer.store.errors import StoreError
from indexer.tools.common import ToolFailure
from indexer.tools.read import element_view
from pydantic import Field, TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool

from apps.api.deps import Body, Services, ServicesDep, document_id, not_found, require_permission, signed_in
from apps.api.request_context import RequestContextDep

router = APIRouter(dependencies=[Depends(signed_in)])
PAGE_SIZE = 100
LIST_STATUS = "api.documents.list"
LIST_SOURCE_UNITS = "api.documents.source_units"
_RANGE = TypeAdapter(ElementRange)


class ReprocessBody(Body):
    reason: Literal["query_time", "operator", "user_request", "policy_change", "model_version_change",
                    "user_override"]
    region_ids: list[str] | None = None
    requested_route: str | None = None
    from_step: Literal["assess_security", "extract", "build_model", "represent", "embed"] | None = None
    model_selection: dict[str, list[str]] | None = None
    source_reading: SourceReadingChange | None = None
    page_ocr: PageOcr | Literal["auto"] | None = None
    scope: Literal["all", "unprocessed"] | None = None


class TagsBody(Body):
    tags: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(max_length=100)


class AccessTagsBody(Body):
    access_tags: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(max_length=100)


# --- shared judgments ----------------------------------------------------------------------------------------


def _facts(s: Services, doc_id) -> tuple[DocumentFacts, DocumentFacts | None]:
    facts = s.ingestion.control.facts(doc_id)
    if facts is None:
        raise not_found()
    parent = None
    if facts.document.parent is not None:
        parent = s.ingestion.control.facts(facts.document.parent.document_id)
    return facts, parent


def content_access(s: Services, context: RequestContext, doc_id) -> tuple[DocumentFacts, Literal["general", "review"]]:
    """4.9: the general content path (`can_access`) or, for `document_approval`, the approval review path."""
    facts, parent = _facts(s, doc_id)
    if can_access(context, None, facts, parent):
        return facts, "general"
    if can_review_approval(context, facts):
        return facts, "review"
    raise not_found()


# --- list ----------------------------------------------------------------------------------------------------


@router.get("/v1/documents")
def list_documents(context: RequestContextDep, s: ServicesDep, cursor: str | None = None,
                   unprocessed: bool = False):
    """4.9 문서 목록: documents the requester may see through the progress-status path, each as its
    `DocumentStatusView`. `unprocessed`: only documents whose active generation leaves ranges a parser did not
    read (`DocumentStatusView.reading.unprocessed`). Document attributes (collection, tags, format, size) are added for documents the
    requester may access (`can_access`) or owns; other documents carry the status view only."""
    stores = s.ingestion.runtime.stores

    def visible(document: Document) -> bool:
        if not can_view_status(context, DocumentFacts(document=document)):
            return False
        if not unprocessed:
            return True
        facts = s.ingestion.control.facts(document.document_id)
        reading = s.ingestion.control.reading(facts, stores.jobs.list_for_document(document.document_id)) \
            if facts is not None else None
        return reading is not None and reading.unprocessed > 0

    page = stores.documents.list_documents(visible, cursor, PAGE_SIZE,
                                           conditions={"fingerprint": access_fingerprint(context),
                                                       "unprocessed": unprocessed},
                                           operation=LIST_STATUS)
    items = []
    for document in page.items:
        facts = s.ingestion.control.facts(document.document_id)
        if facts is None:
            continue
        parent = (s.ingestion.control.facts(document.parent.document_id) if document.parent else None)
        view = build_status_view(context, facts, parent, reprocess=s.ingestion.control.reprocess_status(facts),
                                 reading=s.ingestion.control.reading(
                                     facts, stores.jobs.list_for_document(document.document_id)))
        if view is None:
            continue
        item: dict[str, Any] = {"status": view.model_dump(mode="json")}
        if can_access(context, None, facts, parent) or is_owner(context.actor.user_id, document):
            item["document"] = {"collection_id": document.collection_id, "tags": document.tags,
                                "access_tags": document.access_tags, "format": document.format.value,
                                "size_bytes": document.file.size_bytes, "created_at": document.created_at.isoformat(),
                                "title": document.title}
        items.append(item)
    return {"items": items, "continuation": page.continuation.to_contract(), "total_count": None}


# --- events (10.3) -------------------------------------------------------------------------------------------


def _sse(event_id: int, name: str, data: dict) -> str:
    return f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def deliverable(context: RequestContext, facts: DocumentFacts, parent: DocumentFacts | None, name: str) -> bool:
    """10.3 per-recipient filter: phase, control, reprocess and extraction progress for the progress-status path,
    security for the owner and `document_approval`, regions for content access."""
    if name in ("document.phase", "document.control", "document.reprocess", "document.extraction"):
        return True  # the stream stops as soon as the progress-status path no longer allows the requester
    if name == "document.security":
        return can_view_security_state(context, facts.document)
    if name == "document.region":
        return can_access(context, None, facts, parent) or can_review_approval(context, facts)
    return False


@router.get("/v1/documents/{doc}/events")
async def document_events(context: RequestContextDep, s: ServicesDep, doc: UUID,
                          last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None):
    """`text/event-stream` of the document's events after `Last-Event-ID`. Each batch is filtered for the
    requester with the current values; the stream ends when the document is no longer processing (after the
    remaining events) or no longer visible, and otherwise after the configured wait (the client reconnects)."""
    target = document_id(doc)
    after = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
    await run_in_threadpool(s.ingestion.control.status, context, target)  # 404 before streaming
    stores = s.ingestion.runtime.stores

    def batch(position: int) -> tuple[list[tuple[int, str, dict]], bool, int]:
        try:
            facts, parent = _facts(s, target)
        except IngestionError:
            return [], True, position
        if not can_view_status(context, facts, parent):
            return [], True, position
        events = stores.documents.list_events(target, position)
        last = events[-1].event_id if events else position
        sent = [(item.event_id, item.event, item.data) for item in events
                if deliverable(context, facts, parent, item.event)]
        return sent, not is_processing(facts), last

    async def stream():
        position, idle = after, 0
        for _ in range(int(s.config.run_wait_seconds * 2) + 1):
            events, finished, position = await run_in_threadpool(batch, position)
            for event_id, name, data in events:
                yield _sse(event_id, name, data)
            if finished:
                return
            idle = 0 if events else idle + 1
            if idle and idle % 30 == 0:
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


# --- content -------------------------------------------------------------------------------------------------


@router.get("/v1/documents/{doc}/source-units")
def source_units(context: RequestContextDep, s: ServicesDep, doc: UUID, cursor: str | None = None):
    """`Page<SourceUnit>` of the pre-inspection (3.2); content access."""
    target = document_id(doc)
    _, path = content_access(s, context, target)
    binding = cursor_binding(LIST_SOURCE_UNITS, {"document_id": target, "fingerprint": access_fingerprint(context)})
    start = int(decode_cursor(cursor, binding) or 0)
    units = s.ingestion.runtime.stores.documents.list_source_units(target)
    chunk = units[start:start + PAGE_SIZE]
    if path == "general":
        chunk = _checked_labels(s, target, chunk)
        if content_access(s, context, target)[1] != "general":  # access with the values current right now
            raise not_found()
    more = start + PAGE_SIZE < len(units)
    page = Page(items=chunk, continuation=Continuation(
        has_more=more, next_cursor=encode_cursor(str(start + PAGE_SIZE), binding) if more else None),
        total_count=len(units))
    return page.to_contract()


def _checked_labels(s: Services, target, units: list) -> list:
    """4.9 provision of what a source unit carries from the source itself: a label that is not its number (an XLSX
    sheet name, an HWP/HWPX section label) is left out (`label = null`) when the document is no longer provided;
    the unit itself stays listed. The approval review path keeps its exception."""
    if s.ingestion.security.provisionable(target):
        return units
    return [unit.model_copy(update={"label": None}) if unit.label and unit.label != str(unit.ordinal) else unit
            for unit in units]


def _no_region_store() -> IngestionError:
    return IngestionError(make_error("CAPABILITY_UNAVAILABLE", "영역 정보는 아직 제공하지 않습니다."))


@router.get("/v1/documents/{doc}/regions")
def regions(context: RequestContextDep, s: ServicesDep, doc: UUID, status: str | None = None,
            content_type: str | None = None, cursor: str | None = None):
    """Regions (3.5) are not stored yet: after the content access check, `CAPABILITY_UNAVAILABLE` (an empty
    page would claim the document has no regions)."""
    content_access(s, context, document_id(doc))
    raise _no_region_store()


@router.get("/v1/documents/{doc}/regions/{region_id}/image")
def region_image(context: RequestContextDep, s: ServicesDep, doc: UUID, region_id: str,
                 generation: Annotated[int | None, Query(ge=1)] = None):
    """The original picture of the region (1.5), PNG. The picture shows more than one element's text, so on the
    general path the document must be provided."""
    target = document_id(doc)
    facts, path = content_access(s, context, target)
    stores = s.ingestion.runtime.stores
    chosen = generation or _default_generation(stores, target, path)
    elements = _all_elements(stores, target, chosen) if chosen else []
    element = next((item for item in elements if region_id in item.region_ids), None)
    if element is None or not region_images.offers(facts.document.format, element.quality_status):
        raise IngestionError(not_found_error("evidence"))
    if path == "general" and not s.ingestion.security.provisionable(target):
        raise IngestionError(not_found_error("evidence"))
    with tempfile.TemporaryDirectory(prefix="region-") as folder:
        try:
            key = generation_object(stores.objects, facts.document, chosen)
            name = facts.document.file.file_name if key == facts.document.file.object_key else key
            source = Path(folder) / f"source{Path(name).suffix}"
            with stores.objects.get(key) as stream, source.open("wb") as copy:
                shutil.copyfileobj(stream, copy)
        except StoreError as error:
            if error.code != "RESOURCE_NOT_FOUND":  # no file to take the picture from
                raise
            raise IngestionError(not_found_error("evidence")) from None
        picture = region_images.render(source, facts.document.format, element, region_id,
                                       stores.documents.list_source_units(target), len(elements))
    if picture is None:
        raise IngestionError(not_found_error("evidence"))
    if content_access(s, context, target)[1] != path:  # access with the values current right now
        raise IngestionError(not_found_error("evidence"))
    return Response(content=picture, media_type="image/png",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def region_image_available(s: Services, evidence: dict) -> bool:
    """`Citation.region_image_available` (9.3): the evidence was not read from the source's own text and its
    document's format has pictures to show. The caller has already judged access to the evidence."""
    facts = [s.ingestion.control.facts(document_id(item)) for item in evidence["document_ids"]]
    return any(item is not None and region_images.offers(item.document.format, evidence["quality_status"])
               for item in facts)


def _default_generation(stores, target, path: str) -> int | None:
    """The generation a content read takes: the active one, or on the approval path else the latest."""
    state = stores.models.generation_state(target)
    return state and (state.active_generation or (state.latest_generation if path == "review" else None))


def _all_elements(stores, target, generation: int) -> list:
    elements, cursor = [], None
    while True:
        page = stores.models.list_elements(target, generation, cursor=cursor, limit=1000)
        elements += page.items
        cursor = page.continuation.next_cursor
        if not page.continuation.has_more:
            return elements


@router.get("/v1/documents/{doc}/elements/{element_id}")
def element(context: RequestContextDep, s: ServicesDep, doc: UUID, element_id: str,
            generation: Annotated[int | None, Query(ge=1)] = None, range: str | None = None):
    """`ReadView` (6.4) of one stored element. General path: `can_access` and provision (4.9), default generation the active one. Approval review path: no check, default generation the
    active or else the latest one (a pending document may have none active)."""
    target = document_id(doc)
    _, path = content_access(s, context, target)
    try:
        element_range = _RANGE.validate_json(range) if range else None
    except ValidationError as error:
        raise IngestionError(make_error("INVALID_REQUEST", "range 값을 확인해 주세요.")) from error
    stores = s.ingestion.runtime.stores
    chosen = generation or _default_generation(stores, target, path)
    if not chosen:
        raise IngestionError(not_found_error("evidence"))
    stored = stores.models.get_element(target, chosen, element_id)
    if stored is None:
        raise IngestionError(not_found_error("evidence"))
    try:
        datasets = dataset_access(stores)
        view = element_view(stores.models, stored, element_range, datasets=datasets)
    except ToolFailure as failure:  # a range the view cannot apply, a dataset that is gone
        raise IngestionError(failure.error) from failure
    if path == "general":
        if not s.ingestion.security.provisionable(target):
            raise IngestionError(not_found_error("evidence"))
        if content_access(s, context, target)[1] != "general":  # access with the values current right now
            raise IngestionError(not_found_error("evidence"))
    facts = s.ingestion.control.facts(target)
    shown = (facts is not None and bool(stored.region_ids)
             and region_images.offers(facts.document.format, stored.quality_status))
    return view.model_copy(update={"region_image_available": shown}).to_contract()


# --- changes -------------------------------------------------------------------------------------------------


class RefinementBody(Body):
    """3.16: the review stages to run. `confirm_rerun_b`: the person knows that correcting after quality improvement
    judges that again."""
    stages: list[Literal["a", "b"]] = Field(min_length=1)
    confirm_rerun_b: bool = False


@router.get("/v1/documents/{doc}/refinement")
def refinement(context: RequestContextDep, s: ServicesDep, doc: UUID):
    return s.ingestion.control.refinement(context, document_id(doc))


@router.post("/v1/documents/{doc}/refinement", status_code=202)
def refine(context: RequestContextDep, s: ServicesDep, doc: UUID, body: RefinementBody):
    return s.ingestion.control.refine(context, document_id(doc), stages=body.stages,
                                      confirm_rerun_b=body.confirm_rerun_b)


class SuggestionDecisions(Body):
    accept: list[str] = Field(default_factory=list)
    reject: list[str] = Field(default_factory=list)


@router.get("/v1/documents/{doc}/typo-suggestions")
def typo_suggestions(context: RequestContextDep, s: ServicesDep, doc: UUID,
                     source_unit_id: Annotated[str | None, Query()] = None):
    """3.16: the open suggestions of the active generation by source unit, each with the text it is in. They quote
    the content, so content access is needed (4.9)."""
    content_access(s, context, document_id(doc))
    found = s.ingestion.control.suggestions(context, document_id(doc))
    if found is None:
        return {"generation": None, "units": [], "pending": 0}
    generation, suggestions, pending = found
    models = s.ingestion.runtime.stores.models
    ordinals = {unit.source_unit_id: (unit.unit_kind.value, unit.ordinal)
                for unit in models.list_source_units(document_id(doc), generation)}
    units: dict[str, list] = {}
    for item in suggestions:
        if source_unit_id not in (None, item.source_unit_id):
            continue
        element = models.get_element(document_id(doc), generation, item.element_id)
        if element is not None:
            units.setdefault(item.source_unit_id, []).append({**item.to_contract(), "text": element.text})
    return {"generation": generation, "pending": pending, "units": [
        {"source_unit_id": unit, "unit_kind": ordinals[unit][0], "ordinal": ordinals[unit][1], "suggestions": items}
        for unit, items in sorted(units.items(), key=lambda pair: ordinals[pair[0]])]}


@router.post("/v1/documents/{doc}/typo-suggestions/decisions", status_code=202)
def decide_typo_suggestions(context: RequestContextDep, s: ServicesDep, doc: UUID, body: SuggestionDecisions):
    content_access(s, context, document_id(doc))
    return s.ingestion.control.decide_suggestions(context, document_id(doc), accept=body.accept, reject=body.reject)


@router.post("/v1/documents/{doc}/reprocess", status_code=202)
def reprocess(context: RequestContextDep, s: ServicesDep, doc: UUID, body: ReprocessBody):
    return s.ingestion.control.reprocess(context, document_id(doc), reason=body.reason, region_ids=body.region_ids,
                                         requested_route=body.requested_route, from_step=body.from_step,
                                         model_selection=body.model_selection, source_reading=body.source_reading,
                                         page_ocr=body.page_ocr, scope=body.scope)


class ReprocessUnprocessedBody(Body):
    document_ids: list[UUID] = Field(min_length=1, max_length=500)


@router.post("/v1/documents/reprocess-unprocessed", status_code=202)
def reprocess_unprocessed(context: RequestContextDep, s: ServicesDep, body: ReprocessUnprocessedBody):
    """3.12 일괄 재처리: the operator picks the documents; each gets its own `ReprocessRequest` (`reason = operator`,
    `scope = unprocessed`) as a manual action. A document that cannot be reprocessed says why and the others go on."""
    require_permission(context, Permission.OTHER_DOCUMENT_ACCESS)
    results = []
    for doc in body.document_ids:
        try:
            outcome = s.ingestion.control.reprocess(context, document_id(doc), reason="operator", scope="unprocessed")
            results.append({"document_id": str(doc), **outcome})
        except IngestionError as error:
            results.append({"document_id": str(doc), "accepted": False,
                            "error": {"code": error.error.code, "message": error.error.message}})
    return {"results": results}


@router.put("/v1/documents/{doc}/tags")
def put_tags(context: RequestContextDep, s: ServicesDep, doc: UUID, body: TagsBody):
    tags = s.ingestion.control.set_tags(context, document_id(doc), body.tags)
    return {"document_id": str(doc), "tags": tags}


@router.put("/v1/documents/{doc}/access-tags")
def put_access_tags(context: RequestContextDep, s: ServicesDep, doc: UUID, body: AccessTagsBody):
    access_tags = s.ingestion.control.set_access_tags(context, document_id(doc), body.access_tags)
    return {"document_id": str(doc), "access_tags": access_tags}
