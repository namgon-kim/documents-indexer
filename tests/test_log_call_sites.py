"""Plan F-11: log records keep operational values as structured fields. `StructuredFormatter` writes a message
template and never its arguments, so a call that passes values as %-arguments (or an f-string) loses them or
leaks content; every call site logs through `log_event`."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def test_f11_no_call_site_logs_outside_log_event():
    found = []
    for path in [*(ROOT / "packages").rglob("src/**/*.py"), *(ROOT / "apps" / "api").rglob("*.py"),
                 *(ROOT / "scripts").glob("*.py")]:
        if path.name == "structured_log.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LEVELS
                    and isinstance(node.func.value, ast.Name) and node.func.value.id.lower() in {"log", "logger", "logging"}):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not found, found
