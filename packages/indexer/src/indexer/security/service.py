"""`security` service (plan F-10 호출 경계, group 1 I-01·I-02; contract 3.13, 4.9 제공 조건, 11.2).

Other modules call only this service to check, run and record security assessments, to decide approvals and
to save assessment settings (the dependency test forbids calling the store's record methods elsewhere).

Assessment modes (contract 3.13 #51, `SecurityAssessmentSettings.mode`): `document` (the default) judges a document
version once, after its extraction and before its publication (`assess_document`), and `disabled` records a skipped
assessment.

- `assess_document`: the assessment of one document version, under the version's own lease (plan F-04,
  `document_lease_key`); results are recorded with the state derived by `rules.derive_next_state` (compare-and-swap
  on `state_version`, re-derived on conflict) and the lease token checked at the store's write boundary
  (`STALE_WORKER` for a late writer).
- `provisionable`: whether a document's published content is provided at all (contract 4.9): it exists, is not
  deleted and is searchable (judgment 3). Callers pass content that already passed `access`.
- `set_coverage`: the `assessment_coverage` of the generation a publication makes.
- `decide`, `save_settings`, `settings`, `state`, `review_snapshot`: approval and settings (I-02).

The model call goes through an injected `Assessor` (the F-06 gateway wraps `TaskType.security_assessment`;
it combines the data policies, picks the model and retries transient failures, so a `failed` reply is final).
"""
import uuid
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
    SecurityAssessmentId,
    SecurityDecisionId,
)
from indexer.contract.documents import Document
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.ingestion import (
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
from indexer.security.items import AssessmentItem, input_hash
from indexer.security.rules import derive_next_state, effective_classification, is_searchable, item_keys
from indexer.store.base import Clock, new_uuid7, utc_now
from indexer.store.documents.interface import DocumentRecord, DocumentStore
from indexer.store.errors import StoreError, store_error
from indexer.store.security.interface import (
    DECIDED,
    WORKER_TRIGGERS,
    JobFence,
    SecurityStore,
    document_lease_key,
    identity_key,
)

Trigger = Literal["upload", "reprocess"]
# Implementation error registry (contract 3.15: codes outside the contract tables get one category each).
OUTPUT_INVALID = "SECURITY_OUTPUT_INVALID"
def _with_previous(assessment: SecurityAssessment, history: Sequence[SecurityAssessment]) -> SecurityAssessment:
    """`assessment` with its 3.13 `previous_assessment_id` (the latest recorded assessment of one of its targets),
    found in the history `record` reads anyway, newest first."""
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
    """What the assessor receives. `request_policy` is the policy of the reprocess that asks (none at upload); the
    gateway combines it with `document_policy` (contract 1.7). Items carry stored content only."""
    document_id: DocumentId
    trigger: Trigger
    items: tuple[AssessmentItem, ...]
    document_policy: DataPolicy
    request_policy: DataPolicy | None
    base_instructions: BaseInstructions
    additional_instructions: str | None
    criteria: SecurityAssessmentCriteria
    # Upload/reprocess attempt that the job queue can still retry (3.13: transient errors use the job retry,
    # 3.12): a retryable failure of an item is not recorded but raised to the job (`AssessmentDeferred`) once the
    # attempt judges the document version again.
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
    `output` covers the other items only (#61 review N10). `partial` are items with a result whose content was not
    all judged (one judged by its judgment units, some without a result): the record does not name them judged.

    With `no_model`, `error` is the gateway's selection error (its `details.causes` name what failed) and
    `request_only` is the gateway's `request_only_restriction`: no candidate passed only because of the
    request policy, while the document's own policy and settings would have a model."""
    status: Literal["output", "failed", "no_model"]
    output: Any = None
    model: ModelUsage | None = None
    error: Error | None = None
    request_only: bool = False
    failures: Mapping[int, Error] = field(default_factory=dict)
    partial: Collection[int] = frozenset()


class AssessmentDeferred(Exception):
    """A retryable failure of an ingestion attempt the job queue retries (`defer_transient`): raised instead of
    recording it, so the retry judges the document version again (3.13, 3.12; #61 review N10). `error` is the
    contract error the job runner reads."""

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


_REASSESSMENT_NAMESPACE = uuid.UUID("0f4d3a52-6f0e-5c1a-9a59-3d0c8a6b2e71")


def reassessment_record_id(reassessment_id: str, document_id: DocumentId, target_key: str,
                           occurrence: int = 0) -> SecurityAssessmentId:
    """Record id of one unit of an explicit re-assessment: stable per (re-assessment, document, target,
    occurrence). `occurrence` counts the records it already made of this target: content read again after another
    content is judged again, and that record is the re-assessment's own too."""
    name = f"{reassessment_id}\n{document_id}\n{target_key}" + (f"\n{occurrence}" if occurrence else "")
    return SecurityAssessmentId(str(uuid.uuid5(_REASSESSMENT_NAMESPACE, name)))


class SecurityService:
    def __init__(self, security: SecurityStore, documents: DocumentStore,
                 base_instructions: BaseInstructions | None = None,
                 assessor: Assessor | None = None, *, clock: Clock = utc_now,
                 lease_ttl: timedelta = timedelta(minutes=5), cas_attempts: int = 5,
                 on_assessed: Callable[[DocumentId, DocumentSecurityState], None] | None = None,
                 on_approved: Callable[[DocumentId, DocumentSecurityState], None] | None = None,
                 on_rejected: Callable[[DocumentId, DocumentSecurityState], None] | None = None,
                 transaction: Callable[[], AbstractContextManager] = nullcontext):
        """`transaction` is the stores' transaction (`Database.transaction`): an assessment and what `on_assessed`
        makes of it, and an approval and its `on_approved` resume signal, are written in it together, so a crash
        between them leaves neither (I-02 재개 신호).

        `base_instructions` are what assessing and the settings are made against: a service that only answers
        whether a document is provided, or takes approval decisions, is composed without them."""
        if assessor is not None and base_instructions is None:
            raise ValueError("an assessor needs the base instructions")
        self._security, self._documents, self._base, self._assessor = security, documents, base_instructions, assessor
        self._clock, self._ttl = clock, lease_ttl
        self._cas_attempts, self._on_approved, self._transaction = cas_attempts, on_approved, transaction
        self._on_assessed, self._on_rejected = on_assessed, on_rejected

    def _instructions(self) -> BaseInstructions:
        if self._base is None:
            raise RuntimeError("this security service was composed without base instructions")
        return self._base

    # --- state and settings ------------------------------------------------------------------------------

    def state(self, document_id: DocumentId) -> DocumentSecurityState | None:
        """Current document security state (input of access judgment 3)."""
        return self._security.get_state(document_id)

    def settings(self) -> SecurityAssessmentSettings | None:
        return self._security.get_settings()

    @property
    def base_version(self) -> str | None:
        """The version of the base instructions this service was composed with; None without them."""
        return self._base.version if self._base is not None else None

    def criteria(self) -> tuple[SecurityAssessmentCriteria, str | None]:
        """Criteria of a new assessment: the code's base version and the saved additional instructions."""
        saved = self._security.get_settings()
        additional = saved.additional_instructions if saved else None
        return (SecurityAssessmentCriteria(base_version=self._instructions().version,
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
        settings access check of contract 10.1. `mode`: the assessment mode (#51; None keeps the one in force).
        Settings are made against base instructions: a service composed without them saves none."""
        if self._base is None:
            raise SecurityServiceError(make_error(
                "DEPENDENCY_UNAVAILABLE", "기본 판별 지침이 설정되지 않아 판별 설정을 저장할 수 없습니다."))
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

    def set_coverage(self, document_id: DocumentId, coverage: Completeness, fence: JobFence,
                     assessment_id: str | None = None) -> DocumentSecurityState:
        """Record the `assessment_coverage` of the generation the job publishes (3.13; computed from that
        generation's content, `ingestion.workers.extract.coverage_of_generation`), under the job's fence. With the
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

    def record(self, assessment: SecurityAssessment, *, coverage: Completeness | None = None,
               fencing_token: int | None = None, unpublished: bool = False) -> DocumentSecurityState:
        """Record one assessment with the state derived by the 3.13 rules (re-derived on a CAS conflict)."""
        owner = self._owner(assessment.document_id)
        for _ in range(self._cas_attempts):
            state = self._security.get_state(assessment.document_id)
            if state is None:
                raise store_error("DOCUMENT_NOT_FOUND", "document has no security state")
            history = self._security.list_assessments(assessment.document_id)
            assessment = _with_previous(assessment, history)
            next_state = derive_next_state(state, assessment, owner, now=self._clock(),
                                           coverage=coverage, unpublished=unpublished)
            try:
                with self._transaction():
                    # the stores' lock order (`decide`): the processing row `on_assessed` may move comes before the
                    # security state
                    self._documents.get_processing_state(assessment.document_id, lock=True)
                    recorded = self._security.record_assessment(assessment, state.state_version, next_state,
                                                                fencing_token)
                    if self._on_assessed is not None:
                        self._on_assessed(assessment.document_id, recorded)
                return recorded
            except StoreError as error:
                if error.code != "STATE_VERSION_MISMATCH":
                    raise
        raise store_error("STATE_VERSION_MISMATCH", "security state kept changing; retry the assessment")

    # --- assessment --------------------------------------------------------------------------------------

    def assess_document(self, document_id: DocumentId, units: Sequence[AssessmentItem], *, trigger: Trigger,
                        requested_by: Actor, generation: Generation,
                        coverage: Callable[[Collection[int] | None], Completeness],
                        request_policy: DataPolicy | None = None, reassessment_id: str | None = None,
                        defer_transient: bool = False) -> DocumentAssessment:
        """The `document`- or `disabled`-mode assessment of one document version (contract 3.13 #51), by the mode in
        force when it starts. `units`: the content units of the generation, each judged whole in one item.
        `coverage(judged)`: the generation's `assessment_coverage` when the units at the indexes `judged` are the
        ones judged successfully (None: nothing of the document was ever judged) — computed from what was judged,
        never from what was extracted (3.13 판별 범위).

        - A decided document (`approved`, `rejected`) is not judged again: the record the decision was made on is
          `reused`, also when the decision is made while this call judges it (its result is not recorded).
        - `document`: the latest final assessment (succeeded or finally failed) is reused when it sent the same
          content as `units` (`items.input_hash`) and, for an explicit re-assessment (`reassessment_id`, 3.12
          `from_step = assess_security`), is that re-assessment's own record (a resumed job); it is looked for again
          once the document version's lease is held. Otherwise every unit goes to the assessor; the document's result is the
          units' combined by rule: the most restrictive, `sensitive` when any unit is; a unit without a result
          (and no sensitive unit) fails the assessment, and no content at all is a failure too. One record, written
          under the document version's lease, naming the units judged.
        - `disabled`: a document without any record gets a skipped one (`not_required`, not assessed); a document
          already assessed is kept as it is: its `document` judgment covers the units it judged with the same
          content; without one the document's state stands, its coverage included.
        `defer_transient` (a job attempt that is not the last): a retryable failure is raised to the job
        (`AssessmentDeferred`) instead of being recorded."""
        if trigger not in WORKER_TRIGGERS:
            raise ValueError("a document assessment belongs to ingestion (upload or reprocess)")
        record = self._documents.get_document(document_id)
        state = self._security.get_state(document_id)
        if record is None or record.deleted_at is not None or state is None:
            return DocumentAssessment("unavailable", state)
        mode = self.mode()
        source = record.document.file.sha256
        sent = input_hash(units)

        def matching(found: SecurityAssessment | None) -> Collection[int] | None:
            if found is None:
                return None
            hashes = {item.content_hash for item in found.target.items}
            return [index for index, unit in enumerate(units) if unit.content_hash in hashes]

        if mode == SecurityAssessmentMode.DISABLED and self._security.list_assessments(document_id):
            kept = self._latest_judgment(document_id)
            if kept is None:  # 3.13: a mode change never rewrites what the earlier judgment recorded
                return DocumentAssessment("kept", state, state.latest_assessment_id, state.assessment_coverage)
            return DocumentAssessment("kept", state, kept.assessment_id, coverage(matching(kept)))
        found = self._reusable(document_id, sent, reassessment_id) \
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
                found = self._reusable(document_id, sent, reassessment_id)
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
                                    fencing_token=lease.fencing_token)
            except StoreError as error:
                # decided while the units were judged: the store kept the decision, and the record it was made on
                if error.code == "SECURITY_ALREADY_DECIDED":
                    decided = self._reusable(document_id, sent, None)
                    return DocumentAssessment("reused", self._security.get_state(document_id), decided.assessment_id,
                                              coverage(matching(decided)))
                # the lease was lost while the units were judged or before the record, or the document is gone
                if error.code not in {"STALE_WORKER", "DOCUMENT_NOT_FOUND"}:
                    raise
                return DocumentAssessment("unavailable", self._security.get_state(document_id))
            return DocumentAssessment("skipped" if mode == SecurityAssessmentMode.DISABLED else "assessed", state,
                                      assessment.assessment_id, covered)
        finally:
            self._release(key, lease.fencing_token)

    def _latest_judgment(self, document_id: DocumentId) -> SecurityAssessment | None:
        """The latest `document` record (succeeded or finally failed): the one the document's state follows."""
        return next((item for item in reversed(self._security.list_assessments(document_id))
                     if item.mode == SecurityAssessmentMode.DOCUMENT), None)

    def _reusable(self, document_id: DocumentId, sent: str, reassessment_id: str | None
                  ) -> SecurityAssessment | None:
        """The record that stands for a judgment of what is `sent` (`items.input_hash`): of a decided document, the
        record its decision was made on (it is not judged again, 3.13); else the latest judgment when it sent the
        same content — for an explicit re-assessment, only that re-assessment's own record. Only the latest: the
        state follows it, so an earlier record of the same content is not the state's basis."""
        state = self._security.get_state(document_id)
        if state.approval_state in DECIDED:
            return self._security.get_assessment(state.latest_assessment_id)
        latest = self._latest_judgment(document_id)
        if latest is None or latest.target.input_hash != sent:
            return None
        if reassessment_id is not None \
                and latest.assessment_id not in self._reassessment_ids(reassessment_id, document_id, sent)[0]:
            return None
        return latest

    def _reassessment_ids(self, reassessment_id: str, document_id: DocumentId, sent: str
                          ) -> tuple[list[SecurityAssessmentId], SecurityAssessmentId]:
        """The ids this re-assessment has recorded of what is `sent`, and the id its next record of it takes."""
        taken: list[SecurityAssessmentId] = []
        while True:
            own = reassessment_record_id(reassessment_id, document_id, sent, len(taken))
            if self._security.get_assessment(own) is None:
                return taken, own
            taken.append(own)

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
        partial: Collection[int] = ()
        if count:
            reply = self._assessor(AssessmentRequest(
                document_id=document.document_id, trigger=trigger, items=tuple(units),
                document_policy=document.data_policy, request_policy=request_policy, base_instructions=self._instructions(),
                additional_instructions=additional, criteria=criteria, defer_transient=defer_transient,
                holds=holds))
            interpreted = _interpret(reply, count, document.data_policy, request_policy)
            if interpreted is None:
                return None
            output, failures = interpreted
            model = None if reply.status == "no_model" else reply.model
            partial = reply.partial
        else:
            output, failures = None, {}
        if lost:
            raise store_error("STALE_WORKER", "the document assessment's lease was lost")
        results = item_results(output, count, failures) if output is not None else {}
        judged = sorted(set(results) - set(partial))  # wholly judged: what the record and coverage may name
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
        sent = input_hash(units)
        # of a re-assessment fixed, so a resumed job finds it (`_reusable`)
        assessment_id = SecurityAssessmentId(new_uuid7()) if reassessment_id is None \
            else self._reassessment_ids(reassessment_id, document.document_id, sent)[1]
        values: dict[str, Any] = {
            "assessment_id": assessment_id,
            "document_id": document.document_id, "trigger": trigger,
            "target": SecurityAssessmentTarget(
                generation=generation, source_sha256=source, input_hash=sent,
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

    def _release(self, key: tuple[DocumentId, str], token: int) -> None:
        try:
            self._security.assessment_leases.release(key, token)
        except StoreError:
            pass  # the lease was already reclaimed; the late write was rejected

    # --- provision (contract 4.9) -------------------------------------------------------------------------

    def provisionable(self, document_id: DocumentId) -> bool:
        """Whether the document's content is provided: it exists, is not deleted and its approval leaves it
        searchable (contract 4.9 judgment 3, the current values)."""
        record = self._documents.get_document(document_id)
        return (record is not None and record.deleted_at is None
                and is_searchable(self._security.get_state(document_id)))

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
        """Record an approval or rejection (3.13 `SecurityDecision`), the first one or a change of the other. The decider needs `document_approval`
        (`PERMISSION_DENIED`); a document outside the decider's scope is `DOCUMENT_NOT_FOUND`; a deleted,
        not-to-be-decided, already so decided or changed state is `SECURITY_DECISION_STALE` from the store's write boundary.
        Approval does not change the classification; `on_approved` signals the held work to resume (I-03) in the
        same transaction as the decision."""
        self._reviewable(context, document_id, deleted_is_stale=True)
        with self._transaction():
            # The stores' lock order (document row, processing row, security state, jobs), taken before the
            # decision and what follows it (`on_approved`, `on_rejected`), as the end of a publication takes them:
            # a decision and a publish never wait for each other in a cycle.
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
