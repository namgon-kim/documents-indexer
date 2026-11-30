"""Remove provider credentials from stored parser_config.json snapshots (implementation plan F-00).

Usage: python scripts/scrub_parser_secrets.py <data_dir> [--apply]
Without --apply it only reports how many files contain a credential. Values are never printed.
"""
import json
import os
import sys
import tempfile
from pathlib import Path


def scrub(root: Path, apply: bool) -> tuple[int, int]:
    found = changed = 0
    for path in root.rglob("jobs/*/parser_config.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        config = data.get("config") if isinstance(data, dict) else None
        if not isinstance(config, dict) or "api_key" not in config:
            continue
        found += 1
        if not apply:
            continue
        config.pop("api_key")
        mode = path.stat().st_mode & 0o777
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".parser_config.")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.chmod(name, mode)
        os.replace(name, path)
        changed += 1
    return found, changed


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    found, changed = scrub(Path(sys.argv[1]), "--apply" in sys.argv[2:])
    print(f"parser_config with credential: {found}, scrubbed: {changed}")
