"""Value–unit–target bindings of cited evidence and of a claim (contract 9.4; structure 7.8; plan A-08 검증 범위와
방식: "숫자·날짜·단위·대상의 결합 대조 ... 코드로 하고", "숫자 일치나 인용 존재만으로 의미를 검증했다고 간주하지 않는다").

The cited evidence is read into statements, each a set of target words bound to quantities:

- element evidence: one statement per clause of its excerpt (sentences, lines, comma-separated parts; a comma
  between digits stays inside a number). The words before a clause's last quantity are its targets (Korean
  places the target before the value; the predicate after it is not a target). Typed values join the clause that
  writes them, otherwise a statement without targets;
- `query`/`calculate` results: the immutable tool result the executor rebuilds (`Item.content`, the same content
  as the `ModelView`), never only the bare `EvidenceRef.values`: one statement per group (its key), bucket (its
  label) and row (its text cells and column names), and one for the whole-result value or range, plus the
  excerpt. Filter values and the operation are shared targets of the result.

A quantity is a number with its unit after the scale word (`100만원` = 1,000,000 원); a unit is compared only
when both sides state one. A typed value gives exactly one comparison quantity, its actual amount (1.6: `value ×
scale`; a `percent` ratio 0.125 is 12.5 %), which replaces the display number written in its clause (a `100` cell
of a 천원 table is 100,000 원, never 100 원). For every quantity of a claim the code decides:

- no statement holds it → `unsupported` (also when it is held only under another unit);
- every statement holding it is bound by the claim to another target: the claim names a target word, or states
  another quantity, that belongs only to statements holding a different value of the same unit which the claim
  does not state → `unsupported` (A팀 100명·B팀 200명 vs "A팀 200명"; 매출 100억·영업이익 20억 vs "영업이익
  100억"; 2023년 900원·2024년 1,200원 vs "2024년 900원");
- the remaining statement shares no target word with the claim (a group, bucket, row or text clause whose
  target the claim does not name) → `unverifiable`: the code cannot settle the target, and no model
  entailment check is made here (plan 3장: measured decision);
- the claim's negation differs from every statement it rests on → `unverifiable` (a claim without
  quantities rests on the statements sharing a word with it).

Shared words never make a claim supported (`worded`): every word of the claim (quantities removed) must be a word
of the cited evidence or its stem — in the evidence's order for text, anywhere in a `query`/`calculate` result,
its plan and the requirement it was judged for — otherwise the predicate (검토 vs 승인, 신청 vs 완료, 계획 vs
시행, 감소 vs 증가) is not settled by code and the claim is `unverifiable`.
"""
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from indexer.agent.citation_text import strip_citations
from indexer.contract.answer import ClaimSupport
from indexer.contract.values import EvidenceRef, TypedValue, ValueType

_SCALES = {"천만": Decimal(10) ** 7, "백만": Decimal(10) ** 6, "천": Decimal(10) ** 3, "만": Decimal(10) ** 4,
           "억": Decimal(10) ** 8, "조": Decimal(10) ** 12}
_UNITS = ("%", "퍼센트", "개월", "원", "달러", "엔", "유로", "명", "인", "건", "개", "년", "월", "일", "시간", "분",
          "초", "회", "대", "곳", "배", "위", "점", "쪽", "페이지", "톤", "평", "세", "가지", "kg", "km")
_SAME_UNIT = {"퍼센트": "%", "인": "명", "페이지": "쪽"}
_QUANTITY = re.compile(
    r"(?<![0-9A-Za-z가-힣.,])(?P<number>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s?"
    r"(?P<scale>" + "|".join(_SCALES) + r")?(?P<unit>" + "|".join(map(re.escape, _UNITS)) + r")?")
_WORD = re.compile(r"[A-Za-z가-힣][A-Za-z가-힣0-9]*")
_PARTICLES = ("입니다", "이다", "에서", "으로", "에게", "까지", "부터", "은", "는", "이", "가", "을", "를", "의", "에",
              "로", "와", "과", "도", "만")
_NEGATION = re.compile(r"않|없|아니|못하|못 |불가")
_CLAUSE = re.compile(r"\n+|;|(?<!\d),|,(?!\d)|(?<=[.!?。])\s+")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
_COPULAS = frozenset({"이다", "입니다", "이며", "이고", "였다", "이었다", "이에요", "예요"})
DERIVED = frozenset({"query_result", "calculation"})


@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: str | None

    def same(self, other: "Quantity") -> bool:
        """The same amount; units are compared only when both are stated."""
        return self.value == other.value and (self.unit is None or other.unit is None or self.unit == other.unit)


@dataclass
class Statement:
    targets: frozenset[str]
    words: frozenset[str]
    quantities: list[Quantity] = field(default_factory=list)
    negated: bool = False
    needs_target: bool = True  # False for a whole-result value: its target is the plan the check confirmed

    def holds(self, quantity: Quantity) -> bool:
        return any(quantity.same(item) for item in self.quantities)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(",", "")).normalize()
    except InvalidOperation:
        return None


def sequence(text: str) -> list[str]:
    """The words of a text in order: quantities removed, one trailing particle stripped, copulas left out."""
    found = []
    for word in _WORD.findall(_QUANTITY.sub(" ", _fold(text))):
        for particle in _PARTICLES:
            if word.endswith(particle) and len(word) - len(particle) >= 2:
                word = word[:-len(particle)]
                break
        if len(word) >= 2 and word not in _COPULAS:
            found.append(word)
    return found


def words(text: str) -> frozenset[str]:
    return frozenset(sequence(text))


def quantities(text: str) -> list[tuple[Quantity, int]]:
    """Quantities written in a text with the position where each starts."""
    found = []
    for match in _QUANTITY.finditer(text):
        value = _decimal(match.group("number"))
        if value is None:
            continue
        if match.group("scale"):
            value = (value * _SCALES[match.group("scale")]).normalize()
        unit = match.group("unit")
        found.append((Quantity(value, _SAME_UNIT.get(unit, unit) if unit else None), match.start()))
    return found


def _typed(value: TypedValue, unit: str | None = None, scale: Decimal | None = None) -> list[Quantity]:
    """The one comparison quantity of a typed value (1.6): `value × scale` in its unit, a percent ratio as %."""
    if value.value_type in (ValueType.TEXT, ValueType.BOOLEAN, ValueType.EMPTY) or value.value is None:
        return []
    number = _decimal(str(value.value))
    if number is None:
        return []
    if value.value_type == ValueType.PERCENT:
        return [Quantity((number * 100).normalize(), "%")]
    return [Quantity((number * (value.scale or scale or 1)).normalize(), value.unit or unit)]


def _clause(text: str) -> Statement:
    found = quantities(text)
    head = text[:found[-1][1]] if found else text
    return Statement(targets=words(head), words=words(text), quantities=[item for item, _ in found],
                     negated=bool(_NEGATION.search(text)))


def text_statements(text: str, values: Iterable[TypedValue] = ()) -> list[Statement]:
    clauses = [part for part in _CLAUSE.split(text or "") if part and part.strip()]
    statements = [_clause(part) for part in clauses]
    loose: list[Quantity] = []
    for value in values:
        typed = _typed(value)
        written = [statement for statement, part in zip(statements, clauses, strict=True)
                   if any(str(raw) in part for raw in (value.raw, value.value) if raw is not None)]
        if not written:
            loose.extend(typed)
            continue
        display = _decimal(value.raw.rstrip("%")) if value.raw else None
        held = written[0].quantities
        if display is not None and typed and not any(item.value == display for item in typed):
            # the clause shows the display number; its amount is the typed value's (scale, percent ratio)
            held[:] = [item for item in held if item.value != display]
        held.extend(typed)
    if loose:
        statements.append(Statement(targets=frozenset(), words=frozenset(), quantities=loose))
    return statements


def label(value: Any) -> str:
    """The text of a typed value (its raw text first) or of a plain value."""
    if isinstance(value, dict):
        raw = value.get("raw")
        return str(raw if raw is not None else value.get("value") if value.get("value") is not None else "")
    return "" if value is None else str(value)


def result_statements(content: dict[str, Any]) -> list[Statement]:
    """Statements of a `query`/`calculate` result's content (`Item.content`)."""
    unit_data = content.get("unit")
    unit = unit_data.get("unit") if isinstance(unit_data, dict) else unit_data
    scale = _decimal(str(unit_data["scale"])) if isinstance(unit_data, dict) and unit_data.get("scale") else None
    shared = set(words(str(content.get("operation") or "")))
    for rule in content.get("filters") or ():
        shared |= words(label(rule.get("value")))
    shared_words = frozenset(shared)

    def typed(data) -> list[Quantity]:
        try:
            return _typed(TypedValue.model_validate(data), unit, scale) if isinstance(data, dict) else []
        except ValueError:
            return []

    found: list[Statement] = []
    whole = [*typed(content.get("value")), *typed(content.get("result"))]
    for key in ("min", "max"):
        whole += typed((content.get("range") or {}).get(key))
    if whole:
        found.append(Statement(targets=shared_words, words=shared_words, quantities=whole, needs_target=False))
    for group in content.get("groups") or ():
        name = label(group.get("key"))
        found.append(Statement(targets=shared_words | words(name), words=shared_words | words(name),
                               quantities=[*typed(group.get("value")), *(item for item, _ in quantities(name)),
                                           Quantity(Decimal(int(group.get("row_count") or 0)), None)]))
    for bucket in content.get("buckets") or ():
        name = label(bucket.get("value"))
        found.append(Statement(targets=shared_words | words(name), words=shared_words | words(name),
                               quantities=[*(item for item, _ in quantities(name)),
                                           Quantity(Decimal(int(bucket.get("count") or 0)), None)]))
    for row in content.get("rows") or ():
        cells = {str(key): "" if value is None else str(value) for key, value in row.items() if key != "source_row"}
        text = " ".join(f"{key} {value}" for key, value in cells.items())
        found.append(Statement(targets=shared_words | words(text), words=shared_words | words(text),
                               quantities=[item for value in cells.values() for item, _ in quantities(value)]))
    return found


def evidence_statements(ref: EvidenceRef, content: dict[str, Any] | None) -> list[Statement]:
    found = text_statements(ref.excerpt or "", () if content else ref.values or ())
    if ref.kind in ("query_result", "calculation"):
        for statement in found:
            statement.needs_target = False  # the excerpt states the whole result of the confirmed plan
        if content:
            found += result_statements(content)
        elif ref.values:
            found.append(Statement(targets=frozenset(), words=frozenset(),
                                   quantities=[item for value in ref.values for item in _typed(value)],
                                   needs_target=False))
    return found


@dataclass
class Binding:
    support: ClaimSupport | None  # None: bound as far as code can tell
    reason: str = ""


def _mentioned(claim: str, statements: list[Statement]) -> set[str]:
    return {word for statement in statements for word in statement.targets if word in claim}


def bind(text: str, statements: list[Statement]) -> Binding:
    """Bind the claim's quantities, targets and negation to the cited statements (rules in the module doc)."""
    cleaned = _LIST_MARKER.sub("", strip_citations(text))
    claim = _fold(cleaned)
    stated = [item for item, _ in quantities(cleaned)]
    negated = bool(_NEGATION.search(cleaned))
    claim_words = words(cleaned)
    mentioned = _mentioned(claim, statements)
    resting: list[Statement] = []
    for quantity in stated:
        holders = [statement for statement in statements if statement.holds(quantity)]
        if not holders:
            other_unit = any(item.value == quantity.value for statement in statements
                             for item in statement.quantities)
            return Binding(ClaimSupport.UNSUPPORTED, "a stated value is held under another unit" if other_unit
                           else "a stated number is not a value of the cited evidence")
        bound = [statement for statement in holders
                 if not _elsewhere(statement, quantity, stated, mentioned, statements)]
        if not bound:
            return Binding(ClaimSupport.UNSUPPORTED, "a stated value belongs to another target in the evidence")
        targeted = [statement for statement in bound if not statement.needs_target
                    or not claim_words or statement.targets & mentioned]
        if not targeted:
            return Binding(ClaimSupport.UNVERIFIABLE, "the target of a stated value is not confirmed by code")
        resting += targeted
    if not stated:
        resting = [statement for statement in statements if statement.words & claim_words
                   or any(word in claim for word in statement.words)]
        if claim_words and not resting:
            return Binding(ClaimSupport.UNVERIFIABLE, "the claim shares no target with the cited evidence")
    if resting and all(statement.negated != negated for statement in resting):
        return Binding(ClaimSupport.UNVERIFIABLE, "the negation of the claim differs from the cited evidence")
    return Binding(None)


def worded(text: str, evidence: list[tuple[EvidenceRef, dict[str, Any] | None]], context: Iterable[str] = ()) -> bool:
    """Every word of the claim is a word of the cited evidence or its stem (module doc). Text evidence is read in
    order (a role swap or another predicate fails); a derived result also lends the words of its content and of
    `context` (the statements of the requirement and goal it was judged for, which name the plan's target)."""
    claim = sequence(_LIST_MARKER.sub("", strip_citations(text)))
    ordered: list[str] = []
    loose: set[str] = set()
    for ref, content in evidence:
        if ref.kind in DERIVED:
            loose |= set(sequence(ref.excerpt or ""))
            for statement in result_statements(content or {}):
                loose |= statement.words
            for item in context:
                loose |= set(sequence(item))
        else:
            ordered += sequence(ref.excerpt or "")
    position = 0
    for word in claim:
        if any(item.startswith(word) for item in loose):
            continue
        found = next((index for index in range(position, len(ordered)) if ordered[index].startswith(word)), None)
        if found is None:
            return False
        position = found + 1
    return True


def _elsewhere(holder: Statement, quantity: Quantity, stated: list[Quantity], mentioned: set[str],
               statements: list[Statement]) -> bool:
    """The claim attaches the quantity `holder` holds to a target — a target word it names or another quantity it
    states — that belongs only to statements holding another value of the same unit."""
    owner_sets = [[item for item in statements if word in item.targets] for word in mentioned - holder.targets]
    owner_sets += [[item for item in statements if item.holds(other)] for other in stated
                   if other is not quantity and not holder.holds(other)]
    return any(owners and all(_other_value(owner, quantity, stated) for owner in owners) for owners in owner_sets)


def _other_value(owner: Statement, quantity: Quantity, stated: list[Quantity]) -> bool:
    """`owner` does not hold the quantity but holds a value of its unit that the claim does not state."""
    if owner.holds(quantity):
        return False
    return any(item.unit == quantity.unit and not any(item.same(claimed) for claimed in stated)
               for item in owner.quantities)
