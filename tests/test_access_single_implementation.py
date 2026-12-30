"""Contract 4.9: `access` implements the judgments once and every path uses it, so ownership of a document is
compared in one place (`access.is_owner`)."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _owner_id(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "user_id"
            and isinstance(node.value, ast.Attribute) and node.value.attr == "owner")


def test_the_owner_of_a_document_is_compared_in_one_place():
    found = []
    for path in [*(ROOT / "packages/indexer/src").rglob("*.py"), *(ROOT / "apps").rglob("*.py")]:
        if "node_modules" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Compare) and any(map(_owner_id, [node.left, *node.comparators])):
                found.append(path.relative_to(ROOT).as_posix())
    assert found == ["packages/indexer/src/indexer/access/judgment.py"]
