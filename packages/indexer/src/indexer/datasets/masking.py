"""Error messages of dataset queries without cell values (design §8.1).

Parse and bind errors happen before any data is read: they keep names in double quotes that the session knows
(views and their columns) and lose single-quoted literals. Errors raised while running can quote values of the
data (a failed conversion, an overflow), so every quoted text and number outside a known name is masked too.
Only the first line is kept: DuckDB's later lines echo the SQL with a caret.
"""
import re
from collections.abc import Collection

MASK = "«값»"
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])")
_MAX_CHARS = 400


def mask_message(message: str, *, names: Collection[str] = (), runtime: bool) -> str:
    first = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    known = {name.lower() for name in names}

    def quoted(match: re.Match) -> str:
        text = match.group(0)
        if text[0] == '"' and text[1:-1].replace('""', '"').lower() in known:
            return text
        if text[0] == '"' and not runtime:
            # a bind error names identifiers the model wrote; keep those that are not data
            return text
        return MASK

    masked = _QUOTED.sub(quoted, first)
    if runtime:
        masked = _NUMBER.sub(MASK, masked)
    return masked[:_MAX_CHARS]
