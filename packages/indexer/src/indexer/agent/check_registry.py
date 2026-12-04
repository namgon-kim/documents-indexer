"""Registration table of evidence requirements and checks (structure 7.5 표·규칙 1; plan A-04 구현 결정).

`GoalType` × goal conditions × snapshot capability → the checks a requirement must register. The model's plan
names goals, conditions and search terms; this table, not the model, decides which methods are required, so a
missing mandatory method cannot slip through the model output.

- Every requirement starts with `scope_resolution` (internal: the target set from the snapshot's document list
  and the requested scope).
- General search (rule 4: lookup, location, fact check, procedure, summary, diagram explanation, point in time,
  version comparison, comparison, multi-hop, extraction without a full listing): `ranked_search` (`standard`), plus
  `exact_match_scan` only when the question states exact names or identifiers. `candidate_judgment` is
  registered when candidates appear (7.4), never up front.
- Strict goals (rule 5: enumeration, aggregation, absence proof): a whole-range method. Aggregation and
  enumeration over a table: `target_identification` (ranked search over tables) and `structured_query` whose plan
  is resolved from the identified table (assist, 8.4); enumeration by exact names: `exact_match_scan`; absence
  proof: `exact_match_scan` when exact names exist (otherwise there is no whole-range method for a semantic
  condition and the requirement cannot be satisfied, rule 3) plus `ranked_search` to find refuting cases.
- Goals about whole documents (summary, comparison, version comparison, without a page condition): `overview_read`
  before the search. Once it completed, the runtime registers one `ranked_search` inside each summarized section
  (`section_refs`), so the evidence covers the document's parts and still comes from source elements.
- A goal with a calculation (comparison of values): `calculation` whose operands are resolved from the ledger
  (assist, 8.4), after its prerequisite goals.
- `out_of_scope`: nothing is registered and nothing is looked up.
"""
from dataclasses import dataclass, field

from indexer.contract.agent import CheckInput, CheckParameters, GoalType
from indexer.contract.enums import CheckType
from indexer.contract.search import ExactMatchCondition

STRICT_TYPES = frozenset({GoalType.ENUMERATION, GoalType.AGGREGATION, GoalType.ABSENCE_PROOF})
# Goals about whole documents (structure 4장 검색 단위: section summaries are the entry point of broad questions,
# the document card chooses among documents): the overview of the target documents is read first, by goal type
# (never by words of the question). It is context only; the evidence still comes from the source elements.
OVERVIEW_TYPES = frozenset({GoalType.SUMMARY, GoalType.COMPARISON, GoalType.VERSION_COMPARISON})


@dataclass
class PlannedGoal:
    """One goal of the validated goal analysis (`goal_analysis`), before ids are given."""
    ref: str
    parent: str | None
    goal_type: GoalType
    required: bool
    statement: str
    conditions: list[dict]
    depends_on: list[str]
    search_terms: list[str]
    expansion_terms: list[str] = field(default_factory=list)
    exact_terms: list[ExactMatchCondition] = field(default_factory=list)
    structured: bool = False  # the answer comes from a table or dataset
    calculation: str | None = None  # the operation of a calculation goal (6.8)
    inputs: list[dict] = field(default_factory=list)  # {from_goal (ref), output_field, input_field}
    ambiguity: dict | None = None  # {question, options: [{label, condition_kind}]}
    page_range: tuple[int, int] | None = None


def strictness(goal: PlannedGoal) -> str:
    return "strict" if goal.goal_type in STRICT_TYPES else "standard"


def checks_for(goal: PlannedGoal, inputs: list[CheckInput]) -> list[tuple[CheckType, CheckParameters]]:
    """The checks of the goal's requirement (registration order = `Check.sequence`)."""
    if goal.goal_type == GoalType.OUT_OF_SCOPE:
        return []
    terms = [term for term in goal.search_terms if term.strip()] or [goal.statement]
    exact_values = [value for condition in goal.exact_terms for value in condition.values]
    conditions = [f"pages={goal.page_range[0]}-{goal.page_range[1]}"] if goal.page_range else []
    search = CheckParameters(terms=terms, expansion_terms=goal.expansion_terms or None,
                             conditions=conditions or None, inputs=inputs or None)
    exact = CheckParameters(terms=exact_values, conditions=[c.model_dump_json(exclude_unset=True)
                                                            for c in goal.exact_terms] + conditions or None)
    checks: list[tuple[CheckType, CheckParameters]] = [(CheckType.SCOPE_RESOLUTION, CheckParameters())]
    if goal.calculation:
        checks.append((CheckType.CALCULATION, CheckParameters(conditions=[goal.calculation], inputs=inputs or None)))
        return checks
    if goal.goal_type in (GoalType.AGGREGATION, GoalType.ENUMERATION) and (goal.structured or not exact_values):
        checks.append((CheckType.TARGET_IDENTIFICATION, search))
        checks.append((CheckType.STRUCTURED_QUERY, CheckParameters(conditions=[goal.statement])))
        return checks
    if exact_values:
        checks.append((CheckType.EXACT_MATCH_SCAN, exact))
    if goal.goal_type in OVERVIEW_TYPES and not goal.page_range:
        checks.append((CheckType.OVERVIEW_READ, CheckParameters(terms=terms)))
    if goal.goal_type != GoalType.ENUMERATION:
        checks.append((CheckType.RANKED_SEARCH, search))
    return checks
