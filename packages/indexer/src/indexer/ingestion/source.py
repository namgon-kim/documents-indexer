"""Individual source file provision (contract 4.9 개별 원본 파일 열람·다운로드, 10.2 `GET /v1/ingest/{d}/source`).

The judgment is `access.can_provide_source`: present, inside the access scope, and owner or
`other_document_download`; independent of approval and publication (the uploader and Admin·팀장 can open a
source that waits for approval). A child also needs the rule on its parent. A missing document, a refused one
and a stored object that is gone give the same `DOCUMENT_NOT_FOUND`. The object store is reached only through
this judgment (no direct object URLs).
"""
from dataclasses import dataclass
from typing import BinaryIO

from indexer.access import DocumentFacts, can_provide_source, not_found_error
from indexer.contract.common import DocumentId, RequestContext
from indexer.contract.documents import SourceFile
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.runtime import IngestionRuntime
from indexer.store.errors import StoreError


@dataclass
class SourceStream:
    file: SourceFile
    stream: BinaryIO  # the caller closes it


def _facts(runtime: IngestionRuntime, document_id: DocumentId) -> DocumentFacts | None:
    record = runtime.stores.documents.get_document(document_id)
    if record is None:
        return None
    return DocumentFacts(document=record.document, deleted_at=record.deleted_at)


def open_source(runtime: IngestionRuntime, context: RequestContext, document_id: DocumentId) -> SourceStream:
    facts = _facts(runtime, document_id)
    parent = None
    if facts is not None and facts.document.parent is not None:
        parent = _facts(runtime, facts.document.parent.document_id)
    # Contained child originals: the document store keeps no parent → children index yet, and the upload path
    # registers no children, so a registered source contains none that need their own judgment.
    if facts is None or not can_provide_source(context, facts, parent):
        raise IngestionError(not_found_error())
    try:
        stream = runtime.stores.objects.get(facts.document.file.object_key)
    except StoreError as error:
        if error.code != "RESOURCE_NOT_FOUND":
            raise
        raise IngestionError(not_found_error()) from None
    return SourceStream(facts.document.file, stream)
