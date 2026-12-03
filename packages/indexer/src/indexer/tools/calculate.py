"""`calculate` (6.8): values come only from ledger evidence, stored `query` results of the same run and literals
of the question; the code computes in `Decimal` (1.6: `value × scale` once, percentages are ratios).

Operations: `add`/`sum` (all operands), `subtract` (first minus the rest), `difference` (|a − b|), `multiply`,
`divide` (first divided by the rest), `average`, `min`, `max`, `ratio` (a / b), `percent_change` ((b − a) / a,
a percent ratio), `round` (one operand, `rounding` required), `convert_unit` (one operand to `target_unit`).

Question constants (6.8 "질문에 직접 나온 상수"): a `question_literal` is a whole number token of the original
question or a confirmed explicit condition — same digits and sign, never part of a longer number (`26` is not in
`2026년`) — stated with the same unit: a literal with a unit word or `%` needs that unit right after the number, a
literal without one needs the number to stand without a unit (`2026` is not `2026년`). A given `Operand.value`
must equal the value taken from the source in meaning: amount (`value × scale`), unit and percent kind.

Units (implementation decision, plan A-03): only the same unit at another scale converts; there is no other
conversion table. Additive operations need one confirmed unit (`UNIT_MISMATCH` otherwise); an `unconfirmed` unit
or an unconfirmed formula value gives a result whose `unit_state` is `unconfirmed` with a warning, which is never
a confirmed result. Multiplication and division keep a unit only when it is determined (a dimensionless factor, or
the same unit divided out); otherwise the result unit is `unconfirmed`.
"""
import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation

from indexer.contract.enums import CheckType
from indexer.contract.query import TableQueryResult
from indexer.contract.tools import (
    CalculatedOperand,
    CalculateInput,
    CalculateOutput,
    EvidenceSource,
    Operand,
    QueryResultSource,
    ToolOutcome,
)
from indexer.contract.values import (
    EvidenceRef,
    Origin,
    Provenance,
    QualityStatus,
    TypedValue,
    ValueType,
    as_percent,
)
from indexer.tools.common import (
    NUMBER_TOKEN,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    derived_evidence,
    fail,
    performed,
)
from indexer.tools.query import UNCONFIRMED_RESULT_WARNINGS

NUMERIC = frozenset({ValueType.INTEGER, ValueType.DECIMAL, ValueType.PERCENT, ValueType.CURRENCY,
                     ValueType.DURATION})
ADDITIVE = frozenset({"add", "sum", "subtract", "difference", "average", "min", "max", "percent_change", "ratio"})
_LITERAL = re.compile(r"^\s*([-+]?\d[\d,]*(?:\.\d+)?)\s*(%|[^\d\s%][^\d]*)?\s*$")
_ROUNDING = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN, "down": ROUND_DOWN}


@dataclass(frozen=True)
class Number:
    amount: Decimal  # value × scale
    unit: str | None
    unit_state: str  # confirmed | unconfirmed | not_applicable
    percent: bool
    unconfirmed_formula: bool



def is_blank(value: TypedValue | None) -> bool:
    return (value is None or value.value_type == ValueType.EMPTY or value.value is None
            or (value.value_type == ValueType.TEXT and not str(value.value).strip()))

def _number(value: TypedValue) -> Number:
    value = as_percent(value)  # a number given with the unit % is a percent ratio (1.6)
    if value.value_type not in NUMERIC or is_blank(value) or isinstance(value.value, bool):
        raise fail("OPERAND_SOURCE_INVALID", "an operand is not a number")
    try:
        amount = Decimal(str(value.value)) * (value.scale or Decimal(1))
    except InvalidOperation as error:
        raise fail("OPERAND_SOURCE_INVALID", "an operand is not a number") from error
    state = value.unit_state or ("confirmed" if value.unit else "not_applicable")
    return Number(amount, value.unit, state, value.value_type == ValueType.PERCENT,
                  value.formula_value_state in ("cached", "not_calculated"))


def _same(given: TypedValue | None, found: TypedValue) -> bool:
    """The given value means the source value: the same amount, unit and percent kind (6.8)."""
    if given is None:
        return True
    if given.value_type in NUMERIC and found.value_type in NUMERIC:
        try:
            left, right = _number(given), _number(found)
        except ToolFailure:  # an unreadable given value does not match
            return False
        return left.amount == right.amount and left.unit == right.unit and left.percent == right.percent
    return given.value == found.value and given.raw == found.raw


def literal_value(text: str) -> TypedValue:
    """A number written in the question: `12.5%` is the ratio 0.125; a trailing word is its unit."""
    match = _LITERAL.match(text)
    if not match:
        raise fail("OPERAND_SOURCE_INVALID", "the question literal is not a number")
    number = Decimal(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").strip()
    if suffix == "%":
        return TypedValue(raw=text.strip(), value=number / 100, value_type=ValueType.PERCENT, unit="%",
                          unit_state="confirmed")
    if suffix:
        return TypedValue(raw=text.strip(), value=number, value_type=ValueType.DECIMAL, unit=suffix,
                          unit_state="confirmed")
    return TypedValue(raw=text.strip(), value=number, value_type=ValueType.DECIMAL, unit_state="not_applicable")


def _stated(literal: str, text: str) -> bool:
    """`literal` is a whole number token of `text` with the same sign and unit (see the module text)."""
    match = _LITERAL.match(literal)
    number = Decimal(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").strip()
    for token in NUMBER_TOKEN.finditer(text):
        try:
            if Decimal(token.group().replace(",", "")) != number:
                continue
        except InvalidOperation:
            continue
        after = text[token.end():]
        if after[:1].isdigit():  # a longer number the token pattern stopped inside
            continue
        if suffix and after.lstrip().startswith(suffix):
            return True
        if not suffix and not (after[:1].isalpha() or after[:1] == "%"):
            return True
    return False


def _from_query(scope: RunScope, source: QueryResultSource) -> tuple[TypedValue, EvidenceRef]:
    """The value of one cell of a query result of this run (`row`, column by name), with the result column's
    base unit when it is confirmed."""
    ref = source.query_result
    if ref.run_id != scope.run_id:
        raise fail("OPERAND_SOURCE_INVALID", "query results come from the same run")
    stored = scope.tool_result(ref.tool_call_id)
    evidence = scope.evidence_of_call(ref.tool_call_id)
    if not stored or stored.get("tool") != "query" or stored.get("outcome") not in ("ok", "empty") \
            or evidence is None:
        raise fail("OPERAND_SOURCE_INVALID", "the query result is not a valid result of this run")
    result = TableQueryResult.model_validate(stored["output"])
    if source.column is None:
        numeric = [index for index, column in enumerate(result.columns)
                   if not column.name.startswith("_") and column.value_type in NUMERIC]
        if len(numeric) != 1:
            raise fail("TOOL_INPUT_INVALID", "name the result column of the operand (`column`)")
        index = numeric[0]
    else:
        index = next((i for i, column in enumerate(result.columns) if column.name == source.column), None)
        if index is None:
            raise fail("OPERAND_SOURCE_INVALID", "the query result has no such column")
    if source.row >= len(result.rows):
        raise fail("OPERAND_SOURCE_INVALID", "the query result has no such row")
    value = result.rows[source.row][index]
    column = result.columns[index]
    if column.unit_state == "confirmed" and column.unit and value.value_type in NUMERIC:
        value = value.model_copy(update={"unit": column.unit, "unit_state": "confirmed"})
    elif value.value_type in NUMERIC and value.unit_state is None:
        value = value.model_copy(update={"unit_state": column.unit_state or "unconfirmed"})
    return value, evidence.evidence_ref


def resolve(scope: RunScope, operand: Operand) -> tuple[TypedValue, EvidenceRef | None]:
    source = operand.source
    if isinstance(source, EvidenceSource):
        item = scope.evidence(source.evidence_id)
        values = item.evidence_ref.values if item is not None else None
        index = source.value_index or 0
        if not values or index >= len(values):
            raise fail("OPERAND_SOURCE_INVALID", "the operand is not a value of a ledger evidence")
        found, ref = values[index], item.evidence_ref
    elif isinstance(source, QueryResultSource):
        found, ref = _from_query(scope, source)
    else:
        literal = source.question_literal
        found, ref = literal_value(literal), None
        if not any(_stated(literal, text) for text in (scope.question, *scope.explicit_values)):
            raise fail("OPERAND_SOURCE_INVALID", "the literal is not a number the question states")
    if not _same(operand.value, found):
        raise fail("OPERAND_SOURCE_INVALID", "the given value differs from its source")
    return found, ref


def _unit(numbers: list[Number], operation: str, warnings: list[str]) -> tuple[str | None, str]:
    states = {number.unit_state for number in numbers}
    if operation in ADDITIVE:
        if "unconfirmed" in states:
            warnings.append("unconfirmed_unit")
            return next((number.unit for number in numbers if number.unit), None), "unconfirmed"
        units = {number.unit for number in numbers}
        if len(units) > 1:
            raise fail("UNIT_MISMATCH", "operands carry different units")
        unit = units.pop()
        if operation == "ratio":
            return None, "not_applicable"
        if operation == "percent_change":
            return "%", "confirmed"
        return unit, "confirmed" if unit else "not_applicable"
    # multiply / divide
    if "unconfirmed" in states:
        warnings.append("unconfirmed_unit")
        return None, "unconfirmed"
    with_unit = [number for number in numbers if number.unit]
    if not with_unit:
        return None, "not_applicable"
    if len(with_unit) == 1 and (operation == "multiply" or numbers[0].unit):
        return with_unit[0].unit, "confirmed"
    if operation == "divide" and len(numbers) == 2 and numbers[0].unit == numbers[1].unit:
        return None, "not_applicable"
    warnings.append("unconfirmed_unit")
    return None, "unconfirmed"


def _compute(operation: str, amounts: list[Decimal]) -> Decimal:
    first = amounts[0]
    try:
        if operation in ("add", "sum"):
            return sum(amounts, Decimal(0))
        if operation == "subtract":
            return first - sum(amounts[1:], Decimal(0))
        if operation == "multiply":
            result = Decimal(1)
            for amount in amounts:
                result *= amount
            return result
        if operation == "divide":
            result = first
            for amount in amounts[1:]:
                result /= amount
            return result
        if operation == "average":
            return sum(amounts, Decimal(0)) / len(amounts)
        if operation == "min":
            return min(amounts)
        if operation == "max":
            return max(amounts)
        if operation == "difference":
            return abs(first - amounts[1])
        if operation == "ratio":
            return first / amounts[1]
        if operation == "percent_change":
            return (amounts[1] - first) / first
    except (DivisionByZero, InvalidOperation, ZeroDivisionError) as error:
        raise fail("TOOL_INPUT_INVALID", "the operation divides by zero") from error
    return first  # round, convert_unit


_ARITY = {"difference": 2, "ratio": 2, "percent_change": 2, "round": 1, "convert_unit": 1}


def run_calculate(scope: RunScope, tool_call_id: str, request: CalculateInput) -> ToolRun:
    operation = request.operation
    if operation in _ARITY and len(request.operands) != _ARITY[operation]:
        raise fail("TOOL_INPUT_INVALID", f"{operation} takes {_ARITY[operation]} operand(s)")
    if operation in ("subtract", "divide") and len(request.operands) < 2:
        raise fail("TOOL_INPUT_INVALID", f"{operation} takes at least two operands")
    if operation == "round" and request.rounding is None:
        raise fail("TOOL_INPUT_INVALID", "round needs rounding")
    if operation == "convert_unit" and request.target_unit is None:
        raise fail("TOOL_INPUT_INVALID", "convert_unit needs target_unit")
    resolved = [resolve(scope, operand) for operand in request.operands]
    numbers = [_number(value) for value, _ in resolved]
    warnings: list[str] = []
    if any(number.unconfirmed_formula for number in numbers):
        warnings.append("formula_not_calculated")
    # An operand taken from an unconfirmed query or calculation result leaves the result unconfirmed as well.
    for _, ref in resolved:
        if ref is not None and ref.kind in ("query_result", "calculation") and ref.tool_call_id:
            stored = scope.tool_result(ref.tool_call_id) or {}
            for warning in (stored.get("output") or {}).get("warnings") or ():
                if warning in UNCONFIRMED_RESULT_WARNINGS and warning not in warnings:
                    warnings.append(warning)
    if operation in ("round", "convert_unit"):
        unit, state = numbers[0].unit, numbers[0].unit_state
    else:
        unit, state = _unit(numbers, operation, warnings)
    amount = _compute(operation, [number.amount for number in numbers])
    # The result keeps the percent meaning whenever its unit is % (50 % × 2 = 100 %, 50 % ÷ 2 = 25 %, a sum of
    # percentages, a percent change); amounts of % are ratios like every percent value (1.6).
    percent = unit == "%"
    scale = None
    if request.target_unit is not None:
        if unit != request.target_unit.unit or state != "confirmed":
            raise fail("UNIT_MISMATCH", "only the same confirmed unit converts to another scale")
        if percent and request.target_unit.scale != 1:
            raise fail("UNIT_MISMATCH", "a percent result has no other scale")  # the structured query rule
        amount, scale = amount / request.target_unit.scale, request.target_unit.scale
    if request.rounding is not None:
        quantum = Decimal(1).scaleb(-request.rounding.digits)
        amount = amount.quantize(quantum, rounding=_ROUNDING[request.rounding.mode])
    result = TypedValue(raw=None, value=amount, value_type=ValueType.PERCENT if percent else ValueType.DECIMAL,
                        **({"unit": unit} if unit else {}), **({"scale": scale} if scale is not None else {}),
                        unit_state=state)
    warnings = list(dict.fromkeys(warnings))
    sources = [ref for _, ref in resolved if ref is not None]
    # The operands and the result as the amounts they mean (`TypedValue.amount_text`: `value × scale`, a percent
    # ratio as %), the same amounts the result is compared by.
    expression = (f"{operation}(" + ", ".join(value.amount_text() for value, _ in resolved)
                  + f") = {result.amount_text()}")
    quality = (QualityStatus.DEGRADED if any(ref.quality_status in (QualityStatus.DEGRADED,
                                                                      QualityStatus.UNPROCESSED) for ref in sources)
               else QualityStatus.ACCEPTED)
    evidence = derived_evidence(
        "calculation", run_id=scope.run_id, tool_call_id=tool_call_id, snapshot_id=scope.snapshot_id,
        inputs=sources, excerpt=expression, values=[result],
        provenance=sources[0].provenance if sources else Provenance(origin=Origin.SOURCE, confidence=None),
        quality_status=quality,
        source_locations=[location for ref in sources for location in ref.source_locations][:50])
    output = CalculateOutput(
        result=result, expression=expression,
        operands=[CalculatedOperand(source=operand.source, value=value,
                                    origin="question" if ref is None else "document")
                  for operand, (value, ref) in zip(request.operands, resolved, strict=True)],
        evidence=evidence, warnings=warnings)
    content = {"result": result.to_contract(), "unit": unit, "operation": operation,
               "operand_refs": [operand.source.to_contract() for operand in request.operands],
               "warnings": warnings}
    done = performed(CheckType.CALCULATION, conditions=[expression])
    return ToolRun(ToolOutcome.OK, done, output.to_contract(), [Item(evidence=evidence, content=content)])
