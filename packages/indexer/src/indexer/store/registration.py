"""Document registration in one transaction (plan F-03 구현 결정 — 생성 연산).

Registers the document metadata, its processing state (`uploaded`, contract 3.1) and its initial security
state (`not_evaluated`, contract 3.13) together; a failure in between leaves none of them. Upload calls this through the ingestion service function (group 1).
The source must already be stored under its immutable object key; an object left unreferenced by a failed
registration is cleaned up or reused by the retry (plan F-03).
Ingestion jobs start only after this returns.
"""
from indexer.contract.ingestion import DocumentSecurityState
from indexer.store.base import FaultHook, Transactional
from indexer.store.documents.interface import DocumentMeta, DocumentStore
from indexer.store.security.interface import SecurityStore


def register_document(db: Transactional, documents: DocumentStore, security: SecurityStore, meta: DocumentMeta,
                      *, faults: FaultHook | None = None) -> DocumentSecurityState:
    """Idempotent for the same metadata (a retry returns the existing state)."""
    with db.transaction():
        documents.create_document(meta)
        if faults:
            faults.check("register_document.after_meta")
        documents.create_processing_state(meta.document_id)
        return security.create_initial_state(meta.document_id)
