"""Code-first action selection (contract 8.3, 8.4; structure 7.6; plan A-06).

Input: requirements of goals that are not finished and their checks that are not finished (`pending`,
`awaiting_continuation`, `failed` with retries left, `unsupported`/`exhausted` needing a substitute). Each check
takes the first applicable rule, common rules first, then the tool rules:

| priority | rule id | condition → action |
|---|---|---|
| 1 | `common.continue_page` | a valid next page → the same call with the cursor |
| 2 | `common.retry` | a failed call with retries left → the same action again |
| 3 | `common.resolve_prerequisite` | the target set is not fixed → internal `scope_resolution`; a check whose prerequisite goal is not satisfied waits |
| 4 | `common.substitute` | an exact-match scan is unsupported/exhausted → `range_scan` over the same range and conditions |
| 5 | `tool.lookup_entity` | entity checks (none are registered while no entity index exists) |
| 6 | `tool.exact_search` | `exact_match_scan` |
| 7 | `tool.query` | `structured_query` with a resolved plan |
| 8 | `tool.calculate` | `calculation` with resolved operands |
| 9 | `tool.get_relations` | `relation_lookup` with a start handle |
| 10 | `tool.read` | `content_read`/`range_scan` with handles; `overview_read` of the resolved target documents |
| 11 | `tool.ranked_search` | `ranked_search`, `target_identification` |

The batch is sorted by (rule priority, goal order, requirement order, `Check.sequence`) and cut at
`max_parallel_actions`, so the same ledger, settings and attempt history give the same batch. Checks that need a
model's semantic decision (candidate judgment, a query plan or calculation operands) are reported in `needs` for
the assist step (8.4). Same-fingerprint checks share one action (8.3 결과 공유).
"""
import json
from dataclasses import dataclass, field
from typing import Any

from indexer.agent.ledger import Ledger
from indexer.contract.agent import TERMINAL_VERDICTS, Action, Check, CheckState, GoalVerdict
from indexer.contract.base import canonical_hash
from indexer.contract.common import CheckId, RequestContext
from indexer.contract.enums import CheckType
from indexer.contract.runs import RunRequest
from indexer.contract.search import ExactMatchCondition
from indexer.contract.tools import OVERVIEW_DOCUMENTS, ToolName
from indexer.contract.values import ElementRef

RULES = ["common.continue_page", "common.retry", "common.resolve_prerequisite", "common.substitute",
         "tool.lookup_entity", "tool.exact_search", "tool.query", "tool.calculate", "tool.get_relations",
         "tool.read", "tool.ranked_search"]
PRIORITY = {rule: index for index, rule in enumerate(RULES)}
TOOL_RULE = {CheckType.EXACT_MATCH_SCAN: ("tool.exact_search", ToolName.SEARCH),
             CheckType.STRUCTURED_QUERY: ("tool.query", ToolName.QUERY),
             CheckType.CALCULATION: ("tool.calculate", ToolName.CALCULATE),
             CheckType.RELATION_LOOKUP: ("tool.get_relations", ToolName.GET_RELATIONS),
             CheckType.CONTENT_READ: ("tool.read", ToolName.READ), CheckType.RANGE_SCAN: ("tool.read", ToolName.READ),
             CheckType.OVERVIEW_READ: ("tool.read", ToolName.READ),
             CheckType.REVISION_LINEAGE: ("tool.get_relations", ToolName.GET_RELATIONS),
             CheckType.RANKED_SEARCH: ("tool.ranked_search", ToolName.SEARCH),
             CheckType.TARGET_IDENTIFICATION: ("tool.ranked_search", ToolName.SEARCH),
             CheckType.ENTITY_OCCURRENCE_SCAN: ("tool.lookup_entity", ToolName.LOOKUP_ENTITY)}
MODEL_RESOLVED = frozenset({CheckType.STRUCTURED_QUERY, CheckType.CALCULATION, CheckType.CONTENT_READ,
                            CheckType.RELATION_LOOKUP, CheckType.REVISION_LINEAGE})
TABLE_KINDS = ["table_summary", "dataset_schema"]


@dataclass
class Selected:
    rule_id: str
    tool: ToolName | str  # "internal" for scope resolution
    input: dict[str, Any]
    check_ids: list[CheckId]
    fingerprint: str
    sort_key: tuple
    retry_of: str | None = None  # the failed action re-run by common.retry


@dataclass
class Selection:
    actions: list[Selected] = field(default_factory=list)
    shared: list[tuple[str, CheckId]] = field(default_factory=list)  # (succeeded action id, check id)
    needs: list[CheckId] = field(default_factory=list)  # checks waiting for a model decision
    exhausted_fingerprints: int = 0  # candidates dropped as repeats of finished failed actions (cycle)
    exhausted_checks: list[CheckId] = field(default_factory=list)  # the checks of those candidates


def search_filter(request: RunRequest, page_range: tuple[int, int] | None = None,
                  tables: bool = False, documents: list[str] | None = None) -> dict[str, Any] | None:
    """The search prefilter: the requested scope, or `documents` (the resolved target set without the documents
    this run excluded, 4.4) once the run has excluded a document."""
    scope = request.requested_scope
    found: dict[str, Any] = {}
    if documents is not None:
        found["document_ids"] = list(documents)
    elif scope.document_ids is not None:
        found["document_ids"] = list(scope.document_ids)
    if scope.collection_ids is not None:
        found["collection_ids"] = list(scope.collection_ids)
    if scope.tags is not None:
        found["tags_any"] = list(scope.tags)
    if page_range is not None:
        found["page_range"] = {"start": page_range[0], "end": page_range[1]}
    if tables:
        found["element_types"] = ["table"]
    return found or None


def kept_documents(ledger: Ledger, check: Check, excluded: set[str]) -> list[str] | None:
    """4.4 우선 규칙: a document excluded during the run is never added back, so once there is one every search
    is restricted to the requirement's resolved target set without the excluded documents (None: no exclusion,
    the requested scope applies as it is)."""
    if not excluded:
        return None
    source = ledger.requirements[check.requirement_id].relevant_source
    documents = {item.document_id for item in source.ranges} if source is not None else set()
    return sorted(documents - set(excluded))


def page_range_of(check: Check) -> tuple[int, int] | None:
    for condition in check.parameters.conditions or ():
        if condition.startswith("pages="):
            start, end = condition[len("pages="):].split("-")
            return int(start), int(end)
    return None


def match_conditions(check: Check) -> list[str]:
    """The exact or value conditions of a check (JSON), without its page condition."""
    return [text for text in check.parameters.conditions or () if not text.startswith("pages=")]


def substitute_scope(ledger: Ledger, check: Check) -> list | None:
    """The range a substitute scan must cover: the range the replaced check was to check (`parameters.scope`,
    taken from its `PerformedScope`), else the requirement's resolved target set."""
    if check.parameters.scope:
        return list(check.parameters.scope)
    source = ledger.requirements[check.requirement_id].relevant_source
    return list(source.ranges) if source is not None else None


def fingerprint(tool: str, payload: dict[str, Any], ledger: Ledger, context: RequestContext,
                prerequisites: list[str], excluded: set[str]) -> str:
    """8.3: tool, normalized input, snapshot, policy version, prerequisite result references (plus the
    documents this run excluded since: a changed range is a different action, 7.6)."""
    return canonical_hash({"tool": str(tool), "input": payload, "snapshot": ledger.snapshot_id,
                           "policy": [context.data_policy.policy_version, context.access_scope.scope_version],
                           "prerequisites": sorted(prerequisites), "excluded": sorted(excluded)})


def _goal_order(ledger: Ledger) -> dict:
    return {goal_id: index for index, goal_id in enumerate(ledger.goals)}


def prerequisite_values(ledger: Ledger, check: Check) -> tuple[list[str], list[str], bool]:
    """(terms from prerequisite outputs, prerequisite evidence ids, all prerequisites ready)."""
    terms, evidence_ids = [], []
    for link in check.parameters.inputs or ():
        goal = ledger.goals.get(link.from_goal)
        if goal is None or goal.verdict != GoalVerdict.SATISFIED or not goal.outputs:
            return [], [], False
        output = next((item for item in goal.outputs if item.key == link.output_key), None)
        if output is None:
            return [], [], False
        evidence_ids += output.evidence_ids
        if link.input_field == "terms":
            values = output.values if link.output_index is None else output.values[link.output_index:
                                                                                  link.output_index + 1]
            terms += [str(value.raw if value.raw is not None else value.value) for value in values][:5]
    return terms, evidence_ids, True


def overview_targets(ledger: Ledger, check: Check, excluded: set[str]) -> list[str] | None:
    """The documents an overview read covers: the requirement's resolved target documents when they are at most
    `OVERVIEW_DOCUMENTS`; otherwise the documents its own search ranked, in rank order, once that search finished
    (never an arbitrary few of a large scope). None: not decided yet (the scope or the search is still open); []:
    there is nothing to read the overview of."""
    source = ledger.requirements[check.requirement_id].relevant_source
    if source is None:
        return None
    targets = sorted({item.document_id for item in source.ranges} - set(excluded))
    if len(targets) <= OVERVIEW_DOCUMENTS:
        return targets
    search = next((item for item in ledger.checks_of(check.requirement_id, CheckType.RANKED_SEARCH)
                   if not item.parameters.scope), None)
    if search is None:
        return []
    if search.state not in (CheckState.COMPLETED, CheckState.EXHAUSTED, CheckState.FAILED, CheckState.UNSUPPORTED):
        return None
    ranked: list[str] = []
    calls = set(search.tool_call_ids)
    for item in ledger.evidence.values():
        if item.tool_call_id in calls:
            for document_id in item.evidence_ref.document_ids:
                if document_id in targets and document_id not in ranked:
                    ranked.append(document_id)
    return ranked[:OVERVIEW_DOCUMENTS]


def rule_input(ledger: Ledger, check: Check, request: RunRequest, settings, excluded: set[str]
               ) -> tuple[dict | None, list[str]]:
    """The tool input a rule builds for a check (None when a model decision is needed or inputs are missing)."""
    terms, prerequisites, ready = prerequisite_values(ledger, check)
    if not ready:
        return None, []
    documents = kept_documents(ledger, check, excluded)
    if check.check_type in (CheckType.RANKED_SEARCH, CheckType.TARGET_IDENTIFICATION):
        query = " ".join([*(check.parameters.terms or []), *terms]).strip()[:2000]
        tables = check.check_type == CheckType.TARGET_IDENTIFICATION
        data = {"mode": "ranked", "query": query or "?", "limit": settings.search_limit, "rerank": True}
        found = search_filter(request, page_range_of(check), tables, documents)
        # A search the code registered inside one section (after an overview read): its section's subtree only.
        sections = [item.to_contract() for item in check.parameters.scope or () if isinstance(item, ElementRef)]
        if sections:
            found = {**(found or {}), "section_refs": sections}
        if found:
            data["filter"] = found
        if tables:
            data["representation_kinds"] = TABLE_KINDS
        return data, prerequisites
    if check.check_type == CheckType.OVERVIEW_READ:
        targets = overview_targets(ledger, check, excluded)
        if not targets:
            return None, prerequisites
        return {"mode": "overview", "document_ids": targets}, prerequisites
    if check.check_type == CheckType.EXACT_MATCH_SCAN:
        conditions = [ExactMatchCondition.model_validate_json(text).to_contract()
                      for text in match_conditions(check)]
        data = {"mode": "exact_match", "exact_conditions": conditions, "limit": settings.exact_limit,
                "result_unit": "element"}
        found = search_filter(request, page_range_of(check), documents=documents)
        if found:
            data["filter"] = found
        return data, prerequisites
    if check.check_type == CheckType.RANGE_SCAN and check.substitutes_check_id:
        # common.substitute: the same range and conditions as the replaced check (7.4 rule 3).
        ranges = [item.to_contract() for item in substitute_scope(ledger, check) or ()
                  if item.document_id not in excluded]
        conditions = [json.loads(text) for text in match_conditions(check)]
        if not ranges or not conditions or page_range_of(check) is not None:
            return None, prerequisites
        return {"mode": "scan", "scan_scope": ranges, "scan_conditions": conditions}, prerequisites
    if check.parameters.tool_input is not None:
        return dict(check.parameters.tool_input), prerequisites
    return None, prerequisites


def _actions_by_fingerprint(ledger: Ledger) -> dict[str, Action]:
    found: dict[str, Action] = {}
    for action in ledger.actions.values():
        found[action.fingerprint] = action  # the latest action of a fingerprint wins
    return found


def select(ledger: Ledger, request: RunRequest, settings, excluded: set[str]) -> Selection:
    selection = Selection()
    order = _goal_order(ledger)
    requirement_order = {requirement_id: index for index, requirement_id in enumerate(ledger.requirements)}
    previous = _actions_by_fingerprint(ledger)
    candidates: dict[str, Selected] = {}
    retries = settings.limits.max_retries_per_action
    for requirement in ledger.requirements.values():
        goal = ledger.goals[requirement.goal_id]
        if goal.verdict in TERMINAL_VERDICTS:
            continue
        scope_done = any(check.check_type == CheckType.SCOPE_RESOLUTION and check.state == CheckState.COMPLETED
                         for check in ledger.checks_of(requirement.requirement_id))
        prerequisites_ready = all(ledger.goals[other].verdict == GoalVerdict.SATISFIED for other in goal.depends_on)
        for check in ledger.checks_of(requirement.requirement_id):
            if check.necessity != "required":
                continue
            key_base = (order[goal.goal_id], requirement_order[requirement.requirement_id], check.sequence)
            if check.check_type == CheckType.SCOPE_RESOLUTION:
                if check.state == CheckState.PENDING:
                    data = {"requested_scope": request.requested_scope.to_contract()}
                    _add(candidates, Selected("common.resolve_prerequisite", "internal", data, [check.check_id],
                                              fingerprint("internal:scope_resolution", data, ledger,
                                                          request.request_context, [], excluded),
                                              (PRIORITY["common.resolve_prerequisite"], *key_base)))
                continue
            if not scope_done or not prerequisites_ready:
                continue  # common.resolve_prerequisite: the scope or a prerequisite goal comes first
            if check.check_type == CheckType.CANDIDATE_JUDGMENT:
                if check.state == CheckState.PENDING:
                    selection.needs.append(check.check_id)
                continue
            if check.state == CheckState.AWAITING_CONTINUATION and check.parameters.tool_input:
                rule, tool = "common.continue_page", TOOL_RULE[check.check_type][1]
                data = dict(check.parameters.tool_input)
            elif check.state == CheckState.FAILED:
                last = _last_action(ledger, check.check_id)
                if last is None or last.attempt_count > retries or not check.parameters.tool_input:
                    continue
                rule, tool, data = "common.retry", TOOL_RULE[check.check_type][1], dict(check.parameters.tool_input)
                selected = Selected(rule, tool, data, [check.check_id], last.fingerprint,
                                    (PRIORITY[rule], *key_base), retry_of=last.action_id)
                _add(candidates, selected)
                continue
            elif check.state in (CheckState.UNSUPPORTED, CheckState.EXHAUSTED):
                continue  # substitutes are registered by the runtime (common.substitute) and selected as checks
            elif check.state == CheckState.PENDING:
                if check.check_type not in TOOL_RULE:
                    continue
                data, _ = rule_input(ledger, check, request, settings, excluded)
                if data is None:
                    if check.check_type in MODEL_RESOLVED:
                        selection.needs.append(check.check_id)
                    continue
                rule, tool = TOOL_RULE[check.check_type]
                if check.substitutes_check_id:
                    rule = "common.substitute"
            else:
                continue
            _, prerequisites, _ = prerequisite_values(ledger, check)
            mark = fingerprint(tool, data, ledger, request.request_context, prerequisites, excluded)
            earlier = previous.get(mark)
            if earlier is not None and rule != "common.continue_page":
                if earlier.status == "succeeded":
                    selection.shared.append((earlier.action_id, check.check_id))
                    continue
                if earlier.status in ("running", "planned"):
                    continue
                if earlier.status == "failed" and earlier.attempt_count > retries:
                    selection.exhausted_fingerprints += 1
                    selection.exhausted_checks.append(check.check_id)
                    continue
            _add(candidates, Selected(rule, tool, data, [check.check_id], mark, (PRIORITY[rule], *key_base)))
    ordered = sorted(candidates.values(), key=lambda item: item.sort_key)
    selection.actions = ordered[:max(1, settings.limits.max_parallel_actions)]
    return selection


def _add(candidates: dict[str, Selected], selected: Selected) -> None:
    existing = candidates.get(selected.fingerprint)
    if existing is None:
        candidates[selected.fingerprint] = selected
        return
    existing.check_ids += [check_id for check_id in selected.check_ids if check_id not in existing.check_ids]
    existing.sort_key = min(existing.sort_key, selected.sort_key)


def _last_action(ledger: Ledger, check_id: CheckId) -> Action | None:
    found = [action for action in ledger.actions.values() if check_id in action.check_ids and action.tool != "internal"]
    return found[-1] if found else None
