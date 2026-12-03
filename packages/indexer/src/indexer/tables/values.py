"""The value grammar of table cells (design §5).

A cell of a format without types (DOCX, PPTX, HWP, parser HTML, Markdown) is text; `parse_text` reads a number,
percent, date, boolean or missing value from it. A cell with a source type (XLSX) is read by `from_source`, which
keeps Excel's 15 significant digits. Units written in the cell (`1,200원`, `35명`) are returned with the value;
the value itself is never multiplied by a unit scale (contract 1.6).
"""
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

Kind = Literal["number", "percent", "date", "datetime", "time", "boolean", "text", "empty", "error"]

MISSING_TOKENS = frozenset({
    "", "-", "–", "—", "―", "n/a", "na", "n.a.", "해당없음", "해당 없음", "없음", "*", ".", "…",
})
# unit words a number may carry, with (base unit, scale); the scale is not applied to stored values
UNITS: dict[str, tuple[str, Decimal]] = {
    "원": ("원", Decimal(1)), "천원": ("원", Decimal(1000)), "만원": ("원", Decimal(10_000)),
    "백만원": ("원", Decimal(1_000_000)), "천만원": ("원", Decimal(10_000_000)), "억원": ("원", Decimal(100_000_000)),
    "조원": ("원", Decimal(10) ** 12),
    "달러": ("달러", Decimal(1)), "천달러": ("달러", Decimal(1000)), "백만달러": ("달러", Decimal(1_000_000)),
    "명": ("명", Decimal(1)), "천명": ("명", Decimal(1000)), "만명": ("명", Decimal(10_000)),
    "건": ("건", Decimal(1)), "천건": ("건", Decimal(1000)), "개": ("개", Decimal(1)), "개소": ("개소", Decimal(1)),
    "회": ("회", Decimal(1)), "대": ("대", Decimal(1)), "가구": ("가구", Decimal(1)), "세대": ("세대", Decimal(1)),
    "kg": ("kg", Decimal(1)), "g": ("g", Decimal(1)), "t": ("t", Decimal(1)), "톤": ("t", Decimal(1)),
    "m": ("m", Decimal(1)), "km": ("km", Decimal(1)), "㎡": ("㎡", Decimal(1)), "m2": ("㎡", Decimal(1)),
    "ha": ("ha", Decimal(1)), "시간": ("시간", Decimal(1)), "일": ("일", Decimal(1)), "개월": ("개월", Decimal(1)),
    "년": ("년", Decimal(1)), "%": ("%", Decimal(1)), "%p": ("%p", Decimal(1)), "점": ("점", Decimal(1)),
    "학점": ("학점", Decimal(1)), "배": ("배", Decimal(1)),
}
_CURRENCY_PREFIX = {"₩": "원", "￦": "원", "$": "달러", "US$": "달러"}
_FOOTNOTE = re.compile(r"(?:\s*(?:\*+|†+|‡+|주\s*\d+\)|\d\)))$")
_NUMBER = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)?(?:\.\d+)?$")
_UNIT_SUFFIX = re.compile(r"^(?P<number>[0-9.,]+)\s*(?P<unit>[^\d\s.,][^\d]{0,4})$")
_DATE_FORMS = (
    re.compile(r"^(?P<y>\d{4})[-./](?P<m>\d{1,2})[-./](?P<d>\d{1,2})\.?$"),
    re.compile(r"^(?P<y>\d{4})\s*년\s*(?P<m>\d{1,2})\s*월\s*(?P<d>\d{1,2})\s*일$"),
)
_BOOLEAN = {"true": True, "false": False, "예": True, "아니오": False, "y": True, "n": False}
SIGNIFICANT_DIGITS = 15  # Excel keeps 15 significant digits of a double


@dataclass(frozen=True)
class Parsed:
    kind: Kind
    value: Decimal | date | datetime | time | bool | str | None = None
    places: int = 0                  # digits after the decimal point as written (numbers and percents)
    unit: str | None = None          # base unit written in the cell (`원` of `천원`)
    scale: Decimal | None = None     # its multiplier (1000 for `천원`); not applied to `value`
    note: str | None = None          # a footnote mark taken off the value

    @property
    def is_number(self) -> bool:
        return self.kind in ("number", "percent")


EMPTY = Parsed("empty")


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").replace("−", "-").strip()


def is_missing(text: str) -> bool:
    return normalize(text).casefold() in MISSING_TOKENS


def parse_text(text: str | None) -> Parsed:
    """Read a value from the text of a cell. Text that is not a value is `text` with the text as written."""
    if text is None:
        return EMPTY
    clean = normalize(text)
    if clean.casefold() in MISSING_TOKENS:
        return EMPTY
    note = None
    footnote = _FOOTNOTE.search(clean)
    paired = clean.endswith(")") and clean.count("(") >= clean.count(")")  # `(1,234)` is a negative, not a note
    if footnote and footnote.start() > 0 and clean[footnote.start() - 1].isdigit() and not paired:
        note, clean = footnote.group(0).strip(), clean[:footnote.start()].rstrip()
    number = _number(clean)
    if number is not None:
        return Parsed(number[0], number[1], number[2], number[3], number[4], note)
    for form in _DATE_FORMS:
        match = form.match(clean)
        if match:
            try:
                return Parsed("date", date(int(match["y"]), int(match["m"]), int(match["d"])), note=note)
            except ValueError:
                break
    if clean.casefold() in _BOOLEAN:
        return Parsed("boolean", _BOOLEAN[clean.casefold()])
    return Parsed("text", text.strip())


def _number(text: str) -> tuple[Kind, Decimal, int, str | None, Decimal | None] | None:
    negative = False
    body = text.replace(" ", "")
    if body.startswith("(") and body.endswith(")"):
        negative, body = True, body[1:-1]
    if body[:1] in {"△", "▽", "-"}:
        negative, body = True, body[1:]
    elif body[:1] in {"▲", "+"}:
        body = body[1:]
    unit = None
    for prefix, currency in _CURRENCY_PREFIX.items():
        if body.startswith(prefix):
            unit, body = currency, body[len(prefix):]
            break
    if body[:1] == "-" and not negative:
        negative, body = True, body[1:]
    percent = body.endswith("%") and not body.endswith("%p")
    if percent:
        body = body[:-1]
    scale = None
    if not percent and unit is None and not _NUMBER.match(body):
        match = _UNIT_SUFFIX.match(body)
        if not match or match["unit"] not in UNITS:
            return None
        body, (unit, scale) = match["number"], UNITS[match["unit"]]
        if unit == "%":
            percent, unit, scale = True, None, None
        elif scale == 1:
            scale = None
    if not body or not _NUMBER.match(body) or body == ".":
        return None
    try:
        value = Decimal(body.replace(",", ""))
    except InvalidOperation:
        return None
    places = len(body.split(".", 1)[1]) if "." in body else 0
    if negative:
        value = -value
    if percent:
        return "percent", value / 100, places + 2, None, None
    return "number", value, places, unit, scale


def excel_decimal(value: float) -> tuple[Decimal, int]:
    """A number of a typed source cell as a decimal of at most 15 significant digits, and its places."""
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer() and abs(value) < 1e15):
        number = Decimal(int(value))
    else:
        number = Decimal(f"{value:.{SIGNIFICANT_DIGITS}g}")
    number = number.normalize() if number != number.to_integral_value() else number.quantize(Decimal(1))
    exponent = number.as_tuple().exponent
    return number, max(0, -exponent) if isinstance(exponent, int) else 0


def from_source(kind: str | None, value: Any, *, percent: bool = False) -> Parsed:
    """A value a typed source gives (XLSX `value_type` and value; formulas pass their cached result)."""
    if kind in (None, "null") or value is None:
        return EMPTY
    if kind == "error":
        return Parsed("error", str(value))
    if kind == "boolean":
        return Parsed("boolean", bool(value))
    if kind in ("integer", "number", "duration"):
        try:
            number, places = excel_decimal(value) if isinstance(value, (int, float)) else (Decimal(str(value)), 0)
        except (InvalidOperation, ValueError):
            return Parsed("text", str(value))
        if percent:
            return Parsed("percent", number, places)
        return Parsed("number", number, places)
    if kind in ("date", "datetime", "time"):
        try:
            parsed = {"date": date, "datetime": datetime, "time": time}[kind].fromisoformat(str(value))
        except ValueError:
            return Parsed("text", str(value))
        return Parsed(kind, parsed)
    if kind == "string":
        return parse_text(str(value)) if is_missing(str(value)) else Parsed("text", str(value).strip())
    return Parsed("text", str(value))
