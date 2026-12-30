"""Upload registration: the one ingestion service function every entrypoint (API, CLI, others) calls
(contract 2.4, 3.13, 10.2 `POST /v1/ingest`; plan F-03 등록 완료 경계, group 1 I-03 step 1).

1. The requester needs `document_upload`; the collection must be inside the request's access scope.
2. The body is streamed to a local spool file with its SHA-256 and size (`UPLOAD_LIMIT` over the limit), then the
   format is detected from the name and the content (`formats.detect_format`).
3. Duplicates: only documents the requester can see through the progress-status path, not deleting or deleted,
   count (`access.visible_duplicate_candidates`). Then `DUPLICATE_DOCUMENT` names only those. A same-hash
   document the requester cannot see changes nothing: the upload is registered as a new document and nothing
   about the other document shows (4.9 비노출).
4. The source is stored under its immutable key (`documents/<id>/source/<sha256>`), then, in one transaction
   serialized per source hash, the duplicate check is repeated, the document metadata with the uploader as
   owner, its processing state (`uploaded`) and security state (`not_evaluated`) are registered and the
   `inspect` job is enqueued. If that transaction fails the stored object is removed again.
"""
import hashlib
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, Literal

from indexer.access import (
    DocumentFacts,
    has_permission,
    permission_denied_error,
    visible_duplicate_candidates,
)
from indexer.contract.base import canonical_hash
from indexer.contract.common import (
    CollectionId,
    ConversationId,
    DataPolicy,
    DocumentId,
    JobId,
    Permission,
    RequestContext,
    combine_policies,
)
from indexer.contract.documents import DocumentFormat, PageOcr, SourceReading, Validity
from indexer.contract.errors import make_error
from indexer.contract.model_refs import ModelSelection
from indexer.contract.review import RefinementSelection
from indexer.ingestion import page_ocr
from indexer.ingestion.errors import IngestionError, ingestion_error
from indexer.ingestion.formats import detect_format
from indexer.ingestion.runtime import IngestionRuntime
from indexer.ingestion.scheduler.pipeline import upload_inspect
from indexer.ingestion.source_reading import declare
from indexer.model_gateway import ModelError, validate_selection
from indexer.store.base import new_uuid7
from indexer.store.documents.interface import DocumentMeta
from indexer.store.objects.interface import CHUNK_SIZE
from indexer.store.registration import register_document


@dataclass(frozen=True)
class UploadRequest:
    context: RequestContext
    file_name: str
    stream: BinaryIO
    collection_id: CollectionId | None = None  # omitted: the single allowed collection (D-10)
    tags: Sequence[str] = ()
    access_tags: Sequence[str] = ()
    model_selection: ModelSelection | None = None
    document_external_transfer: Literal["denied"] | None = None  # 10.2 `document_policy` (only tightens)
    conversation_id: ConversationId | None = None
    allow_duplicate: bool = False
    page_ocr: PageOcr | Mapping[str, Any] | None = None  # contract 2.4: the OCR of the page reading
    refinement: RefinementSelection | None = None  # contract 3.16: the review stages asked for
    source_reading: SourceReading | Mapping[str, Any] | None = None  # contract 2.4: how a text source is read  # existing upload option (10.4): register even when a duplicate is visible


@dataclass(frozen=True)
class UploadResult:
    document_id: DocumentId
    job_id: JobId
    format: DocumentFormat
    size_bytes: int
    sha256: str


@dataclass
class _Spooled:
    path: Path
    size: int
    sha256: str
    folder: str = field(repr=False, default="")


def _spool(stream: BinaryIO, limit: int) -> _Spooled:
    folder = tempfile.mkdtemp(prefix="upload-")
    path = Path(folder) / "body"
    digest, size = hashlib.sha256(), 0
    try:
        with path.open("wb") as target:
            while chunk := stream.read(CHUNK_SIZE):
                size += len(chunk)
                if size > limit:
                    raise IngestionError(ingestion_error("UPLOAD_LIMIT", "파일 크기 제한을 초과했습니다."))
                digest.update(chunk)
                target.write(chunk)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return _Spooled(path, size, digest.hexdigest(), folder)


def _document_policy(request: UploadRequest, operator: DataPolicy | None) -> DataPolicy:
    """Contract 1.7: request policy, operator default and the upload's `document_policy`; most restrictive wins."""
    parts = [request.context.data_policy, *([operator] if operator else [])]
    if request.document_external_transfer == "denied":
        parts.append(DataPolicy(external_transfer="denied", policy_version="document"))
    if len(parts) == 1:
        return request.context.data_policy
    return DataPolicy(external_transfer=combine_policies(*parts), policy_version=canonical_hash(
        [[part.external_transfer, part.policy_version] for part in parts]))


def upload_collection(context: RequestContext, requested: CollectionId | None) -> CollectionId:
    """D-10: a given collection is used when the requester's scope allows it; an omitted one is the single
    distinct allowed collection. Anything else (outside the scope, several, none, no list) is `INVALID_REQUEST`;
    no default collection is assigned."""
    scope = context.access_scope.collection_ids
    if requested is not None:
        if scope is not None and requested not in scope:
            raise IngestionError(make_error("INVALID_REQUEST", "이 컬렉션에는 업로드할 수 없습니다."))
        return requested
    allowed = set(scope or ())
    if len(allowed) != 1:
        raise IngestionError(make_error("INVALID_REQUEST", "업로드할 컬렉션을 지정해 주세요."))
    return allowed.pop()


class UploadService:
    def __init__(self, runtime: IngestionRuntime):
        self.runtime = runtime

    @staticmethod
    def _reading(request: UploadRequest) -> SourceReading | None:
        """What the uploader declared (`SourceReading`); a declaration is checked against the format in `_register`
        once the format is detected, and a malformed one is refused here."""
        reading = request.source_reading
        if reading is None or isinstance(reading, SourceReading):
            return reading
        try:
            return SourceReading.model_validate(dict(reading))
        except ValueError as error:
            raise IngestionError(make_error("INVALID_REQUEST", "source_reading 값이 올바르지 않습니다.")) from error

    def _check_request(self, request: UploadRequest) -> UploadRequest:
        """The request with its collection settled (D-10), or the refusal."""
        context = request.context
        if not has_permission(context, Permission.DOCUMENT_UPLOAD):
            raise IngestionError(permission_denied_error())
        request = replace(request, collection_id=upload_collection(context, request.collection_id))
        if not request.file_name or "/" in request.file_name or "\\" in request.file_name:
            raise IngestionError(make_error("INVALID_REQUEST", "파일 이름이 올바르지 않습니다."))
        try:
            validate_selection(request.model_selection, "upload")
        except ModelError as error:  # the gateway's selection error carries the contract error
            raise IngestionError(error.error) from error
        return request

    def _visible_duplicates(self, context: RequestContext, sha256: str) -> list[DocumentFacts]:
        documents = self.runtime.stores.documents
        candidates = [DocumentFacts(document=record.document, deleted_at=record.deleted_at,
                                    processing=documents.get_processing_state(record.document.document_id))
                      for record in documents.find_by_source_hash(sha256)]
        parents = {}
        for facts in candidates:
            if facts.document.parent is not None:
                parent = documents.get_document(facts.document.parent.document_id)
                if parent is not None:
                    parents[parent.document.document_id] = DocumentFacts(document=parent.document,
                                                                         deleted_at=parent.deleted_at)
        return visible_duplicate_candidates(context, candidates, parents)

    def _duplicate_error(self, visible: list[DocumentFacts]) -> IngestionError:
        return IngestionError(ingestion_error(
            "DUPLICATE_DOCUMENT", "이미 등록된 문서입니다.",
            document_ids=",".join(facts.document_id for facts in visible),
            file_names=",".join(facts.document.file.file_name for facts in visible)))

    def register(self, request: UploadRequest) -> UploadResult:
        request = self._check_request(request)
        runtime, stores = self.runtime, self.runtime.stores
        spooled = _spool(request.stream, runtime.settings.max_upload_bytes)
        try:
            if spooled.size == 0:
                raise IngestionError(ingestion_error("INVALID_FORMAT", "빈 파일입니다."))
            detected = detect_format(spooled.path, request.file_name, self._reading(request))
            if not request.allow_duplicate and (visible := self._visible_duplicates(request.context, spooled.sha256)):
                raise self._duplicate_error(visible)
            document_id = DocumentId(new_uuid7())
            key = runtime.source_key(document_id, spooled.sha256)
            with spooled.path.open("rb") as body:
                stores.objects.put(key, body)
            try:
                job = self._register(request, document_id, key, spooled, detected.format, detected.media_type)
            except BaseException:
                stores.objects.delete(key)  # nothing references it (plan F-03 미참조 객체 정리)
                raise
            return UploadResult(document_id, job.job_id, detected.format, spooled.size, spooled.sha256)
        finally:
            shutil.rmtree(spooled.folder, ignore_errors=True)

    def _register(self, request: UploadRequest, document_id: DocumentId, key: str, spooled: _Spooled,
                  document_format: DocumentFormat, media_type: str):
        stores, context = self.runtime.stores, request.context
        values = {
            "document_id": document_id, "collection_id": request.collection_id, "tags": list(request.tags),
            "title": None,
            "file": {"file_name": request.file_name, "media_type": media_type, "size_bytes": spooled.size,
                     "sha256": spooled.sha256, "object_key": key},
            # A new upload revises nothing and has no effective date: `effective` (2.4). `superseded`/`scheduled`
            # come from the revision feature; `unknown` is for documents whose state cannot be known (no such
            # path exists: there is no migration of old documents).
            "format": document_format, "category_segments": None, "validity": Validity.EFFECTIVE,
            "effective_date": None, "language": None, "access_tags": list(request.access_tags),
            "data_policy": _document_policy(request, self.runtime.settings.operator_policy),
            "owner": context.actor, "created_at": self.runtime.clock(),
            "retention": {"retention_expires_at": None, "legal_hold": False},
        }
        if request.model_selection:
            values["model_selection"] = request.model_selection
        if declared := declare(request.source_reading, document_format):
            values["source_reading"] = declared
        if declared_ocr := page_ocr.declare(request.page_ocr, document_format):
            values["page_ocr"] = declared_ocr
        if request.refinement is not None:
            values["refinement"] = request.refinement
        if request.conversation_id is not None:
            values["conversation_id"] = request.conversation_id
        meta = DocumentMeta.model_validate(values)
        # what is in force for the page reading must be something the parser the document would use can take (2.4)
        gateway = self.runtime.gateway
        page_ocr.check(gateway, meta, page_ocr.resolve(
            document_format, requested=None, document=meta.page_ocr, operator=page_ocr.operator_default(gateway)))
        with stores.db.transaction():
            stores.documents.lock_source_hash(spooled.sha256)
            if not request.allow_duplicate and (visible := self._visible_duplicates(context, spooled.sha256)):
                raise self._duplicate_error(visible)
            register_document(stores.db, stores.documents, stores.security, meta)
            return stores.jobs.enqueue(upload_inspect(document_id))
