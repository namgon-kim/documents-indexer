"""`security` service (plan F-10 호출 경계, group 1 I-01·I-02; contract 3.13, 4.9 공통 제공 전 판별, 11.2).

Other modules call only this service to check, run and record security assessments, to decide approvals and
to save assessment settings (the dependency test forbids calling the store's record methods elsewhere).

Assessment modes (contract 3.13 #51, `SecurityAssessmentSettings.mode`): `document` (the default) judges a document
version once, after its extraction and before its publication (`assess_document`), and provision checks consult
the approval only; `disabled` records a skipped assessment; `content` is the element-level assessment below
(#61: `assess`, `assessing`, the item checks of `ensure_assessed`), reserved: the settings refuse it.

- `assess`: ingestion assessment (upload, reprocess) and the shared runner. An item is one target (range, part
  and evidence kind, `identity_key`) with its content hash (`item_key`); the same item given twice is one item.
  Items with a recorded result (one read of the store: `item_states`) are not sent again. The rest is grouped by
  processing unit and cut into batches of `ASSESS_BATCH_CHARS` — batches only carry model calls: completion,
  failure and retry are decided per item (#61 review R01, N10). Each item runs under its own assessment lease
  (plan F-04, `item_lease_key`), renewed for as long as its work runs (#61 review N11), so a concurrent caller
  waits for and reuses the running result instead of calling the model again (inside a tool call or a run only
  for the time left, `deadline.model_remaining`; past it no query-time assessment starts, #61 review R05).
  Results are recorded with the state
  derived by `rules.derive_next_state` (compare-and-swap on `state_version`, re-derived on conflict) and the
  lease token checked at the store's write boundary (`STALE_WORKER` for a late writer). A reprocess with
  `from_step = assess_security` passes `reassessment_id` to assess stored content again with the current
  instructions (3.12); its records get ids derived from that id, so a resumed call does not call again.
- `ensure_assessed`: the pre-provision check of contract 4.9 for query and direct-read paths. Callers pass
  content that already passed `access` and get, per item, `provisionable`, `withheld` or `incomplete` — never
  the reason (4.9 비노출). Published content is assessed during ingestion (#61), so this is one read of the
  records (`item_states`) and the runner is not entered for content already assessed (#61 review R07); content
  still unassessed is assessed here as an exception, and such a result never decides the document's approval
  (#61 review R04): only a `general` result is recorded, with the approval state kept as it is
  (`rules.derive_next_state(keep_approval=True)`); any other result is not recorded and its content is
  `withheld` — a policy refusal, which the run reuses instead of assessing the same item again (`withheld`
  items of a run are remembered by run id, #61 review R06). What did not complete is told apart from that
  refusal: `incomplete` (a request-only restriction, another caller's assessment still running in the time
  left), `timeout` (the deadline passed before or during the call) and `failed` (the call gave no result: a
  provider error, an output outside the format, no model). `unavailable`: the document itself is not provided now
  (deleted, not searchable, the write found it gone).
- `set_coverage`: the `assessment_coverage` of the generation a publication makes.
- `decide`, `save_settings`, `settings`, `state`, `review_history`: approval and settings (I-02).

The model call goes through an injected `Assessor` (the F-06 gateway wraps `TaskType.security_assessment`;
it combines the data policies, picks the model and retries transient failures, so a `failed` reply is final).
"""
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from indexer.access import (
    DocumentFacts,
    can_review_approval,
    has_permission,
    not_found_error,
    permission_denied_error,
)
from indexer.contract.common import (
    Actor,
    DataPolicy,
    DocumentId,
    Generation,
    Permission,
    RequestContext,
    RunId,
    SecurityAssessmentId,
    SecurityDecisionId,
)
from indexer.contract.documents import Document
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.ingestion import (
    ApprovalState,
    DocumentSecurityState,
    SecurityAssessment,
    SecurityAssessmentCriteria,
    SecurityAssessmentMode,
    SecurityAssessmentSettings,
    SecurityAssessmentTarget,
    SecurityAssessmentTargetItem,
    SecurityClassification,
    SecurityDecision,
    SecurityFinding,
)
from indexer.contract.model_refs import ModelUsage
from indexer.contract.values import Completeness, Origin, Provenance
from indexer.deadline import DeadlineExceeded, model_expired, model_remaining
from indexer.security.items import AssessmentItem, content_size
from indexer.security.rules import derive_next_state, effective_classification, is_searchable, item_keys
from indexer.store.base import Clock, new_uuid7, utc_now
from indexer.store.documents.interface import DocumentRecord, DocumentStore
from indexer.store.errors import StoreError, store_error
from indexer.store.security.interface import (
    WORKER_TRIGGERS,
    ItemKey,
    JobFence,
    SecurityStore,
    document_lease_key,
    identity_key,
    item_key,
    item_lease_key,
)

Trigger = Literal["upload", "reprocess", "query", "direct_read"]
# A pre-provision check's result per item (module doc): provided; refused by policy (not retried); the document is
# not provided now; and three ways of not completing.
ItemStatus = Literal["provisionable", "withheld", "unavailable", "incomplete", "timeout", "failed"]
NOT_COMPLETED = frozenset({"incomplete", "timeout", "failed"})
# Runs whose policy refusals are remembered (`_Denials`), the most recent ones.
DENIAL_RUNS = 256
PROVISION_TRIGGERS = frozenset({"query", "direct_read"})

# Implementation error registry (contract 3.15: codes outside the contract tables get one category each).
OUTPUT_INVALID = "SECURITY_OUTPUT_INVALID"
# A result is partial because a pre-provision check of some of its content did not complete (category unavailable;
# `retryable` is the checks' own: `ProvisionCheck.retryable`).
SECURITY_CHECK_INCOMPLETE = "SECURITY_CHECK_INCOMPLETE"


def check_incomplete_error(retryable: bool) -> Error:
    return make_error(SECURITY_CHECK_INCOMPLETE, "the pre-provision check of some content did not complete",
                      category=ErrorCategory.UNAVAILABLE).model_copy(update={"retryable": retryable})
# Content one assessment call carries at most: the items of a processing unit (page, sheet, slide, section) are
# assessed in consecutive batches of this size (3.13 처리 단위: 쪽·영역·행 묶음), so a large sheet or a long page
# is never one oversized call. A single larger item is a batch of its own.
ASSESS_BATCH_CHARS = 12_000


def assessment_batches(items: Sequence[AssessmentItem]) -> list[list[tuple[int, AssessmentItem]]]:
    """(index, item) batches: by processing unit in first-seen order, each unit's items in their order cut at
    `ASSESS_BATCH_CHARS`. The same items in the same order always give the same batches (the first assessment's
    target keys and a resumed call depend on it)."""
    units: dict[tuple[str, ...], list[tuple[int, AssessmentItem]]] = {}
    for index, item in enumerate(items):
        units.setdefault(item.bundle, []).append((index, item))
    batches: list[list[tuple[int, AssessmentItem]]] = []
    for unit in units.values():
        current: list[tuple[int, AssessmentItem]] = []
        size = 0
        for index, item in unit:
            length = content_size(item)
            if current and size + length > ASSESS_BATCH_CHARS:
                batches.append(current)
                current, size = [], 0
            current.append((index, item))
            size += length
        if current:
            batches.append(current)
    return batches


def _with_previous(assessment: SecurityAssessment, history: Sequence[SecurityAssessment]) -> SecurityAssessment:
    """`assessment` with its 3.13 `previous_assessment_id` (the latest recorded assessment of one of its targets),
    found in the history `record` reads anyway, newest first."""
    if assessment.previous_assessment_id is not None:
        return assessment
    keys = {identity_key(item) for item in assessment.target.items}
    previous = next((earlier.assessment_id for earlier in reversed(history) if item_keys(earlier) & keys), None)
    return assessment if previous is None else assessment.model_copy(update={"previous_assessment_id": previous})


class SecurityServiceError(Exception):
    """A request rejected by the service (`error` is the contract `Error`). Store rejections stay `StoreError`."""

    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error

    @property
    def code(self) -> str:
        return self.error.code


@dataclass(frozen=True)
class BaseInstructions:
    """System base instructions (contract 3.13: product-defined, not a setting).

    Group 1 I-02 keeps them in a versioned file of the code repository; their content and the finding
    categories are still to be confirmed (group 1 3장 확인 필요), so the caller supplies them."""
    version: str
    text: str


@dataclass(frozen=True)
class AssessmentRequest:
    """What the assessor receives. `request_policy` is set only for query and direct-read assessments; the
    gateway combines it with `document_policy` (contract 1.7). Items carry stored content only."""
    document_id: DocumentId
    trigger: Trigger
    items: tuple[AssessmentItem, ...]
    document_policy: DataPolicy
    request_policy: DataPolicy | None
    base_instructions: BaseInstructions
    additional_instructions: str | None
    criteria: SecurityAssessmentCriteria
    run_id: RunId | None = None
    # Upload/reprocess attempt that the job queue can still retry (3.13: transient errors use the job retry,
    # 3.12): a retryable failure of an item is not recorded but raised to the job (`AssessmentDeferred`) once the
    # other items are recorded, so the retry assesses only the items without a result (#61 review N10).
    defer_transient: bool = False
    # The caller's right to assess the items (#61 review N11): renews the lease of every item the caller still holds
    # and gives their indexes. The assessor asks before each model call and stops calling for an item whose right
    # is lost, since its result could no longer be recorded. None: no right to check.
    holds: Callable[[], Collection[int]] | None = None


@dataclass(frozen=True)
class AssessorReply:
    """`output`: raw model output (checked here against `AssessmentOutput`); `failed`: final failure of the whole
    request after the gateway's retries; `no_model`: no model may be selected under the combined policy and
    settings.

    With `output`, `failures` are the request items without a result, each with its own failure (a call refused or
    failed, an output outside the format, an item whose right was lost): completion and failure are per item, and
    `output` covers the other items only (#61 review N10).

    With `no_model`, `error` is the gateway's selection error (its `details.causes` name what failed) and
    `request_only` is the gateway's `request_only_restriction`: no candidate passed only because of the
    request policy, while the document's own policy and settings would have a model."""
    status: Literal["output", "failed", "no_model"]
    output: Any = None
    model: ModelUsage | None = None
    error: Error | None = None
    request_only: bool = False
    failures: Mapping[int, Error] = field(default_factory=dict)


class AssessmentDeferred(Exception):
    """Retryable failures of an ingestion attempt the job queue retries (`defer_transient`): raised once the
    attempt's other items are recorded, so the retry assesses only the items still without a result (3.13, 3.12;
    #61 review N10). `error` is the contract error the job runner reads."""

    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error


def output_invalid_error() -> Error:
    return make_error(OUTPUT_INVALID, "보안 판별 결과가 정해진 형식을 벗어났습니다.", category=ErrorCategory.INTERNAL)


def right_lost_error() -> Error:
    """The failure of an item whose right to assess (its lease) the caller lost while the calls ran (#61 review
    N11): the store's code for a write without its lease, since the item's result could not be recorded."""
    return store_error("STALE_WORKER", "판별 권한을 잃어 이 내용의 판별을 멈췄습니다.").error


Assessor = Callable[[AssessmentRequest], AssessorReply]

Confidence = Annotated[float, Field(ge=0, le=1)]


class OutputFinding(BaseModel):
    """A ground the model gives for one item (`item_indexes` names exactly one). An item is one assessment target,
    judged whole — what its parts reveal together is judged within it — and apart from the other items: a
    combination across targets is outside the assessment's scope (#61 review N05-1, the user's decision of
    2026-12-10). `classification`: what the ground makes the item; the item's classification is never less
    restrictive (`parse_output`, #61 review N08)."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    category: Annotated[str, Field(min_length=1)]
    reason: str
    item_indexes: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=1)]
    confidence: Confidence | None = None
    classification: SecurityClassification | None = None


class OutputItem(BaseModel):
    """The model's result for one request item: each item is judged on its own (#61 review N02)."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    index: Annotated[int, Field(ge=0)]
    classification: SecurityClassification
    confidence: Confidence | None = None


class AssessmentOutput(BaseModel):
    """The fixed result format (contract 3.13: output outside it is a failed assessment). `items` gives each
    request item its own classification — required when a request holds more than one item, so a batch's result
    is never taken for each item's (#61 review N02); `classification` is the whole request's. Each finding points at
    the one request item it is about (`OutputFinding`); excerpts are not part of the format."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    classification: SecurityClassification
    confidence: Confidence | None = None
    findings: list[OutputFinding]
    items: list[OutputItem] | None = None


class OutputInvalid(ValueError):
    """A model output outside the fixed format (`parse_output`)."""


def parse_output(raw: Any, item_count: int, absent: Collection[int] = ()) -> AssessmentOutput:
    """The one check of a model output (contract 3.13: output outside the fixed format is a failed assessment), for
    a reply and for each call of a request the assessor packed (#61 review N01). Its rules tie the result, its
    grounds and the items together (#61 review N05, N08): every item of a request of several has its own result;
    a finding names one item, and that item is at least as restrictive as the finding; the whole classification
    is the most restrictive of the items' results. `absent`: the request items without a result (the reply's
    `failures`, #61 review N10) — the output is about the other items only, each named in `items`."""
    present = _present(item_count, absent)
    if not present:
        raise OutputInvalid("an output is about at least one item")
    try:
        output = AssessmentOutput.model_validate(raw)
    except (ValidationError, ValueError, TypeError) as error:
        raise OutputInvalid("the output is outside the fixed format") from error
    if output.items is None and len(present) < item_count:
        raise OutputInvalid("an output about some items of a request names them")
    if output.items is None and item_count > 1:
        raise OutputInvalid("a request of several items needs each item's result")
    if output.items is not None and sorted(item.index for item in output.items) != present:
        raise OutputInvalid("the item results must name every request item with a result once")
    results = item_results(output, item_count, absent)
    for finding in output.findings:
        if len(set(finding.item_indexes)) != 1 or finding.item_indexes[0] not in results:
            raise OutputInvalid("a finding names one item of the request with a result")
        if finding.classification is not None and \
                _RESTRICTIVENESS[finding.classification] > _RESTRICTIVENESS[results[finding.item_indexes[0]][0]]:
            raise OutputInvalid("an item is less restrictive than a finding on it")
    if output.classification != _restrictive(classification for classification, _ in results.values()):
        raise OutputInvalid("the classification is not the most restrictive of the items' results")
    return output


def _present(item_count: int, absent: Collection[int]) -> list[int]:
    return [index for index in range(item_count) if index not in absent]


def item_results(output: AssessmentOutput, item_count: int, absent: Collection[int] = ()
                 ) -> dict[int, tuple[SecurityClassification, float | None]]:
    """Each request item's classification and confidence by index, for the items with a result (all but `absent`);
    a request of one item without `items` is that item's result."""
    present = _present(item_count, absent)
    if output.items is None:
        return {index: (output.classification, output.confidence) for index in present}
    found = {item.index: (item.classification, item.confidence) for item in output.items}
    return {index: found[index] for index in present}


_RESTRICTIVENESS = {SecurityClassification.GENERAL: 0, SecurityClassification.UNDETERMINED: 1,
                    SecurityClassification.SENSITIVE: 2}


def _restrictive(values: Iterable[SecurityClassification]) -> SecurityClassification:
    return max(values, key=_RESTRICTIVENESS.__getitem__)


def result_groups(output: AssessmentOutput, item_count: int, absent: Collection[int] = ()
                  ) -> list[tuple[SecurityClassification, list[int]]]:
    """The items of one request with a result (all but `absent`) by their own result (items are judged apart): one
    group per classification, items in request order. A finding names one item, so it belongs to that item's
    group."""
    groups: dict[SecurityClassification, list[int]] = {}
    for index, (classification, _) in item_results(output, item_count, absent).items():
        groups.setdefault(classification, []).append(index)
    return sorted(groups.items(), key=lambda group: _RESTRICTIVENESS[group[0]])


def _interpret(reply: AssessorReply, count: int, document_policy: DataPolicy, request_policy: DataPolicy | None
               ) -> tuple[AssessmentOutput | None, dict[int, Error]] | None:
    """One assessor reply over `count` items: the checked output of the items with a result and each other item's
    failure. None: a request-only restriction (3.13: not the document's assessment failure)."""
    everything = range(count)
    if reply.status == "no_model":
        if reply.request_only and request_policy is not None and request_policy.external_transfer == "denied":
            return None
        # Unregistered, disabled or unfit models, no default, or the document's own policy: a real failure.
        error = reply.error
        if error is None and document_policy.external_transfer == "denied":
            error = make_error("EXTERNAL_PROCESSING_DISABLED", "문서 정책으로 사용할 수 있는 보안 판별 모델이 없습니다.")
        elif error is None:
            error = make_error("MODEL_UNAVAILABLE", "사용할 수 있는 보안 판별 모델이 없습니다.",
                               category=ErrorCategory.UNSUPPORTED)
        return None, dict.fromkeys(everything, error)
    if reply.status == "failed":
        return None, dict.fromkeys(everything, reply.error or make_error("INTERNAL_ERROR", "보안 판별에 실패했습니다."))
    if not set(reply.failures) <= set(everything):
        return None, dict.fromkeys(everything, output_invalid_error())  # failures of items it was not given
    failures = dict(reply.failures)
    if len(failures) == count:
        return None, failures
    try:
        return parse_output(reply.output, count, failures), failures
    except OutputInvalid:
        return None, failures | {index: output_invalid_error() for index in everything if index not in failures}


def _failure_groups(failures: Mapping[int, Error], held: Collection[int]) -> list[tuple[Error, list[int]]]:
    """The failed items still held, by their failure (the same error: one record), in request order."""
    groups: list[tuple[Error, list[int]]] = []
    for index in sorted(failures):
        if index not in held:
            continue
        error = failures[index]
        found = next((indexes for known, indexes in groups if known == error), None)
        if found is None:
            groups.append((error, [index]))
        else:
            found.append(index)
    return groups


@dataclass(frozen=True)
class AssessmentOutcome:
    """Per-item result of `assess` by item index: `assessed` (recorded or reused), `withheld` (no stored content;
    a query-time result other than `general`, not recorded), `unavailable` (the write was rejected as stale or
    the document is gone), `incomplete` (request-only policy restriction or a shared assessment still running),
    `timeout`, `failed` (a query-time call without a result; ingestion records its failures)."""
    statuses: tuple[Literal["assessed", "withheld", "unavailable", "incomplete", "timeout", "failed"], ...]
    recorded: tuple[SecurityAssessmentId, ...]
    state: DocumentSecurityState | None
    # by item index: whether a check that did not complete may complete when tried again (`retryable_of`)
    retryable: tuple[bool, ...] = ()


@dataclass(frozen=True)
class DocumentAssessment:
    """What `assess_document` did (#51): `assessed` (a record made now: `assessment_id`), `reused` (the record of
    this source file stands), `skipped` (the `disabled` mode recorded the document as not assessed), `kept` (the
    `disabled` mode left an assessed document as it is), `incomplete` (another caller runs the same assessment, or
    the request's own policy allows no model: try again), `unavailable` (the document is gone or the write lost its
    lease)."""
    status: Literal["assessed", "reused", "skipped", "kept", "incomplete", "unavailable"]
    state: DocumentSecurityState | None
    assessment_id: SecurityAssessmentId | None = None
    # the generation's `assessment_coverage` by what was judged (`assess_document`'s `coverage`); None when nothing
    # was assessed now nor reused (incomplete, unavailable)
    coverage: Completeness | None = None


@dataclass(frozen=True)
class ProvisionCheck:
    statuses: tuple[ItemStatus, ...]
    state: DocumentSecurityState | None
    # by item index, for the statuses in `NOT_COMPLETED`: whether trying again may complete the check — the
    # `retryable` of the error the call gave (a provider failure, the deadline), true while another caller's
    # assessment still runs, false for a request-only restriction (#61 review R06-2)
    retryable: tuple[bool, ...] = ()

    def indexes(self, status: ItemStatus) -> list[int]:
        return [index for index, value in enumerate(self.statuses) if value == status]

    def retryable_at(self, index: int) -> bool:
        return index < len(self.retryable) and self.retryable[index]


_REASSESSMENT_NAMESPACE = uuid.UUID("0f4d3a52-6f0e-5c1a-9a59-3d0c8a6b2e71")


def reassessment_record_id(reassessment_id: str, document_id: DocumentId, target_key: str) -> SecurityAssessmentId:
    """Record id of one unit of an explicit re-assessment: stable per (re-assessment, document, target)."""
    return SecurityAssessmentId(str(uuid.uuid5(_REASSESSMENT_NAMESPACE,
                                               f"{reassessment_id}\n{document_id}\n{target_key}")))


@dataclass
class _Run:
    document: DocumentRecord
    trigger: Trigger
    requested_by: Actor
    request_policy: DataPolicy | None
    generation: Generation | None
    run_id: RunId | None
    initial_item_keys: list[ItemKey] | None
    coverage: Completeness | None
    statuses: dict[ItemKey, str] = field(default_factory=dict)  # by item key: the same item given twice is one
    retryable: dict[ItemKey, bool] = field(default_factory=dict)  # of the keys whose check did not complete
    recorded: list[SecurityAssessmentId] = field(default_factory=list)
    reassessment_id: str | None = None
    defer_transient: bool = False
    deferred: Error | None = None  # the first retryable failure left to the job retry (`AssessmentDeferred`)


class _Denials:
    """Policy refusals of query-time results by run (#61 review R06): such a result is not recorded, so without
    this the same item would be assessed again by every call of the run. Kept for the most recent runs only."""

    def __init__(self, runs: int = DENIAL_RUNS):
        self._runs: OrderedDict[str, set[ItemKey]] = OrderedDict()
        self._limit, self._lock = runs, threading.Lock()

    def of(self, run_id: RunId | None) -> frozenset[ItemKey]:
        if run_id is None:
            return frozenset()
        with self._lock:
            return frozenset(self._runs.get(run_id, ()))

    def add(self, run_id: RunId | None, keys: Iterable[ItemKey]) -> None:
        keys = set(keys)
        if run_id is None or not keys:
            return
        with self._lock:
            self._runs.setdefault(run_id, set()).update(keys)
            self._runs.move_to_end(run_id)
            while len(self._runs) > self._limit:
                self._runs.popitem(last=False)


class AssessmentStream:
    """Items assessed as they come (`SecurityService.assessing`; #61 review R09): they are held until about one
    batch of content (`ASSESS_BATCH_CHARS`) is pending, then assessed like `assess` does (one read of their
    states, model calls for the unsettled ones), so a table streamed from its source is never held whole.
    `close` assesses the rest and gives the set of statuses met (`AssessmentOutcome.statuses`)."""

    def __init__(self, service: "SecurityService", document_id: DocumentId, options: dict[str, Any]):
        self._service, self._document_id, self._options = service, document_id, options
        self._pending: list[AssessmentItem] = []
        self._size = 0
        self.statuses: set[str] = set()

    def add(self, item: AssessmentItem) -> None:
        self._pending.append(item)
        self._size += content_size(item)
        if self._size >= ASSESS_BATCH_CHARS:
            self.flush()

    def flush(self) -> None:
        if self._pending:
            outcome = self._service.assess(self._document_id, self._pending, **self._options)
            self.statuses.update(outcome.statuses)
        self._pending, self._size = [], 0

    def close(self) -> frozenset[str]:
        self.flush()
        return frozenset(self.statuses)


class SecurityService:
    def __init__(self, security: SecurityStore, documents: DocumentStore, base_instructions: BaseInstructions,
                 assessor: Assessor | None = None, *, clock: Clock = utc_now,
                 lease_ttl: timedelta = timedelta(minutes=5), wait: Callable[[float], None] = time.sleep,
                 poll_seconds: float = 0.5, max_polls: int = 60, cas_attempts: int = 5,
                 on_approved: Callable[[DocumentId, DocumentSecurityState], None] | None = None,
                 on_rejected: Callable[[DocumentId, DocumentSecurityState], None] | None = None,
                 transaction: Callable[[], AbstractContextManager] = nullcontext):
        """`transaction` is the stores' transaction (`Database.transaction`): an approval and its `on_approved`
        resume signal are written in it together, so a crash between them leaves neither (I-02 재개 신호)."""
        self._security, self._documents, self._base, self._assessor = security, documents, base_instructions, assessor
        self._clock, self._ttl, self._wait, self._poll, self._max_polls = clock, lease_ttl, wait, poll_seconds, max_polls
        self._cas_attempts, self._on_approved, self._transaction = cas_attempts, on_approved, transaction
        self._on_rejected = on_rejected
        self._denials = _Denials()

    # --- state and settings ------------------------------------------------------------------------------

    def state(self, document_id: DocumentId) -> DocumentSecurityState | None:
        """Current document security state (input of access judgment 3)."""
        return self._security.get_state(document_id)

    def settings(self) -> SecurityAssessmentSettings | None:
        return self._security.get_settings()

    def criteria(self) -> tuple[SecurityAssessmentCriteria, str | None]:
        """Criteria of a new assessment: the code's base version and the saved additional instructions."""
        saved = self._security.get_settings()
        additional = saved.additional_instructions if saved else None
        return (SecurityAssessmentCriteria(base_version=self._base.version,
                                           additional_instructions_version=saved.additional_instructions_version
                                           if saved and additional is not None else None), additional)

    def mode(self, *, lock: bool = False) -> SecurityAssessmentMode:
        """The assessment mode in force (contract 3.13 #51): the saved one, `document` when nothing is saved.
        `lock`: read in the caller's transaction so that no settings save crosses it (`SecurityStore.get_settings`)."""
        saved = self._security.get_settings(lock=lock)
        return saved.mode if saved is not None else SecurityAssessmentMode.DOCUMENT

    def skipped_documents(self) -> list[DocumentId]:
        """The documents only the `disabled` mode handled (their latest record is a skipped one, 3.13 #51)."""
        return self._security.skipped_documents()

    def save_settings(self, additional_instructions: str | None, updated_by: Actor, *, check_revision: bool = False,
                      expected_updated_at: datetime | None = None, mode: SecurityAssessmentMode | None = None
                      ) -> SecurityAssessmentSettings:
        """Save a settings revision (I-02). Every save gets a new `additional_instructions_version` (an integer
        string, by the store). Existing documents are not re-assessed (3.13). The caller has passed the
        settings access check of contract 10.1. `mode`: the assessment mode (#51; None keeps the one in force);
        `content` is reserved and refused until it is implemented."""
        if mode is not None and SecurityAssessmentMode(mode) == SecurityAssessmentMode.CONTENT:
            raise SecurityServiceError(make_error(
                "INVALID_REQUEST", "content 판별 방식은 아직 지원하지 않습니다.",
                details={"field": "mode", "reason": "not_implemented"}))
        mode = self.mode() if mode is None else SecurityAssessmentMode(mode)
        try:
            return self._security.put_settings(SecurityAssessmentSettings(
                base_instructions_version=self._base.version, additional_instructions=additional_instructions,
                additional_instructions_version=None, updated_by=updated_by, updated_at=self._clock(), mode=mode),
                check_revision=check_revision, expected_updated_at=expected_updated_at)
        except StoreError as error:
            # A rejected operator revision is an explicit settings conflict, not an unhandled store signal.
            if check_revision and error.code == "STATE_VERSION_MISMATCH":
                raise SecurityServiceError(error.error) from None
            raise

    def assessed(self, document_id: DocumentId, items: Sequence[AssessmentItem]) -> list[bool]:
        """3.13 판별 여부 of each item, in one read of the store."""
        return [state == "assessed" for state in self._security.item_states(document_id,
                                                                            [item_key(item) for item in items])]

    def set_coverage(self, document_id: DocumentId, coverage: Completeness, fence: JobFence,
                     assessment_id: str | None = None) -> DocumentSecurityState:
        """Record the `assessment_coverage` of the generation the job publishes (3.13; computed from that
        generation's content, `ingestion.workers.assess.coverage_of_model`), under the job's fence. With the
        `assessment_id` of the `document` record that judged that generation, its classification becomes the one
        the served generation is under (it was only held back while the generation was not served)."""
        classification = None
        if assessment_id is not None:
            record = self._security.get_assessment(SecurityAssessmentId(assessment_id))
            if record is not None and record.execution_status in ("succeeded", "failed"):
                classification = effective_classification(record)  # a final failure is `undetermined`
        return self._security.set_coverage(document_id, coverage, fence, classification)

    # --- recording ---------------------------------------------------------------------------------------

    def _owner(self, document_id: DocumentId) -> Actor:
        record = self._documents.get_document(document_id)
        if record is None:
            raise store_error("DOCUMENT_NOT_FOUND", "document does not exist")
        return record.document.owner

    def record(self, assessment: SecurityAssessment, *,
               initial_item_keys: Iterable[ItemKey] | None = None, coverage: Completeness | None = None,
               keep_approval: bool = False, fencing_tokens: Sequence[int] | None = None,
               unpublished: bool = False) -> DocumentSecurityState:
        """Record one assessment with the state derived by the 3.13 rules (re-derived on a CAS conflict).

        `keep_approval` (query-time and direct-read results, #61 review R04): a `general` result recorded with the
        document's approval state and basis kept as they are (the approval decision belongs to ingestion)."""
        keys = list(initial_item_keys) if initial_item_keys is not None else None
        owner = self._owner(assessment.document_id)
        for _ in range(self._cas_attempts):
            state = self._security.get_state(assessment.document_id)
            if state is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
            existing = self._security.get_assessment(assessment.assessment_id)
            if existing is not None:
                # Idempotent retry: the store compares the record and leaves the state as it is. Its
                # `previous_assessment_id` was found when it was first recorded (`_with_previous`).
                if assessment.previous_assessment_id is None:
                    assessment = assessment.model_copy(
                        update={"previous_assessment_id": existing.previous_assessment_id})
                return self._security.record_assessment(assessment, state.state_version, state, fencing_tokens)
            history = self._security.list_assessments(assessment.document_id)
            assessment = _with_previous(assessment, history)
            next_state = derive_next_state(state, assessment, history,
                                           self._security.list_decisions(assessment.document_id), owner,
                                           now=self._clock(), initial_item_keys=keys, coverage=coverage,
                                           keep_approval=keep_approval, unpublished=unpublished)
            try:
                return self._security.record_assessment(assessment, state.state_version, next_state,
                                                        fencing_tokens)
            except StoreError as error:
                if error.code != "STATE_VERSION_MISMATCH":
                    raise
        raise store_error("STATE_VERSION_MISMATCH", "security state kept changing; retry the assessment")

    # --- assessment runner -------------------------------------------------------------------------------

    def assess(self, document_id: DocumentId, items: Sequence[AssessmentItem], *, trigger: Trigger,
               requested_by: Actor, request_policy: DataPolicy | None = None, generation: Generation | None = None,
               run_id: RunId | None = None, coverage: Completeness | None = None,
               reassessment_id: str | None = None, defer_transient: bool = False) -> AssessmentOutcome:
        """Assess the items without a recorded result and record their `SecurityAssessment`s (per result and per
        failure, each covering only its own items: `_run_assessor`).

        For a `not_evaluated` document this is the first assessment (only `upload` or `reprocess`): all its items
        must be passed in this call, and approval is settled once every item has a final result (3.13 최초 판별,
        decided per item: `rules.initial_settled`); a crashed call is resumed by calling again with the same
        items, which sends only the items still without a result.

        `reassessment_id` is the explicit re-assessment of a reprocess with `from_step = assess_security`
        (3.12, the exception to 3.13 판별 여부와 재사용): every stored item is assessed again with the current
        instructions even when its content was assessed before. The id names that re-assessment (its job), so
        a resumed call with the same id reuses the batches it already recorded instead of calling the model
        again; a new id assesses again.

        `defer_transient` (an upload/reprocess job attempt that is not the last one): a transient provider error
        of an item is not recorded; once every other item is assessed and recorded it is raised to the job
        (`AssessmentDeferred`), which retries it, and the retry reuses what was recorded. The last attempt records
        the final failure (3.13 "최종 실패" is the failure after the retries)."""
        if any(item.document_id != document_id for item in items):
            raise ValueError("items must belong to the assessed document")
        if defer_transient and trigger not in WORKER_TRIGGERS:
            raise ValueError("only upload and reprocess assessments are retried by the job queue")
        if trigger == "query" and run_id is None:
            raise ValueError("query-time assessments carry the run id (3.13)")
        if reassessment_id is not None and trigger != "reprocess":
            raise ValueError("an explicit re-assessment is a reprocess (from_step = assess_security)")
        record = self._documents.get_document(document_id)
        state = self._security.get_state(document_id)
        if record is None or record.deleted_at is not None or state is None:
            return AssessmentOutcome(tuple("unavailable" for _ in items), (), state, tuple(False for _ in items))
        keys = [item_key(item) for item in items]
        distinct: dict[ItemKey, AssessmentItem] = {}
        for key, item in zip(keys, items, strict=True):
            distinct.setdefault(key, item)
        initial = None
        if state.approval_state == ApprovalState.NOT_EVALUATED:
            if trigger not in WORKER_TRIGGERS:
                raise ValueError("the first assessment of a document runs in ingestion (upload or reprocess)")
            initial = list(distinct)
        run = _Run(record, trigger, requested_by, request_policy, generation, run_id, initial, coverage,
                   reassessment_id=reassessment_id, defer_transient=defer_transient)
        pending = list(distinct.items())
        if reassessment_id is None:
            pending = self._unsettled(run, pending)
        for key, item in pending:
            if item.content is None:
                run.statuses[key] = "withheld"  # nothing stored to assess: provide nothing
        pending = [(key, item) for key, item in pending if item.content is not None]
        for batch in assessment_batches([item for _, item in pending]):
            self._assess_batch(run, [pending[index] for index, _ in batch])
        if run.deferred is not None:  # every other item is recorded: the job retries the rest (#61 review N10)
            raise AssessmentDeferred(run.deferred)
        return AssessmentOutcome(tuple(run.statuses.get(key, "assessed") for key in keys),
                                 tuple(run.recorded), self._security.get_state(document_id),
                                 tuple(run.retryable.get(key, False) for key in keys))

    def assess_document(self, document_id: DocumentId, units: Sequence[AssessmentItem], *, trigger: Trigger,
                        requested_by: Actor, generation: Generation,
                        coverage: Callable[[Collection[int] | None], Completeness],
                        request_policy: DataPolicy | None = None, reassessment_id: str | None = None,
                        defer_transient: bool = False, reading_key: str | None = None) -> DocumentAssessment:
        """The `document`- or `disabled`-mode assessment of one document version (contract 3.13 #51), by the mode in
        force when it starts. `reading_key`: what the uploader's declared reading of a text source adds to the
        identity of its content (`ingestion.source_reading.fingerprint`): the same file read another way (another
        encoding, delimiter or header) is other content, and its judgment is never taken from the record of the
        other reading. `units`: the content units of the generation, each judged whole in one item.
        `coverage(judged)`: the generation's `assessment_coverage` when the units at the indexes `judged` are the
        ones judged successfully (None: nothing of the document was ever judged) — computed from what was judged,
        never from what was extracted (3.13 판별 범위).

        - `document`: the source file's final assessment (succeeded or finally failed) is reused unless
          `reassessment_id` names an explicit re-assessment (3.12 `from_step = assess_security`, whose record id it
          fixes so a resumed job finds it); it is looked for again once the document version's lease is held. A
          reused record covers the units it judged with the same content (a re-read of the same source may read
          more, which stays unassessed). Otherwise every unit goes to the assessor; the document's result is the
          units' combined by rule: the most restrictive, `sensitive` when any unit is; a unit without a result
          (and no sensitive unit) fails the assessment, and no content at all is a failure too. One record, written
          under the document version's lease, naming the units judged.
        - `disabled`: a document without any record gets a skipped one (`not_required`, not assessed); a document
          already assessed is kept as it is: a `document` judgment of this source covers the units it judged with
          the same content (as when reused); without one — element-level `content` records (#61), a skipped
          record — the document's state stands, its coverage included.
        `defer_transient` (a job attempt that is not the last): a retryable failure is raised to the job
        (`AssessmentDeferred`) instead of being recorded."""
        if trigger not in WORKER_TRIGGERS:
            raise ValueError("a document assessment belongs to ingestion (upload or reprocess)")
        record = self._documents.get_document(document_id)
        state = self._security.get_state(document_id)
        if record is None or record.deleted_at is not None or state is None:
            return DocumentAssessment("unavailable", state)
        mode = self.mode()
        if mode == SecurityAssessmentMode.CONTENT:
            raise ValueError("the content mode is not implemented")
        source = record.document.file.sha256 + (f"+{reading_key}" if reading_key else "")

        def matching(found: SecurityAssessment | None) -> Collection[int] | None:
            if found is None:
                return None
            hashes = {item.content_hash for item in found.target.items}
            return [index for index, unit in enumerate(units) if unit.content_hash in hashes]

        if mode == SecurityAssessmentMode.DISABLED and self._security.list_assessments(document_id):
            kept = self._reusable(document_id, source, None)
            if kept is None:  # 3.13: a mode change never rewrites what the earlier judgment recorded
                return DocumentAssessment("kept", state, state.latest_assessment_id, state.assessment_coverage)
            return DocumentAssessment("kept", state, kept.assessment_id, coverage(matching(kept)))
        found = self._reusable(document_id, source, reassessment_id) \
            if mode == SecurityAssessmentMode.DOCUMENT else None
        if found is not None:
            return DocumentAssessment("reused", state, found.assessment_id, coverage(matching(found)))
        key = (document_id, document_lease_key(source))
        lease = self._security.assessment_leases.acquire(key, f"security:{new_uuid7()}", self._ttl)
        if lease is None:
            return DocumentAssessment("incomplete", state)  # another caller assesses this document version
        try:
            if mode == SecurityAssessmentMode.DOCUMENT:
                # 3.13: another caller may have finished the same judgment before this one held the lease
                found = self._reusable(document_id, source, reassessment_id)
                if found is not None:
                    return DocumentAssessment("reused", self._security.get_state(document_id), found.assessment_id,
                                              coverage(matching(found)))
            try:
                if mode == SecurityAssessmentMode.DISABLED:
                    assessment, judged = self._skipped(record.document, trigger, requested_by, generation, source), None
                else:
                    made = self._judged(record.document, list(units), trigger=trigger,
                                        requested_by=requested_by, generation=generation,
                                        request_policy=request_policy, reassessment_id=reassessment_id,
                                        defer_transient=defer_transient, source=source,
                                        renew=lambda: self._security.assessment_leases.renew(
                                            key, lease.fencing_token, self._ttl))
                    if made is None:
                        return DocumentAssessment("incomplete", state)  # a request-only restriction (3.13)
                    assessment, judged = made
                covered = coverage(judged)
                self._security.assessment_leases.renew(key, lease.fencing_token, self._ttl)  # for the recording
                # What belongs to a generation is applied when that generation is published: a reprocess's coverage
                # and classification become the state's at its publication (`publish` → `set_coverage`), so one
                # that is held, fails or is cancelled leaves what the served generation is under; the approval
                # a restriction needs is decided now. The first pass has no served generation.
                unpublished = trigger == "reprocess"
                state = self.record(assessment, coverage=None if unpublished else covered, unpublished=unpublished,
                                    fencing_tokens=[lease.fencing_token])
            except StoreError as error:
                # the lease was lost while the units were judged or before the record, or the document is gone
                if error.code not in {"STALE_WORKER", "DOCUMENT_NOT_FOUND"}:
                    raise
                return DocumentAssessment("unavailable", self._security.get_state(document_id))
            return DocumentAssessment("skipped" if mode == SecurityAssessmentMode.DISABLED else "assessed", state,
                                      assessment.assessment_id, covered)
        finally:
            self._release(key, lease.fencing_token)

    def _reusable(self, document_id: DocumentId, source: str, reassessment_id: str | None
                  ) -> SecurityAssessment | None:
        """The document record a judgment of this source reuses: the explicit re-assessment's own record, else the
        latest final `document` record when it is of the same source. Only the latest: the document's state is
        derived from the records up to it, so an earlier record of the same source (the source read one way, then
        another, then the first way again) is not the state's basis, and reusing it would answer with the state of
        the other reading; the source is judged again and that record becomes the latest."""
        if reassessment_id is not None:
            return self._security.get_assessment(reassessment_record_id(reassessment_id, document_id, "document"))
        latest = next((item for item in reversed(self._security.list_assessments(document_id))
                       if item.mode == SecurityAssessmentMode.DOCUMENT
                       and item.execution_status in ("succeeded", "failed")), None)
        return latest if latest is not None and latest.target.source_sha256 == source else None

    def _skipped(self, document: Document, trigger: Trigger, requested_by: Actor, generation: Generation,
                 source: str) -> SecurityAssessment:
        criteria, _ = self.criteria()
        return SecurityAssessment(
            assessment_id=SecurityAssessmentId(new_uuid7()), document_id=document.document_id, trigger=trigger,
            target=SecurityAssessmentTarget(generation=generation, items=[], source_sha256=source),
            execution_status="skipped", classification=None,
            provenance=Provenance(origin=Origin.MODEL_GENERATED, confidence=None),
            findings=[], criteria=criteria, model=None, requested_by=requested_by, assessed_at=self._clock(),
            mode=SecurityAssessmentMode.DISABLED)

    def _judged(self, document: Document, units: list[AssessmentItem], *, trigger: Trigger, requested_by: Actor,
                generation: Generation, request_policy: DataPolicy | None, reassessment_id: str | None,
                defer_transient: bool, source: str, renew: Callable[[], Any]
                ) -> tuple[SecurityAssessment, list[int]] | None:
        """The document's record from one assessor request over its units (`assess_document`) and the indexes of the
        units judged successfully — the record's target names those only (3.13 판별 범위); None: a request-only
        restriction."""
        if self._assessor is None:
            raise ValueError("no assessor configured (F-06 gateway)")
        criteria, additional = self.criteria()
        count = len(units)
        lost: list[bool] = []

        def holds() -> list[int]:  # the document version's one lease covers every unit
            try:
                renew()
            except StoreError as error:
                if error.code != "STALE_WORKER":
                    raise
                lost.append(True)
            return [] if lost else list(range(count))

        model: ModelUsage | None = None
        if count:
            reply = self._assessor(AssessmentRequest(
                document_id=document.document_id, trigger=trigger, items=tuple(units),
                document_policy=document.data_policy, request_policy=request_policy, base_instructions=self._base,
                additional_instructions=additional, criteria=criteria, defer_transient=defer_transient,
                holds=holds))
            interpreted = _interpret(reply, count, document.data_policy, request_policy)
            if interpreted is None:
                return None
            output, failures = interpreted
            model = None if reply.status == "no_model" else reply.model
        else:
            output, failures = None, {}
        if lost:
            raise store_error("STALE_WORKER", "the document assessment's lease was lost")
        results = item_results(output, count, failures) if output is not None else {}
        judged = sorted(results)
        sensitive = any(value == SecurityClassification.SENSITIVE for value, _ in results.values())
        error = None
        if not count:
            error = make_error("SECURITY_CONTENT_UNAVAILABLE", "판별할 수 있는 내용을 읽지 못했습니다.",
                               category=ErrorCategory.UNSUPPORTED)
        elif failures and not sensitive:
            error = failures[min(failures)]
        if error is not None and defer_transient and error.retryable:
            raise AssessmentDeferred(error)  # the job retries the whole document version (3.12)
        confidences = [confidence for _, confidence in results.values()]
        findings = [SecurityFinding(
            category=finding.category, reason=finding.reason,
            source_locations=list(units[finding.item_indexes[0]].source_range.source_locations or ()),
            confidence=finding.confidence, provenance=Provenance(origin=Origin.MODEL_GENERATED,
                                                                 confidence=finding.confidence))
            for finding in (output.findings if output is not None and error is None else ())]
        values: dict[str, Any] = {
            "assessment_id": (reassessment_record_id(reassessment_id, document.document_id, "document")
                              if reassessment_id is not None else SecurityAssessmentId(new_uuid7())),
            "document_id": document.document_id, "trigger": trigger,
            "target": SecurityAssessmentTarget(
                generation=generation, source_sha256=source,
                items=[SecurityAssessmentTargetItem(source_range=units[index].source_range,
                                                    evidence_kind=units[index].evidence_kind,
                                                    content_hash=units[index].content_hash,
                                                    subject=units[index].subject)
                       for index in judged]),
            "execution_status": "failed" if error else "succeeded",
            "classification": None if error else _restrictive(value for value, _ in results.values()),
            "provenance": Provenance(origin=Origin.MODEL_GENERATED,
                                     confidence=None if error or None in confidences else min(confidences)),
            "findings": findings, "criteria": criteria, "model": model, "requested_by": requested_by,
            "assessed_at": self._clock(), "mode": SecurityAssessmentMode.DOCUMENT}
        if error:
            values["error"] = error
        return SecurityAssessment(**values), judged

    def assessing(self, document_id: DocumentId, *, trigger: Trigger, requested_by: Actor,
                  request_policy: DataPolicy | None = None, generation: Generation | None = None,
                  defer_transient: bool = False) -> AssessmentStream:
        """An ingestion assessment of items that come one at a time (`AssessmentStream`): the content of a
        generation read from the source as a stream. Not for a document's first assessment, which settles only
        with all its items given at once."""
        if trigger not in WORKER_TRIGGERS:
            raise ValueError("a streamed assessment belongs to ingestion (upload or reprocess)")
        state = self._security.get_state(document_id)
        if state is not None and state.approval_state == ApprovalState.NOT_EVALUATED:
            raise ValueError("the first assessment of a document takes all its items at once")
        return AssessmentStream(self, document_id, {"trigger": trigger, "requested_by": requested_by,
                                                    "request_policy": request_policy, "generation": generation,
                                                    "defer_transient": defer_transient})

    @staticmethod
    def _target(generation: Generation | None, items: Iterable[AssessmentItem]) -> SecurityAssessmentTarget:
        return SecurityAssessmentTarget(generation=generation, items=[
            SecurityAssessmentTargetItem(source_range=item.source_range, evidence_kind=item.evidence_kind,
                                         content_hash=item.content_hash, subject=item.subject)
            for item in items])

    def _unsettled(self, run: _Run, pairs: Sequence[tuple[ItemKey, AssessmentItem]]
                   ) -> list[tuple[ItemKey, AssessmentItem]]:
        """The items without any recorded result (one read). An item with a result that does not make it
        assessed (a final failure, an undetermined result not approved) is settled for the ingestion assessment
        and not provided by a provision check (`withheld`): ingestion, not a question, assesses it again."""
        states = self._security.item_states(run.document.document.document_id, [key for key, _ in pairs])
        for (key, _), found in zip(pairs, states, strict=True):
            if found == "recorded" and run.trigger in PROVISION_TRIGGERS:
                run.statuses[key] = "withheld"
        return [pair for pair, found in zip(pairs, states, strict=True) if found == "none"]

    def _assess_batch(self, run: _Run, batch: list[tuple[ItemKey, AssessmentItem]]) -> None:
        """Assess `batch` item by item's right (#61 review N06): each item has its own lease (`item_lease_key`).
        This caller takes the leases it can, without waiting while it holds any, assesses the items it holds in one
        model call and records them under their own tokens; the items another caller holds are waited for (that
        caller settles them, or leaves them to be taken here). The batch only carries a model call."""
        document_id = run.document.document.document_id
        owner = f"security:{new_uuid7()}"
        pending, fresh = batch, run.reassessment_id is None  # `assess` has just read these items as unsettled
        for poll in range(self._max_polls + 1):
            if not fresh:
                pending = self._open(run, pending)
            fresh = False
            if not pending:
                return
            held: dict[ItemKey, int] = {}
            try:
                for key, item in pending:
                    lease = self._security.assessment_leases.acquire((document_id, item_lease_key(item)), owner,
                                                                      self._ttl)
                    if lease is not None:
                        held[key] = lease.fencing_token
                mine = self._open(run, [pair for pair in pending if pair[0] in held]) if held else []
                if mine:  # the held items still unsettled (another caller may have just recorded some)
                    self._run_batch(run, mine, held)
            finally:  # released before any wait, also when taking a lease or the call fails
                for key, item in pending:
                    if key in held:
                        self._release((document_id, item_lease_key(item)), held[key])
            if held:
                pending = [pair for pair in pending if pair[0] not in held]
                continue
            left = model_remaining()
            if poll == self._max_polls or (left is not None and left <= self._poll):
                break  # inside a tool call or a run: no wait beyond the time left (#61 review R05)
            self._wait(self._poll)  # another caller assesses these items: share its results
        for key, _ in self._open(run, pending) if pending else ():
            run.statuses[key], run.retryable[key] = "incomplete", True  # another caller's assessment still runs

    def _open(self, run: _Run, pairs: Sequence[tuple[ItemKey, AssessmentItem]]
              ) -> list[tuple[ItemKey, AssessmentItem]]:
        """The items still to assess: without a recorded result, or — an explicit re-assessment — without a record
        of this re-assessment (whose record ids derive from it and each record's first item, `_record_id`)."""
        if run.reassessment_id is None:
            return self._unsettled(run, pairs)
        document_id = run.document.document.document_id
        covered: set[ItemKey] = set()
        for key, _ in pairs:
            if key in covered:
                continue
            found = self._security.get_assessment(reassessment_record_id(run.reassessment_id, document_id,
                                                                         "\n".join(key)))
            if found is not None:
                covered |= {item_key(item) for item in found.target.items}
        return [pair for pair in pairs if pair[0] not in covered]

    def _release(self, key: tuple[DocumentId, str], token: int) -> None:
        try:
            self._security.assessment_leases.release(key, token)
        except StoreError:
            pass  # the lease was already reclaimed; the late write was rejected

    @staticmethod
    def _mark(run: _Run, keys: Iterable[ItemKey], status: str, error: Error | None = None) -> None:
        for key in keys:
            run.statuses[key] = status
            if status in NOT_COMPLETED:  # kept from the error itself (#61 review R06-2)
                run.retryable[key] = bool(error is not None and error.retryable)

    def _run_batch(self, run: _Run, batch: list[tuple[ItemKey, AssessmentItem]], tokens: dict[ItemKey, int]) -> None:
        """One assessor request over `batch` (items whose leases this caller holds: `tokens`), its results recorded
        per item (#61 review N02, N10): each item has its own result or its own failure, recorded in one record per
        classification (`result_groups`) and one per failure, each under its items' own tokens. The leases live as
        long as the work (#61 review N11): `holds` renews them before every model call and once more before the
        recording, and an item whose lease is lost is neither called for again nor recorded (`unavailable`)."""
        keys = [key for key, _ in batch]
        provision = run.trigger in PROVISION_TRIGGERS
        if provision and model_expired():
            # past the deadline no further assessment starts (#61 review R05)
            return self._mark(run, keys, "timeout", DeadlineExceeded("the deadline passed before the assessment").error)
        document_id = run.document.document.document_id
        lost: set[ItemKey] = set()

        def holds() -> list[int]:
            for key, item in batch:
                if key in lost:
                    continue
                try:
                    self._security.assessment_leases.renew((document_id, item_lease_key(item)), tokens[key],
                                                           self._ttl)
                except StoreError as error:
                    if error.code != "STALE_WORKER":
                        raise
                    lost.add(key)  # expired and maybe taken by another caller: this caller's work on it ends
            return [index for index, key in enumerate(keys) if key not in lost]

        target = self._target(run.generation, [item for _, item in batch])
        records = self._run_assessor(run, target, [item for _, item in batch], holds)
        if records is None:  # a request-only restriction: no record, the check stays incomplete (3.13)
            return self._mark(run, keys, "incomplete")
        for assessment in records:
            covered = list(dict.fromkeys(item_key(item) for item in assessment.target.items))
            if provision and assessment.execution_status == "failed":
                # a query-time call that did not give a result: nothing is recorded (#61)
                timeout = assessment.error is not None and assessment.error.code == "DEADLINE_EXCEEDED"
                self._mark(run, covered, "timeout" if timeout else "failed", assessment.error)
                continue
            if provision and assessment.classification != SecurityClassification.GENERAL:
                # Only general data is recorded and provided at query time (#61 review R04): a policy refusal of
                # these items' content, judged item by item, not recorded and remembered for the run (R06, N02).
                self._mark(run, covered, "withheld")
                continue
            try:
                self.record(assessment, initial_item_keys=run.initial_item_keys, coverage=run.coverage,
                            keep_approval=provision,
                            fencing_tokens=[tokens[item_key(item)] for item in assessment.target.items])
            except StoreError as error:
                if error.code not in {"STALE_WORKER", "DOCUMENT_NOT_FOUND"}:
                    raise
                self._mark(run, covered, "unavailable")  # an item's lease was lost, or the document is gone
                continue
            run.recorded.append(assessment.assessment_id)

    def _run_assessor(self, run: _Run, target: SecurityAssessmentTarget, items: list[AssessmentItem],
                      holds: Callable[[], Collection[int]] | None = None) -> list[SecurityAssessment] | None:
        """The records of one assessor request over `items` (`target`), each covering only its own items (#61 review
        N10): one per classification group of the results, one per failure. Items whose right `holds` no longer
        gives (asked once more after the reply, renewing the rest for the recording) are not recorded
        (`unavailable`); nor is a retryable failure of an attempt the job retries (`run.deferred`). None: a
        request-only restriction."""
        if self._assessor is None:
            raise ValueError("no assessor configured (F-06 gateway)")
        document = run.document.document
        criteria, additional = self.criteria()
        reply = self._assessor(AssessmentRequest(
            document_id=document.document_id, trigger=run.trigger, items=tuple(items),
            document_policy=document.data_policy, request_policy=run.request_policy,
            base_instructions=self._base, additional_instructions=additional, criteria=criteria, run_id=run.run_id,
            defer_transient=run.defer_transient, holds=holds))
        count = len(items)
        everything = range(count)
        interpreted = _interpret(reply, count, document.data_policy, run.request_policy)
        if interpreted is None:
            return None  # 3.13: a request-only restriction is not the document's assessment failure
        output, failures = interpreted
        held = set(everything) if holds is None else set(holds())
        self._mark(run, [item_key(items[index]) for index in everything if index not in held], "unavailable")
        records = []
        if output is not None:
            results = item_results(output, count, failures)
            for classification, indexes in result_groups(output, count, failures):
                indexes = [index for index in indexes if index in held]
                if not indexes:
                    continue
                group = set(indexes)
                confidences = [results[index][1] for index in indexes]
                findings = [finding for finding in output.findings if set(finding.item_indexes) <= group]
                records.append(self._assessment(
                    run, self._target(target.generation, [items[index] for index in indexes]), criteria,
                    reply.model, items, classification=classification, findings=findings,
                    confidence=None if None in confidences else min(confidences)))
        for error, indexes in _failure_groups(failures, held):
            if run.defer_transient and error.retryable:
                # left to the job retry (3.13, 3.12): not recorded, raised once the rest is recorded (`assess`)
                self._mark(run, [item_key(items[index]) for index in indexes], "failed", error)
                run.deferred = run.deferred or error
                continue
            records.append(self._assessment(run, self._target(target.generation, [items[index] for index in indexes]),
                                            criteria, None if reply.status == "no_model" else reply.model, items,
                                            error=error))
        return records

    def _record_id(self, run: _Run, target: SecurityAssessmentTarget) -> SecurityAssessmentId:
        """A record of an explicit re-assessment gets the id of the re-assessment and its first item, so a resumed
        call finds what it recorded (`_open`); any other record a new id."""
        if run.reassessment_id is None:
            return SecurityAssessmentId(new_uuid7())
        return reassessment_record_id(run.reassessment_id, run.document.document.document_id,
                                      "\n".join(item_key(target.items[0])))

    def _assessment(self, run: _Run, target: SecurityAssessmentTarget, criteria: SecurityAssessmentCriteria,
                    model: ModelUsage | None, items: Sequence[AssessmentItem], *,
                    classification: SecurityClassification | None = None, findings: Sequence[OutputFinding] = (),
                    confidence: float | None = None, error: Error | None = None) -> SecurityAssessment:
        """One record: `items` are the request's items the findings' indexes point at."""
        document_id = run.document.document.document_id
        recorded_findings = [SecurityFinding(
            category=finding.category, reason=finding.reason,
            source_locations=[location for index in dict.fromkeys(finding.item_indexes)
                              for location in items[index].source_range.source_locations or ()],
            confidence=finding.confidence, provenance=Provenance(origin=Origin.MODEL_GENERATED,
                                                                 confidence=finding.confidence))
            for finding in findings]
        values: dict[str, Any] = {
            "assessment_id": self._record_id(run, target), "document_id": document_id, "trigger": run.trigger,
            "target": target, "execution_status": "failed" if error else "succeeded",
            "classification": None if error else classification,
            "provenance": Provenance(origin=Origin.MODEL_GENERATED, confidence=None if error else confidence),
            "findings": recorded_findings, "criteria": criteria, "model": model, "requested_by": run.requested_by,
            "assessed_at": self._clock()}
        if error:
            values["error"] = error
        if run.run_id is not None:
            values["run_id"] = run.run_id
        return SecurityAssessment(**values)

    # --- pre-provision check (F-10 boundary, I-04) -------------------------------------------------------

    def ensure_assessed(self, document_id: DocumentId, items: Sequence[AssessmentItem], trigger: Trigger,
                        context: RequestContext, *, generation: Generation | None = None,
                        run_id: RunId | None = None) -> ProvisionCheck:
        """Contract 4.9 공통 제공 전 판별 for content the caller already passed through `access.can_access`.

        An item is `provisionable` when it is assessed and the document is searchable (judgment 3): one read of
        the records for all items. Only items without any result and with stored content are assessed now
        (`trigger` `query` or `direct_read`), as the module doc says; the statuses are `ItemStatus`."""
        if trigger not in PROVISION_TRIGGERS:
            raise ValueError("pre-provision checks use the query or direct_read trigger")
        state = self._security.get_state(document_id)
        record = self._documents.get_document(document_id)
        if record is None or record.deleted_at is not None or not is_searchable(state):
            return ProvisionCheck(tuple("unavailable" for _ in items), state, tuple(False for _ in items))
        if self.mode() != SecurityAssessmentMode.CONTENT:
            # #51: the document's approval and the access judgment decide; no item is checked or assessed here
            return ProvisionCheck(tuple("provisionable" for _ in items), state, tuple(False for _ in items))
        keys = [item_key(item) for item in items]
        denied = self._denials.of(run_id)
        found = self._security.item_states(document_id, keys)
        # The run's own refusal comes first (#61 review N06): a record another run made of the same content since
        # does not overturn what this run judged.
        statuses: list[ItemStatus | None] = [
            "withheld" if key in denied or value == "recorded" else
            "provisionable" if value == "assessed" else None
            for key, value in zip(keys, found, strict=True)]
        unassessed = [index for index, status in enumerate(statuses) if status is None]
        retryable = [False for _ in items]
        if unassessed:  # the exception path: content published without a matching assessment record
            outcome = self.assess(document_id, [items[index] for index in unassessed], trigger=trigger,
                                  requested_by=context.actor, request_policy=context.data_policy,
                                  generation=generation, run_id=run_id)
            for index, status, again in zip(unassessed, outcome.statuses, outcome.retryable, strict=True):
                statuses[index] = "provisionable" if status == "assessed" else status
                retryable[index] = again
            self._denials.add(run_id, [keys[index] for index in unassessed if statuses[index] == "withheld"])
            # The document's provision is decided once, after the check (#61 review N12): another job may have
            # changed its approval (or deleted it) while the items were assessed, and that holds for every item of
            # the check — those found assessed at first as much as those assessed now.
            state = outcome.state
            record = self._documents.get_document(document_id)
            if record is None or record.deleted_at is not None or not is_searchable(state):
                statuses = ["unavailable" if status == "provisionable" else status for status in statuses]
        return ProvisionCheck(tuple(statuses), state, tuple(retryable))

    # --- approval (I-02) ---------------------------------------------------------------------------------

    def _reviewable(self, context: RequestContext, document_id: DocumentId, *, deleted_is_stale: bool
                    ) -> DocumentRecord:
        """Scope check of the approval review path. With `deleted_is_stale` (a decision) a deleted document
        passes here and the store's write boundary rejects it as `SECURITY_DECISION_STALE`; otherwise (reading
        the review history) a deleted document is `DOCUMENT_NOT_FOUND` like any document outside the path."""
        if not has_permission(context, Permission.DOCUMENT_APPROVAL):
            raise SecurityServiceError(permission_denied_error())
        record = self._documents.get_document(document_id)
        if record is None:
            raise SecurityServiceError(not_found_error())
        facts = DocumentFacts(document=record.document,
                              deleted_at=None if deleted_is_stale else record.deleted_at)
        if not can_review_approval(context, facts):
            raise SecurityServiceError(not_found_error())
        return record

    def decide(self, context: RequestContext, document_id: DocumentId, assessment_ids: Sequence[str],
               expected_state_version: int, decision: Literal["approved", "rejected"], reason: str
               ) -> DocumentSecurityState:
        """Record an approval or rejection (3.13 `SecurityDecision`). The decider needs `document_approval`
        (`PERMISSION_DENIED`); a document outside the decider's scope is `DOCUMENT_NOT_FOUND`; a deleted,
        non-pending or changed state is `SECURITY_DECISION_STALE` from the store's write boundary.
        Approval does not change the classification; `on_approved` signals the held work to resume (I-03) in the
        same transaction as the decision."""
        self._reviewable(context, document_id, deleted_is_stale=True)
        with self._transaction():
            # The stores' lock order (document row, processing row, security state, jobs): the processing row a
            # resumed document moves (`on_approved`) is locked before the security state, as the publication
            # commit locks them, so a decision and a publish never wait for each other in a cycle.
            self._documents.lock_for_change(document_id)
            # Judged again on the locked document: an access change (access tags, collection) made after the
            # first check is either seen here or waits for this decision.
            self._reviewable(context, document_id, deleted_is_stale=True)
            state = self._security.record_decision(SecurityDecision(
                decision_id=SecurityDecisionId(new_uuid7()), document_id=document_id,
                assessment_ids=list(assessment_ids), expected_state_version=expected_state_version,
                decision=decision, reason=reason, decided_by=context.actor, decided_at=self._clock()))
            if decision == "approved" and self._on_approved is not None:
                self._on_approved(document_id, state)
            if decision == "rejected" and self._on_rejected is not None:
                self._on_rejected(document_id, state)  # work held for this decision ends (e.g. a reprocess)
        return state

    def review_snapshot(self, context: RequestContext, document_id: DocumentId
                        ) -> tuple[DocumentSecurityState, list[SecurityAssessment], list[SecurityDecision]]:
        """The approval review view of one moment (4.9 관리 경로): the state and the history read so that they
        belong together. Every assessment or decision record changes `state_version` in the same transaction,
        so the history is read between two reads of the state and taken only when the version did not move
        and every approval basis id is in it; otherwise it is read again. A decision made from this view is
        then made on exactly the assessments it shows (`SECURITY_DECISION_STALE` catches a later change)."""
        self._reviewable(context, document_id, deleted_is_stale=False)
        for _ in range(self._cas_attempts):
            before = self._security.get_state(document_id)
            assessments = self._security.list_assessments(document_id)
            decisions = self._security.list_decisions(document_id)
            after = self._security.get_state(document_id)
            if before is None or after is None:
                raise SecurityServiceError(not_found_error())
            shown = {item.assessment_id for item in assessments}
            if before.state_version == after.state_version and set(after.approval_basis_assessment_ids) <= shown:
                return after, assessments, decisions
        raise SecurityServiceError(make_error("DEPENDENCY_UNAVAILABLE", "보안 상태가 변경 중입니다. 다시 시도해 주세요."))

    def review_history(self, context: RequestContext, document_id: DocumentId
                       ) -> tuple[list[SecurityAssessment], list[SecurityDecision]]:
        """Assessments and decisions for the approval review path (4.9 관리 경로); not search evidence.
        A deleted document's history is not returned (`DOCUMENT_NOT_FOUND`)."""
        self._reviewable(context, document_id, deleted_is_stale=False)
        return self._security.list_assessments(document_id), self._security.list_decisions(document_id)

