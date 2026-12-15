"""Value–unit–target bindings of cited evidence and of a claim (contract 9.4; structure 7.8; plan A-08 검증 범위와
방식: "숫자·날짜·단위·대상의 결합 대조 ... 코드로 하고", "숫자 일치나 인용 존재만으로 의미를 검증했다고 간주하지 않는다").

The cited evidence is read into statements, each a set of target words bound to quantities:

- element evidence: one statement per clause of its excerpt (sentences, lines, comma-separated parts; a comma
  between digits stays inside a number). The words before a clause's last quantity are its targets (Korean
  places the target before the value; the predicate after it is not a target). Typed values join the clause that
  writes them, otherwise a statement without targets;
- `query`/`calculate` results: the immutable tool result the executor rebuilds (`Item.content`, the same content
  as the `ModelView`), never only the bare `EvidenceRef.values`: one statement per group (its key), bucket (its
  label) and row (its text cells and column names), and one for the whole-result value or range. The excerpt
  is a summary generated from that result and is never read as a number source of its own. Filter values and
  the operation are shared targets of the result. The numbers of its filters are conditions, kept apart from
  its values: a claim may state them as what the result was asked for (`2025년 계약 건수는 30건`), but a claim
  whose only numbers are conditions states a condition as the result (`계약 건수는 2025건`) → `unsupported`.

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

Shared words decide nothing: a claim that passes these checks is confirmed by code only when it restates
complete sentences of a cited element's text (`restates`; a part of a sentence — a condition, a reported claim —
is not one); any other wording is a question of meaning for the model's entailment judgment
(`agent.answer`, plan A-08), or stays `unverifiable`.
"""
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from indexer.contract.answer import ClaimSupport
from indexer.contract.values import EvidenceRef, TypedValue
from indexer.search.service import EXCERPT_CHARS as SEARCH_EXCERPT
from indexer.tools.common import EXCERPT_CHARS as TOOL_EXCERPT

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
    condition: bool = False  # the values of a query's filters: what the result was asked for, not its values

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
    """The one comparison quantity of a typed value: its actual amount (`TypedValue.amount`, 1.6)."""
    found = value.amount(unit, scale)
    return [Quantity(*found)] if found is not None else []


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
    """Statements of a `query`/`calculate` result's content (`Item.content`): a calculation's value, a query's row
    count and each returned row (its text cells and column names as targets, its numbers — amounts in a confirmed
    unit as the view states them — as quantities). A single returned row also states its numbers without a
    target: it is the whole answer of the query."""
    shared_words = frozenset(words(str(content.get("interpretation") or "")))

    def typed(data) -> list[Quantity]:
        try:
            return _typed(TypedValue.model_validate(data)) if isinstance(data, dict) else []
        except ValueError:
            return []

    found: list[Statement] = []
    conditions = [item for text in content.get("conditions") or () for item, _ in quantities(str(text))]
    if conditions:  # what the query was asked about: stated in a claim, never bound as a result value
        found.append(Statement(targets=shared_words, words=shared_words, quantities=conditions, needs_target=False,
                               condition=True))
    whole = typed(content.get("result"))
    if isinstance(content.get("row_count"), int):  # the result's own row count, stated with no unit
        whole.append(Quantity(Decimal(content["row_count"]), None))
    if whole:
        found.append(Statement(targets=shared_words, words=shared_words, quantities=whole, needs_target=False))
    names = [str(column.get("name") or "") for column in content.get("columns") or () if isinstance(column, dict)]
    rows = [row for row in content.get("rows") or () if isinstance(row, list)]
    for row in rows:
        cells = [(name, "" if value is None else str(value)) for name, value in zip(names, row, strict=False)
                 if not name.startswith("_")]
        text = " ".join(f"{name} {value}" for name, value in cells)
        numbers = [item for _, value in cells for item, _ in quantities(value)]
        found.append(Statement(targets=shared_words | words(text), words=shared_words | words(text),
                               quantities=numbers))
        if len(rows) == 1 and numbers:
            found.append(Statement(targets=shared_words, words=shared_words, quantities=numbers,
                                   needs_target=False))
    return found


def evidence_statements(ref: EvidenceRef, content: dict[str, Any] | None) -> list[Statement]:
    """Element evidence is read from its excerpt (the source text) and typed values. A derived result is read
    only from its immutable result (`content`, else its typed values): its excerpt is a summary generated from
    that result, never a number source of its own. A `check_result` states no values."""
    if ref.kind == "element":
        return text_statements(ref.excerpt or "", ref.values or ())
    if ref.kind not in ("query_result", "calculation"):
        return []
    if content:
        return result_statements(content)
    typed = [item for value in ref.values or () for item in _typed(value)]
    return [Statement(targets=frozenset(), words=frozenset(), quantities=typed, needs_target=False)] if typed else []


@dataclass
class Binding:
    support: ClaimSupport | None  # None: bound as far as code can tell
    reason: str = ""


def _mentioned(claim: str, statements: list[Statement]) -> set[str]:
    return {word for statement in statements for word in statement.targets if word in claim}


def bind(text: str, statements: list[Statement]) -> Binding:
    """Bind the claim's quantities, targets and negation to the cited statements (rules in the module doc)."""
    cleaned = _LIST_MARKER.sub("", text)
    claim = _fold(cleaned)
    stated = [item for item, _ in quantities(cleaned)]
    negated = bool(_NEGATION.search(cleaned))
    claim_words = words(cleaned)
    mentioned = _mentioned(claim, statements)
    resting: list[Statement] = []
    values = [statement for statement in statements if not statement.condition]
    conditions = [statement for statement in statements if statement.condition]
    as_condition = [quantity for quantity in stated if not any(statement.holds(quantity) for statement in values)
                    and any(statement.holds(quantity) for statement in conditions)]
    if as_condition and len(as_condition) == len(stated):
        return Binding(ClaimSupport.UNSUPPORTED, "a condition of the query is stated as its result value")
    stated = [quantity for quantity in stated if not any(quantity is item for item in as_condition)]
    for quantity in stated:  # a condition the result was asked for (`2025년 계약 건수`) is not bound to it
        holders = [statement for statement in values if statement.holds(quantity)]
        if not holders:
            other_unit = any(item.value == quantity.value for statement in statements
                             for item in statement.quantities)
            return Binding(ClaimSupport.UNSUPPORTED, "a stated value is held under another unit" if other_unit
                           else "a stated number is not a value of the cited evidence")
        bound = [statement for statement in holders
                 if not _elsewhere(statement, quantity, stated, mentioned, values)]
        if not bound:
            return Binding(ClaimSupport.UNSUPPORTED, "a stated value belongs to another target in the evidence")
        targeted = [statement for statement in bound if not statement.needs_target
                    or not claim_words or statement.targets & mentioned]
        if not targeted:
            return Binding(ClaimSupport.UNVERIFIABLE, "the target of a stated value is not confirmed by code")
        resting += targeted
    if not stated and not as_condition:
        resting = [statement for statement in statements if statement.words & claim_words
                   or any(word in claim for word in statement.words)]
        if claim_words and not resting:
            return Binding(ClaimSupport.UNVERIFIABLE, "the claim shares no target with the cited evidence")
    if resting and all(statement.negated != negated for statement in resting):
        return Binding(ClaimSupport.UNVERIFIABLE, "the negation of the claim differs from the cited evidence")
    return Binding(None)


def restates(text: str, refs: list[EvidenceRef]) -> bool:
    """Code confirms the claim's meaning without a judgment only when it restates complete source fact units:
    every sentence of the claim is a whole sentence of a cited element's own text (case, width and spacing
    aside). A part of a sentence — the condition of `...됐다면 ...한다`, the reported content of `...됐다는 주장이
    제기됐다` — is not a fact unit; neither is a cut-off end of an excerpt, the text of a cited range (it may
    start inside a sentence) or a generated summary of a derived result. Anything else that passed the value
    checks is a meaning question for the model."""
    claim = _sentences(_LIST_MARKER.sub("", text), whole=True)
    if not claim:
        return False
    units = {unit for ref in refs if ref.kind == "element" and ref.element_ref is not None
             and ref.element_ref.range is None for unit in _sentences(ref.excerpt or "")}
    return all(sentence in units for sentence in claim)


def _lines(text: str) -> list[str]:
    return [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]


def _whole_lines(ref: EvidenceRef) -> list[str]:
    """The lines of an element's excerpt that are whole lines of the element: the excerpt is the element's text cut at a
    length (its last line may be cut off unless it is shorter than any cut) and the text of a cited range may start and
    end inside a line. An excerpt of no known element is trusted for no line."""
    if ref.kind != "element" or ref.element_ref is None:
        return []
    text = ref.excerpt or ""
    lines = _lines(text)
    if ref.element_ref.range is not None:
        return lines[1:-1]
    return lines if len(text) < _CUT else lines[:-1]


def holds_code_block(code: str, refs: list[EvidenceRef]) -> bool:
    """Code means what it is written as. A block is confirmed by code only when its lines are whole lines of a cited
    element, one after the other (indentation and case count; line ends and the spaces at a line's end do not). A part
    of a line is a different statement (`active = True` in `inactive = True`), and what is less than that is a question
    of meaning for the model."""
    wanted = _lines(code)
    for ref in refs:
        have = _whole_lines(ref)
        if any(have[start:start + len(wanted)] == wanted for start in range(len(have) - len(wanted) + 1)):
            return True
    return False


def holds_code_span(span: str, refs: list[EvidenceRef]) -> bool:
    """A code span is confirmed by code only when the element writes it as code itself (between backticks) or has it as
    a whole line: the plain text of an element does not show where code starts and ends."""
    for ref in refs:
        if ref.kind == "element" and (f"`{span}`" in (ref.excerpt or "") or span in _whole_lines(ref)):
            return True
    return False


def _plain(text: str) -> str:
    return re.sub(r"\s+", "", _fold(text)).rstrip(".。!?")


_SENTENCE = re.compile(r"(?<=[.!?。])\s+")
_CUT = min(SEARCH_EXCERPT, TOOL_EXCERPT)  # element excerpts are the element text cut at one of these lengths
_ENDED = re.compile(r"[.!?。]$")


def _sentences(text: str, whole: bool = False) -> list[str]:
    """The complete sentences of a text, plain. In source text a sentence ends at a sentence mark (a line break
    may wrap a sentence, so it ends none); the last piece without one counts only when the text is whole — the
    claim's own text, or an excerpt shorter than any excerpt cut (`_CUT`: it is the element's whole text, such as
    a cell or a heading); otherwise it may be cut off."""
    pieces = _SENTENCE.split(text.strip())
    if pieces and not (whole or len(text) < _CUT or _ENDED.search(pieces[-1])):
        pieces = pieces[:-1]
    return [plain for plain in (_plain(piece) for piece in pieces) if plain]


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
