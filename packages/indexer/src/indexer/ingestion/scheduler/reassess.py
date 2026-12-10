"""The re-assessment of documents only the `disabled` security assessment mode handled (contract 3.13 #51 방식 전환).

A document whose latest assessment record is a skipped one needs a judgment once the mode is `document`. It is
registered (a system reprocess from `assess_security`, reason `policy_change`) wherever that becomes true without a
document missing out:

- the settings save that turns the mode to `document` registers, in its own transaction, every such document that
  can be reprocessed now (`IngestionControl.reassess_skipped`);
- a document still being processed then is registered when its processing ends — its publication committed or its
  first pass held for review — in that transaction.

Both read the mode under the settings lock first (`SecurityService.mode(lock=True)`: a save waits for them and they
for a save), then lock the document rows, so they never cross: whichever commits second sees the other.
"""
from indexer.contract.common import Actor, DocumentId
from indexer.contract.ingestion import ProcessingPhase, SecurityAssessmentMode
from indexer.contract.jobs import JobStatus
from indexer.ingestion.runtime import IngestionRuntime
from indexer.ingestion.scheduler.pipeline import reprocess_extract
from indexer.store.base import new_uuid7
from indexer.store.jobs.interface import NewJob

REASSESSABLE = frozenset({ProcessingPhase.BASIC_PUBLISHED, ProcessingPhase.COMPLETED,
                          ProcessingPhase.HELD_FOR_REVIEW})
_UNFINISHED = frozenset({JobStatus.QUEUED, JobStatus.RETRY_WAIT, JobStatus.PAUSED, JobStatus.LEASED})
REQUEST = {"region_ids": None, "reason": "policy_change", "requested_route": None, "model_selection": None,
           "from_step": "assess_security"}
ACTOR = Actor(actor_type="system", system_component="security_assessment_settings")


def skipped_reassessment(runtime: IngestionRuntime, document_id: DocumentId, mode: SecurityAssessmentMode
                         ) -> NewJob | None:
    """The re-assessment job of a document, in the caller's transaction, when it needs one now: the mode (read by
    the caller under the settings lock) is `document`, its latest record is a skipped one, it is not deleted, its
    processing has ended (a reprocessable phase) and none of its jobs is unfinished. None otherwise — a document
    still processing is registered when that processing ends."""
    if mode != SecurityAssessmentMode.DOCUMENT:
        return None
    stores = runtime.stores
    state = runtime.security.state(document_id)
    if state is None or state.assessment_state != "skipped":
        return None
    record = stores.documents.get_document(document_id)
    processing = stores.documents.get_processing_state(document_id, lock=True)
    if (record is None or record.deleted_at is not None or processing is None
            or processing.phase not in REASSESSABLE
            or any(job.status in _UNFINISHED for job in stores.jobs.list_for_document(document_id))):
        return None
    return reprocess_extract(document_id, str(new_uuid7()), REQUEST, record.document.data_policy,
                             ACTOR.to_contract())
