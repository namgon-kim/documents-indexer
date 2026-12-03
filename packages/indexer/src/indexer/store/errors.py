"""Errors raised by stores. Each code is the contract code of the rule the store enforces."""
from indexer.contract.errors import COMMON_CODES, Error, ErrorCategory, make_error

STORE_CODES: dict[str, ErrorCategory] = {
    "STALE_WORKER": ErrorCategory.CONFLICT,  # 3.15
    "SECURITY_DECISION_STALE": ErrorCategory.CONFLICT,  # 3.15
    "OBJECT_IMMUTABLE": ErrorCategory.CONFLICT,  # 4.8
    "RUN_NOT_FOUND": ErrorCategory.NOT_FOUND,  # 8.7
    "RUN_LEASE_CONFLICT": ErrorCategory.CONFLICT,  # 8.7
    "RUN_ALREADY_FINISHED": ErrorCategory.CONFLICT,  # 8.7
    "MODEL_NOT_FOUND": ErrorCategory.NOT_FOUND,  # 1.10
    "PROVIDER_NOT_FOUND": ErrorCategory.NOT_FOUND,  # 1.10
    "MODEL_IN_USE": ErrorCategory.CONFLICT,  # 1.10
    "CURSOR_INVALID": ErrorCategory.INVALID_REQUEST,  # 1.9, defined in 6.9
    # Raw store signals stay internal. Contract 4.5/8.6 define compare-and-swap on state_version;
    # ordinary callers re-read and recompute. Explicit settings edits translate a revision mismatch
    # at the service boundary into a public conflict (issue #45).
    "STATE_VERSION_MISMATCH": ErrorCategory.CONFLICT,
    # Internal signal, never returned to API callers: finish_run(completed) after a confirmed cancel request.
    # Contract 8.6 says completion must not overwrite the cancel but names no code; the runtime then finishes
    # the run through the cancel rule (8.5).
    "RUN_CANCEL_REQUESTED": ErrorCategory.CONFLICT,
    # Internal signals of the model store, never returned to API callers. Contract 4.5 states the rules (no
    # writes to a finished generation or a ready dataset, a batch key reused with other rows is a load
    # conflict) without naming codes; the publication step maps them when it reports a failed preparation.
    "GENERATION_NOT_PREPARING": ErrorCategory.CONFLICT,
    "DATASET_NOT_PREPARING": ErrorCategory.CONFLICT,
    "DATASET_BATCH_CONFLICT": ErrorCategory.CONFLICT,
    "DATASET_INCOMPLETE": ErrorCategory.CONFLICT,
    "DATASET_CONFLICT": ErrorCategory.CONFLICT,  # table datasets: other content under the same dataset id
    # Contract codes the ingestion and publication stores enforce (3.15, 4.8).
    "SECURITY_APPROVAL_REQUIRED": ErrorCategory.CONFLICT,
    "PUBLICATION_NOT_READY": ErrorCategory.CONFLICT,
    # Internal signals of the document and publication stores, never returned to API callers: the processing
    # phase is not one the caller expected (the caller re-reads the state), and a publication is committed
    # while the document is paused (the worker parks the job at that checkpoint, contract 3.12).
    "PHASE_MISMATCH": ErrorCategory.CONFLICT,
    "DOCUMENT_PAUSED": ErrorCategory.CONFLICT,
    # Internal signal of the publication store, never returned to API callers: representations, memberships,
    # embedding spaces and channels are recorded only while the publication is `preparing` (4.2).
    "PUBLICATION_NOT_PREPARING": ErrorCategory.CONFLICT,
    # Contract 6.9 codes `DatasetStore.execute` raises for a plan it cannot run as given.
    "QUERY_AMBIGUOUS": ErrorCategory.INVALID_REQUEST,
    "UNIT_MISMATCH": ErrorCategory.INVALID_REQUEST,
}


class StoreError(Exception):
    """A store rejected an operation. `error` is the contract `Error` (1.8)."""

    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code


def store_error(code: str, message: str) -> StoreError:
    category = STORE_CODES.get(code) or COMMON_CODES[code]
    return StoreError(make_error(code, message, category=category))
