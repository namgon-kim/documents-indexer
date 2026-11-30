"""Plan F-01/2.2: enforce contract 11.2 call directions. Rules grow as packages are added."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "packages" / "indexer" / "src" / "indexer"
FORBIDDEN = {
    "contract": ("indexer.",),  # contract may only import itself
    "store": ("indexer.access", "indexer.agent", "indexer.tools", "indexer.api"),
    "agent": ("indexer.ingestion.workers", "indexer.ingestion.routes", "indexer.ingestion.routing"),
}


def imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def test_module_dependency_directions():
    violations = []
    for package, prefixes in FORBIDDEN.items():
        for path in (ROOT / package).rglob("*.py") if (ROOT / package).exists() else ():
            for name in imports(path):
                if package == "contract" and name.startswith("indexer.contract"):
                    continue
                if any(name.startswith(prefix) for prefix in prefixes):
                    violations.append(f"{path.relative_to(ROOT)} -> {name}")
    assert not violations, violations


# Allow-lists for packages whose contract 11.2 edges are known in full. Own-package imports are always allowed.
ALLOWED = {
    "access": ("indexer.contract", "indexer.store.documents", "indexer.store.security"),
}


def test_module_dependency_allow_lists():
    violations = []
    for package, prefixes in ALLOWED.items():
        own = f"indexer.{package}"
        for path in (ROOT / package).rglob("*.py") if (ROOT / package).exists() else ():
            for name in imports(path):
                if name.startswith("indexer") and not name.startswith((own, *prefixes)):
                    violations.append(f"{path.relative_to(ROOT)} -> {name}")
    assert not violations, violations
