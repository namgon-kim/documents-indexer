"""The evidence ledger working copy (contract 7.7). Only code changes it; model output is an input to the code.

The ledger is the run's whole state: goals, requirements, checks, evidence, actions and the documents excluded
during the run (`excluded`, 4.4: never added back). `Ledger` keeps them in
registration order (the 8.4 sort keys use it) and hands out the run-internal ids (`G1`, `R1`, `C1`, `E1`, `A1`;
unique inside the run, 1.1). `snapshot()` is the contract value saved with compare-and-swap (8.6).
"""
from collections.abc import Iterable
from typing import Any

from indexer.contract.agent import (
    CHECK_TRANSITIONS,
    Action,
    Check,
    CheckParameters,
    CheckState,
    Condition,
    EvidenceAssessment,
    EvidenceItem,
    EvidenceLedger,
    EvidenceRequirement,
    Goal,
    GoalChange,
    GoalType,
    GoalVerdict,
    RequirementCoverage,
    RequirementStatus,
    Stance,
)
from indexer.contract.common import (
    ActionId,
    CheckId,
    DocumentId,
    EvidenceId,
    GoalId,
    RequirementId,
    RunId,
    SnapshotId,
)
from indexer.contract.enums import CheckType
from indexer.contract.values import Completeness, CoverageGapReason, EvidenceRef

UNKNOWN = Completeness(state="unknown", reasons=[CoverageGapReason.METHOD_INCOMPLETE])


def initial_coverage() -> RequirementCoverage:
    return RequirementCoverage(scope=UNKNOWN, source_processing=UNKNOWN, execution=UNKNOWN)


class InvalidTransition(Exception):
    pass


class Ledger:
    def __init__(self, data: EvidenceLedger):
        self.run_id: RunId = data.run_id
        self.snapshot_id: SnapshotId = data.snapshot_id
        self.state_version = data.state_version
        self.goals: dict[GoalId, Goal] = {goal.goal_id: goal for goal in data.goals}
        self.requirements: dict[RequirementId, EvidenceRequirement] = {
            item.requirement_id: item for item in data.requirements}
        self.checks: dict[CheckId, Check] = {item.check_id: item for item in data.checks}
        self.evidence: dict[EvidenceId, EvidenceItem] = {item.evidence_id: item for item in data.evidence}
        self.actions: dict[ActionId, Action] = {item.action_id: item for item in data.actions}
        self.excluded: list[DocumentId] = list(data.excluded_document_ids)

    @classmethod
    def empty(cls, run_id: RunId, snapshot_id: SnapshotId) -> "Ledger":
        return cls(EvidenceLedger(run_id=run_id, state_version=0, snapshot_id=snapshot_id, goals=[], requirements=[],
                                  checks=[], evidence=[], actions=[], excluded_document_ids=[]))

    @classmethod
    def load(cls, data: dict[str, Any]) -> "Ledger":
        return cls(EvidenceLedger.model_validate(data))

    def snapshot(self, state_version: int | None = None) -> EvidenceLedger:
        return EvidenceLedger(run_id=self.run_id, state_version=self.state_version if state_version is None
                              else state_version, snapshot_id=self.snapshot_id, goals=list(self.goals.values()),
                              requirements=list(self.requirements.values()), checks=list(self.checks.values()),
                              evidence=list(self.evidence.values()), actions=list(self.actions.values()),
                              excluded_document_ids=list(self.excluded))

    # --- ids ------------------------------------------------------------------------------------------------

    @staticmethod
    def _next(prefix: str, existing: Iterable[str]) -> str:
        numbers = [int(key[len(prefix):]) for key in existing if key.startswith(prefix) and key[len(prefix):].isdigit()]
        return f"{prefix}{max(numbers, default=0) + 1}"

    # --- goals ----------------------------------------------------------------------------------------------

    def add_goal(self, *, parent: GoalId | None, goal_type: GoalType, required: bool, statement: str,
                 conditions: list[Condition], depends_on: list[GoalId], change: str) -> Goal:
        goal_id = GoalId(self._next("G", self.goals))
        history = [GoalChange(state_version=self.state_version, change=change, reason="goal analysis"
                              if change == "registered" else change, affected_goal_ids=[goal_id])]
        goal = Goal(goal_id=goal_id, parent_goal_id=parent, goal_type=goal_type, required=required,
                    statement=statement, conditions=conditions, depends_on=depends_on, candidates=[],
                    verdict=GoalVerdict.PENDING, outputs=[], history=history)
        self.goals[goal_id] = goal
        return goal

    def update_goal(self, goal_id: GoalId, **changes) -> Goal:
        goal = self.goals[goal_id]
        if goal.required and changes.get("required") is False:
            raise InvalidTransition("a required goal never becomes optional (7.2)")
        self.goals[goal_id] = goal.model_copy(update=changes)
        return self.goals[goal_id]

    def record_change(self, goal_id: GoalId, change: str, reason: str, affected: list[GoalId]) -> None:
        goal = self.goals[goal_id]
        entry = GoalChange(state_version=self.state_version, change=change, reason=reason, affected_goal_ids=affected)
        self.goals[goal_id] = goal.model_copy(update={"history": [*goal.history, entry]})

    def top_goals(self) -> list[Goal]:
        return [goal for goal in self.goals.values() if goal.parent_goal_id is None]

    def required_goals(self) -> list[Goal]:
        """Contract 9.2: the required top-level goals and their required sub-goals."""
        found = []
        for goal in self.goals.values():
            current, required = goal, goal.required
            while required and current.parent_goal_id is not None:
                current = self.goals[current.parent_goal_id]
                required = current.required
            if required:
                found.append(goal)
        return found

    # --- requirements and checks ----------------------------------------------------------------------------

    def add_requirement(self, goal_id: GoalId, statement: str, strictness: str,
                        depends_on: list[RequirementId] | None = None) -> EvidenceRequirement:
        requirement_id = RequirementId(self._next("R", self.requirements))
        item = EvidenceRequirement(requirement_id=requirement_id, goal_id=goal_id, statement=statement,
                                   strictness=strictness, status=RequirementStatus.UNCONFIRMED,
                                   coverage=initial_coverage(), relevant_source=None, check_ids=[], evidence_ids=[],
                                   counter_evidence_ids=[], depends_on=list(depends_on or ()))
        self.requirements[requirement_id] = item
        return item

    def update_requirement(self, requirement_id: RequirementId, **changes) -> EvidenceRequirement:
        self.requirements[requirement_id] = self.requirements[requirement_id].model_copy(update=changes)
        return self.requirements[requirement_id]

    def requirements_of(self, goal_id: GoalId) -> list[EvidenceRequirement]:
        return [item for item in self.requirements.values() if item.goal_id == goal_id]

    def add_check(self, requirement_id: RequirementId, check_type: CheckType, parameters: CheckParameters, *,
                  necessity: str = "required", reason: str | None = None,
                  substitutes: CheckId | None = None) -> Check:
        check_id = CheckId(self._next("C", self.checks))
        check = Check(check_id=check_id, requirement_id=requirement_id, check_type=check_type,
                      sequence=len(self.checks) + 1, necessity=necessity,
                      **({"not_applicable_reason": reason} if reason else {}), parameters=parameters,
                      state=CheckState.PENDING, **({"substitutes_check_id": substitutes} if substitutes else {}),
                      tool_call_ids=[], performed=None)
        self.checks[check_id] = check
        requirement = self.requirements[requirement_id]
        self.update_requirement(requirement_id, check_ids=[*requirement.check_ids, check_id])
        return check

    def update_check(self, check_id: CheckId, **changes) -> Check:
        check = self.checks[check_id]
        state = changes.get("state")
        if state is not None and state != check.state and state not in CHECK_TRANSITIONS[check.state]:
            raise InvalidTransition(f"check {check_id}: {check.state} → {state} is not a 7.4 transition")
        self.checks[check_id] = check.model_copy(update=changes)
        return self.checks[check_id]

    def checks_of(self, requirement_id: RequirementId, check_type: CheckType | None = None) -> list[Check]:
        return [self.checks[check_id] for check_id in self.requirements[requirement_id].check_ids
                if check_type is None or self.checks[check_id].check_type == check_type]

    # --- evidence -------------------------------------------------------------------------------------------

    def add_evidence(self, ref: EvidenceRef, tool_call_id: str | None) -> tuple[EvidenceItem, bool]:
        """The ledger item of `ref`; an identical reference (same `content_hash`) is the same item."""
        for item in self.evidence.values():
            if item.evidence_ref.content_hash == ref.content_hash:
                return item, False
        evidence_id = EvidenceId(self._next("E", self.evidence))
        item = EvidenceItem(evidence_id=evidence_id, evidence_ref=ref,
                            **({"tool_call_id": tool_call_id} if tool_call_id else {}), assessments=[])
        self.evidence[evidence_id] = item
        return item, True

    def assess(self, evidence_id: EvidenceId, requirement_id: RequirementId, stance: Stance, judged_by: str,
               reason: str | None = None) -> bool:
        """Add a judgment unless the requirement already has one for this evidence. True when added."""
        item = self.evidence[evidence_id]
        if any(entry.requirement_id == requirement_id and entry.superseded_by is None for entry in item.assessments):
            return False
        entry = EvidenceAssessment(requirement_id=requirement_id, stance=stance, judged_by=judged_by,
                                   **({"reason": reason} if reason else {}))
        self.evidence[evidence_id] = item.model_copy(update={"assessments": [*item.assessments, entry]})
        return True

    def withdraw(self, evidence_id: EvidenceId, requirement_id: RequirementId) -> bool:
        """Remove the requirement's judgment of the evidence: it was made on a premise that is no longer valid
        (7.6: a conclusion obtained on an invalidated premise is not reused). True when one was removed."""
        item = self.evidence[evidence_id]
        kept = [entry for entry in item.assessments if entry.requirement_id != requirement_id]
        if len(kept) == len(item.assessments):
            return False
        self.evidence[evidence_id] = item.model_copy(update={"assessments": kept})
        return True

    def stance(self, evidence_id: EvidenceId, requirement_id: RequirementId) -> Stance | None:
        for entry in self.evidence[evidence_id].assessments:
            if entry.requirement_id == requirement_id and entry.superseded_by is None:
                return entry.stance
        return None

    # --- actions --------------------------------------------------------------------------------------------

    def new_action_id(self) -> ActionId:
        return ActionId(self._next("A", self.actions))

    def put_action(self, action: Action) -> Action:
        self.actions[action.action_id] = action
        return action

    def update_action(self, action_id: ActionId, **changes) -> Action:
        self.actions[action_id] = self.actions[action_id].model_copy(update=changes)
        return self.actions[action_id]
