"""What the ingestion services, workers and control share: stores, the security service, the model gateway and
the operator settings (plan 2.3 진입점: the API, the CLI and `ingest-worker` build one of these)."""
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

from indexer.contract.common import DataPolicy, DocumentId
from indexer.ingestion.quality import QualityPolicy
from indexer.parsing.contracts import SYNC_PAGE_LIMIT
from indexer.parsing.office_converter import convert
from indexer.search.indexing import SearchIndexes
from indexer.security import SecurityService
from indexer.store.base import Clock, Transactional, utc_now
from indexer.store.datasets.interface import TableDatasetStore
from indexer.store.documents.interface import DocumentStore
from indexer.store.jobs.interface import JobStore
from indexer.store.lease import RetryPolicy
from indexer.store.model.interface import ModelStore
from indexer.store.objects.interface import ObjectStore
from indexer.store.publication.interface import PublicationStore
from indexer.store.security.interface import SecurityStore

# Contract 10.2 / structure 1.1: the upload body is streamed to the object store up to 200 MB.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


class ModelInvoker(Protocol):
    """The part of `model_gateway.ModelGateway` ingestion calls (`decide(call)`, `invoke(call, operation)`)."""

    def decide(self, call: Any) -> Any: ...

    def invoke(self, call: Any, operation: Callable[[Any], Any]) -> Any: ...

    def page_ocr_support(self, decision: Any) -> Any:
        """What the decided document parser declares about the OCR of its page reading (`PageOcrSupport`)."""


@dataclass
class IngestionStores:
    db: Transactional
    documents: DocumentStore
    security: SecurityStore
    jobs: JobStore
    models: ModelStore
    publication: PublicationStore
    objects: ObjectStore
    indexes: SearchIndexes | None = None  # search channels written at publication (module `search`)
    table_datasets: TableDatasetStore | None = None  # table datasets (design table-datasets §6.3)


@dataclass(frozen=True)
class IngestionSettings:
    """Operator settings of the ingestion path. `quality` has no product default (group 1 I-09 확인 필요):
    the operator states what a failed quality gate does. A process that runs no jobs (the API: registration,
    status and control only) leaves it `None`; `Ingestion.worker()` refuses to start without it."""
    quality: QualityPolicy | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    lease_ttl: timedelta = timedelta(minutes=10)
    max_upload_bytes: int = MAX_UPLOAD_BYTES
    operator_policy: DataPolicy | None = None  # operator default data policy combined at upload (contract 1.7)
    # Layout route (`routes.layout`, `workers.layout_run`). Defaults until measured (issue: 분할 크기와 실행 제한).
    parser_timeout_seconds: float | None = None  # read timeout of one parser call; None: the parser's own setting
    layout_call_deadline_seconds: float = 600.0  # how long the job waits for one parser call, whatever it sends
    layout_range_pages: int = 10  # consecutive pages read whole in one call
    layout_unit_attempts: int = 2  # attempts of one unit before it is recorded as failed (a range is split first)
    layout_retry_pages: int = 200  # pages one extraction may send again after failures
    control_poll_seconds: float = 2.0  # how often a job waiting for a call checks pause, deletion and its lease
    refinement_call_limit: int = 200  # model calls one review of a document may make (3.16; unmeasured)
    refinement_deadline_seconds: float = 1800.0  # items not asked by then are failed

    def __post_init__(self):
        if not 1 <= self.layout_range_pages <= SYNC_PAGE_LIMIT:  # a longer range would take an asynchronous API
            raise ValueError(f"layout_range_pages must be 1-{SYNC_PAGE_LIMIT}")


@dataclass
class IngestionRuntime:
    stores: IngestionStores
    security: SecurityService
    settings: IngestionSettings
    gateway: ModelInvoker | None = None
    clock: Clock = utc_now
    converter: Callable[[bytes, str, str], bytes] = convert  # legacy Office files (3.6 `format_conversion`)

    def source_key(self, document_id: DocumentId, sha256: str) -> str:
        """Immutable object key of an uploaded source (4.7: found and removed per document)."""
        return f"{document_prefix(document_id)}/source/{sha256}"


def document_prefix(document_id: DocumentId) -> str:
    return f"documents/{document_id}"
