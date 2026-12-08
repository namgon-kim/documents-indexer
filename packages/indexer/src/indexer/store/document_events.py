"""Document progress events (contract 10.3 `document.*`; plan X-11 구현 결정: a per-document event log next to
`RunStore.append_event`, with an `id` that increases monotonically inside the document).

The stores append an event in the same transaction as the state change it reports, so an event exists exactly
when the change was written: `document.phase` with a phase change (`DocumentStore.transition`),
`document.control` with a recorded control or reprocess request (`DocumentStore.record_change`) and
`document.security` with a change of the approval or assessment state (`SecurityStore.record_assessment`,
`record_decision`). `document.reprocess` reports the progress of a reprocess (its `ReprocessStatus.state`): the
ingestion worker appends it after each step of a reprocess job (`DocumentStore.append_event`), since the
document's own state does not change while the active generation stays published; the status view computes
the state from the jobs, the event only tells the client to look again. `document.region` is not produced: no region store exists yet.

Events carry no document content. Who may receive which event (10.3) is decided by the API at delivery time.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from indexer.contract.common import DocumentId
from indexer.contract.ingestion import DocumentProcessingState, DocumentSecurityState

MEMORY_TABLE = "documents.events"
CONTROL_ACTIONS = frozenset({"cancel", "pause", "resume", "retry", "reprocess"})


@dataclass(frozen=True)
class DocumentEvent:
    document_id: DocumentId
    event_id: int
    event: str
    data: dict[str, Any]
    recorded_at: datetime


def phase_data(before: DocumentProcessingState | None, after: DocumentProcessingState) -> dict[str, Any] | None:
    """`document.phase` data when the phase or the refinement progress changed, else None."""
    if before is not None and before.phase == after.phase and before.refinement_progress == after.refinement_progress:
        return None
    return {"phase": after.phase.value, "refinement_progress": after.refinement_progress}


def security_data(before: DocumentSecurityState | None, after: DocumentSecurityState) -> dict[str, Any] | None:
    """`document.security` data (approval and assessment state only, never findings) when either changed."""
    if before is not None and (before.approval_state, before.assessment_state) == (
            after.approval_state, after.assessment_state):
        return None
    return {"approval_state": after.approval_state.value, "assessment_state": after.assessment_state}


def control_data(action: str, accepted: bool, paused: bool) -> dict[str, Any] | None:
    """`document.control` data for a control or reprocess request (other change events are not reported)."""
    if str(action) not in CONTROL_ACTIONS:
        return None
    return {"action": str(action), "accepted": accepted, "paused": paused}


# --- memory --------------------------------------------------------------------------------------------------


def append_memory(db, document_id: DocumentId, event: str, data: dict[str, Any] | None, now: datetime) -> None:
    """Append inside the caller's transaction (`MemoryDatabase` serializes every transaction)."""
    if data is None:
        return
    events = db.table(MEMORY_TABLE).get(document_id, ())
    db.table(MEMORY_TABLE)[document_id] = (*events, DocumentEvent(document_id, len(events) + 1, event, dict(data),
                                                                   now))


def list_memory(db, document_id: DocumentId, after_event_id: int) -> list[DocumentEvent]:
    with db.transaction():
        return [item for item in db.table(MEMORY_TABLE).get(document_id, ()) if item.event_id > after_event_id]


# --- PostgreSQL ------------------------------------------------------------------------------------------------


def append_postgres(db, conn, document_id: DocumentId, event: str, data: dict[str, Any] | None,
                    now: datetime) -> None:
    """Append at the end of the caller's transaction (`Database.before_commit`). Producers hold different row
    locks (processing, security state, change events), so the per-document id is serialized by a
    transaction-scoped advisory lock. Taken last, after every row lock of the transaction, that lock never
    waits for a row lock while held: it adds no lock cycle to the row-lock order (document → processing →
    security state → jobs), whatever the transaction locks before it. The insert's foreign key takes a key share
    lock on the document row, so that lock is taken first: a producer appending alone (a worker's progress event)
    waits for a control request holding the document row before it holds the advisory lock that request needs."""
    from indexer.store.db import jsonb

    if data is None:
        return

    def append(conn) -> None:
        db.one(conn, "SELECT 1 FROM {documents}.documents WHERE document_id = %s FOR KEY SHARE", (document_id,))
        db.run(conn, "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"document-events:{document_id}",))
        row = db.one(conn, "SELECT coalesce(max(event_id), 0) + 1 AS next FROM {documents}.events "
                           "WHERE document_id = %s", (document_id,))
        db.run(conn, """INSERT INTO {documents}.events (document_id, event_id, event, data, recorded_at)
            VALUES (%s, %s, %s, %s, %s)""", (document_id, row["next"], event, jsonb(data), now))

    db.before_commit(append)


def list_postgres(db, document_id: DocumentId, after_event_id: int) -> list[DocumentEvent]:
    with db.transaction() as conn:
        rows = db.all(conn, """SELECT event_id, event, data, recorded_at FROM {documents}.events
            WHERE document_id = %s AND event_id > %s ORDER BY event_id""", (document_id, after_event_id))
    return [DocumentEvent(document_id, row["event_id"], row["event"], row["data"], row["recorded_at"])
            for row in rows]
