"""The case file of the retrieval evaluation: `cases.json`, a list of cases with annotated evidence.

```json
[{"id": "table-001", "group": "table", "query": "2026년 설비비는 얼마인가요?",
  "evidence": [{"document_id": "…", "page": 5, "row": 2, "column": 4, "contains_line": ["설비비", "15.25"]}]}]
```

An evidence names a document and one location kind: `page` (PDF and other paged documents), `sheet` with an
optional `a1_range` (XLSX), `a1_range` alone (a CSV or TSV file: the rows and
columns of the file, as A1 ranges count), `slide` (PPTX) or `section` with an optional `paragraph` (HWP). Every number is
counted from 1, as people count; the document model's own coordinates (a table's cells, an HWP paragraph path)
start at 0 and are converted where they are compared (`location`). `row` and `column` pick a cell of the table
the evidence lies in (the cell where it starts); `contains_line` lists what must be on the same line (of the
provided excerpt) or in the same cell. The format of the former `scripts/evaluate.py` is read unchanged.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl.utils.cell import range_boundaries

_LOCATION_KEYS = ("page", "sheet", "slide", "section")
_KNOWN_KEYS = {"document_id", "page", "sheet", "a1_range", "slide", "section", "paragraph", "row", "column",
               "contains_line"}


class CaseError(ValueError):
    """The case file does not describe an evaluation (never a value of the documents)."""


@dataclass(frozen=True)
class Evidence:
    document_id: str
    page: int | None = None
    sheet: str | None = None
    a1_range: str | None = None
    slide: int | None = None
    section: int | None = None
    paragraph: int | None = None
    row: int | None = None
    column: int | None = None
    contains_line: tuple[str, ...] = ()

    def key(self) -> str:
        """Two evidences that say the same are one (a case's expected evidence is a set)."""
        return json.dumps(self.__dict__, sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True)
class Case:
    case_id: str
    query: str
    group: str
    evidence: tuple[Evidence, ...]


def _positive(value: Any, name: str, where: str) -> int:
    if type(value) is not int or value < 1:
        raise CaseError(f"{where}: {name} is a whole number from 1")
    return value


def parse_evidence(raw: Any, where: str) -> Evidence:
    if not isinstance(raw, dict):
        raise CaseError(f"{where}: an evidence is an object")
    unknown = set(raw) - _KNOWN_KEYS
    if unknown:
        raise CaseError(f"{where}: unknown evidence fields {sorted(unknown)}")
    document_id = raw.get("document_id")
    if not isinstance(document_id, str) or not document_id:
        raise CaseError(f"{where}: document_id is required")
    kinds = [key for key in _LOCATION_KEYS if raw.get(key) is not None]
    file_range = not kinds and raw.get("a1_range") is not None  # a CSV/TSV file: rows and columns of the file
    if len(kinds) != 1 and not file_range:
        raise CaseError(f"{where}: name exactly one of page, sheet, slide or section (or only an a1_range "
                        "for a CSV or TSV file)")
    kind = kinds[0] if kinds else "file"
    fields: dict[str, Any] = {"document_id": document_id}
    if kind == "sheet":
        if not isinstance(raw["sheet"], str) or not raw["sheet"]:
            raise CaseError(f"{where}: sheet is the sheet's name")
        fields["sheet"] = raw["sheet"]
    elif kind != "file":
        fields[kind] = _positive(raw[kind], kind, where)
    if raw.get("a1_range") is not None:
        if kind not in ("sheet", "file"):
            raise CaseError(f"{where}: a1_range goes with sheet")
        fields["a1_range"] = parse_a1(raw["a1_range"], where)
    if raw.get("paragraph") is not None:
        if kind != "section":
            raise CaseError(f"{where}: paragraph goes with section")
        fields["paragraph"] = _positive(raw["paragraph"], "paragraph", where)
    for name in ("row", "column"):
        if raw.get(name) is not None:
            fields[name] = _positive(raw[name], name, where)
    lines = raw.get("contains_line", [])
    if not isinstance(lines, list) or not all(isinstance(item, str) and item.strip() for item in lines):
        raise CaseError(f"{where}: contains_line is a list of non-empty strings")
    fields["contains_line"] = tuple(lines)
    return Evidence(**fields)


def parse_a1(value: Any, where: str = "a1_range") -> str:
    """A cell (`B3`) or a range (`A1:E7`), upper-cased; `range_boundaries` rejects anything else."""
    if not isinstance(value, str):
        raise CaseError(f"{where}: a1_range is a cell or a range such as B3 or A1:E7")
    text = value.strip().upper()
    try:
        columns_and_rows = range_boundaries(text)
    except ValueError as error:
        raise CaseError(f"{where}: a1_range is a cell or a range such as B3 or A1:E7") from error
    if not re.fullmatch(r"[A-Z]{1,3}[0-9]+(:[A-Z]{1,3}[0-9]+)?", text) or None in columns_and_rows:
        raise CaseError(f"{where}: a1_range is a cell or a range such as B3 or A1:E7")
    return text


def parse_cases(data: Any) -> list[Case]:
    if not isinstance(data, list) or not data:
        raise CaseError("the case file is a non-empty list of cases")
    cases, seen = [], set()
    for index, raw in enumerate(data, 1):
        where = f"case {index}"
        if not isinstance(raw, dict):
            raise CaseError(f"{where}: a case is an object")
        case_id, query = raw.get("id"), raw.get("query")
        if not isinstance(case_id, str) or not case_id:
            raise CaseError(f"{where}: id is required")
        where = f"case {case_id}"
        if case_id in seen:
            raise CaseError(f"{where}: the id is used twice")
        seen.add(case_id)
        if not isinstance(query, str) or not query.strip():
            raise CaseError(f"{where}: query is required")
        group = raw.get("group", "general")
        if not isinstance(group, str) or not group:
            raise CaseError(f"{where}: group is a non-empty string")
        evidence = raw.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise CaseError(f"{where}: every case names at least one annotated evidence")
        unique = {item.key(): item for item in (parse_evidence(entry, where) for entry in evidence)}
        cases.append(Case(case_id, query, group, tuple(unique.values())))
    return cases


def load_cases(path: Path) -> list[Case]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CaseError(f"the case file cannot be read as JSON: {path}") from error
    return parse_cases(data)


def a1_bounds(value: str) -> tuple[int, int, int, int]:
    """(first column, first row, last column, last row) of a cell or a range."""
    return range_boundaries(value)


def has_cell(evidence: Evidence) -> bool:
    return evidence.row is not None or evidence.column is not None
