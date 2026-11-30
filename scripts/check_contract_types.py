"""Compare contract type tables (reports/02) with the Pydantic models in indexer.contract (plan F-01).

Usage: python scripts/check_contract_types.py <contract.md>

A type table is a bold `**`TypeName`**` line (or a `#### x.y `TypeName`` heading) followed by a
`| 필드 | 타입 | 필수 |` table. Inline definitions `**`TypeName`**: `{ field: T, other?: T }`` are read too
(`?` = N, a top-level `| null` = Y?, otherwise Y). Only types that exist as ContractModel subclasses in
indexer.contract are compared. For each, the script reports fields missing from code, extra fields in code, and fields whose
required marker (Y / Y? / N) disagrees with the model. Exit code 1 when any difference is found.
"""
import importlib
import pkgutil
import re
import sys
import types
import typing
from pathlib import Path

TYPE_HEADER = re.compile(r"^(?:\*\*`(?P<bold>[A-Z]\w*)(?:<\w+>)?`\*\*|#{2,6} [\d.]+ `(?P<head>[A-Z]\w*)`\s*$)")
# A labelled table title such as "**출력 — `view`**: **`ReadView`**" names its type at the end of the line.
LABELLED_HEADER = re.compile(r"^\*\*[^`*][^*]*\*\*.*\*\*`(?P<tail>[A-Z]\w*)`\*\*\s*$")
TABLE_HEADER = re.compile(r"^\|\s*필드\s*\|\s*타입\s*\|\s*필수\s*\|")
CELL_SPLIT = re.compile(r"(?<!\\)\|")  # cells may contain escaped `\|`
FIELD_NAME = re.compile(r"`([a-z][a-z0-9_]*)`")
INLINE_TYPE = re.compile(r"\*\*`(?P<name>[A-Z]\w*)`\*\*:\s*`(?P<body>\{[^`]*\})`")
INLINE_FIELD = re.compile(r"^(?P<name>[a-z][a-z0-9_]*)(?P<optional>\?)?\s*(?::(?P<type>.*))?$", re.DOTALL)


def _split_top_level(body: str) -> list[str]:
    """Split `{ a: T, b: { c } }` into its top-level field texts."""
    parts, depth, current = [], 0, ""
    for char in body.strip()[1:-1]:
        if char in "{[(":
            depth += 1
        elif char in "}])":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return [part.strip() for part in parts if part.strip()]


def _outer(text: str) -> str:
    """Text outside nested brackets, so `{ x: T | null } ` does not make the outer field nullable."""
    depth, kept = 0, ""
    for char in text:
        if char in "}])":
            depth -= 1
        if depth == 0:
            kept += char
        if char in "{[(":
            depth += 1
    return kept


def parse_inline(text: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for match in INLINE_TYPE.finditer(text):
        fields = {}
        for part in _split_top_level(match.group("body")):
            field = INLINE_FIELD.match(part)
            if not field:
                continue
            nullable = re.search(r"\|\s*null\b", _outer(field.group("type") or ""))
            fields[field.group("name")] = "N" if field.group("optional") else "Y?" if nullable else "Y"
        found[match.group("name")] = fields
    return found


def parse_tables(text: str) -> dict[str, dict[str, str]]:
    """{type name: {field: required marker}} for every type table in the document."""
    tables: dict[str, dict[str, str]] = {}
    current = None
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        header = TYPE_HEADER.match(line) or LABELLED_HEADER.match(line)
        if header:
            current = next(value for value in header.groupdict().values() if value)
        elif line.startswith("#"):
            current = None
        elif current and TABLE_HEADER.match(line):
            fields: dict[str, str] = {}
            index += 2  # skip the separator row
            while index < len(lines) and lines[index].startswith("|"):
                cells = [cell.strip() for cell in CELL_SPLIT.split(lines[index].strip().strip("|"))]
                for name in FIELD_NAME.findall(cells[0]):
                    fields[name] = cells[2]
                index += 1
            tables.setdefault(current, {}).update(fields)
            current = None
            continue
        index += 1
    return tables


def contract_models() -> dict[str, type]:
    import indexer.contract as package
    from indexer.contract.base import ContractModel

    for module in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"{package.__name__}.{module.name}")
    found: dict[str, type] = {}
    pending = list(ContractModel.__subclasses__())
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        if cls.__module__.startswith("indexer.contract") and "[" not in cls.__name__:
            found[cls.__name__] = cls
    return found


def _nullable(annotation) -> bool:
    while typing.get_origin(annotation) is typing.Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return any(_nullable(arg) for arg in typing.get_args(annotation))
    return annotation is type(None)


def marker(field) -> str:
    if not field.is_required():
        return "N"
    return "Y?" if _nullable(field.annotation) else "Y"


def compare(tables: dict[str, dict[str, str]], models: dict[str, type]) -> list[str]:
    problems = []
    for name in sorted(set(tables) & set(models)):
        documented = tables[name]
        fields = {field.alias or key: field for key, field in models[name].model_fields.items()}
        missing = sorted(set(documented) - set(fields))
        extra = sorted(set(fields) - set(documented))
        wrong = sorted(f"{field}({documented[field]}≠{marker(fields[field])})"
                       for field in set(documented) & set(fields) if documented[field] != marker(fields[field]))
        for label, items in (("missing", missing), ("extra", extra), ("required", wrong)):
            if items:
                problems.append(f"{name}: {label} {', '.join(items)}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    text = Path(argv[1]).read_text(encoding="utf-8")
    tables = parse_inline(text) | parse_tables(text)
    models = contract_models()
    checked = sorted(set(tables) & set(models))
    problems = compare(tables, models)
    print(f"checked {len(checked)} types: {', '.join(checked)}")
    print(f"code types without a contract table: {', '.join(sorted(set(models) - set(tables))) or '-'}")
    for problem in problems:
        print(problem)
    print(f"differences: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
