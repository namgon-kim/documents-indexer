"""Error messages of dataset queries without cell values (design §8.1).

Parse and bind errors happen before any data is read: they keep names in double quotes that the session knows
(views and their columns) and lose single-quoted literals. Errors raised while running can carry values of the
data in any form (a conversion, an overflow, a regular expression built from a cell is echoed unquoted), so their
message is never passed on: `runtime_message` gives the kind of error and what to check instead. Only the first
line of a bind error is kept: DuckDB's later lines echo the SQL with a caret.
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


_RUNTIME = {
    "ConversionException": "값의 형식을 바꾸지 못했습니다(CAST·비교하는 값의 타입을 확인하세요).",
    "OutOfRangeException": "값이 타입의 범위를 넘었습니다(DECIMAL 자릿수·나눗셈을 확인하세요).",
    "InvalidInputException": "함수에 맞지 않는 입력이 있습니다(정규식·형식 문자열·날짜 형식을 확인하세요).",
    "TypeMismatchException": "식의 타입이 맞지 않습니다.",
}


def runtime_message(error: BaseException) -> str:
    """The message of an error raised while running: its kind only, never its text (module doc)."""
    kind = type(error).__name__
    return f"실행 오류({kind.removesuffix('Exception')}): " + _RUNTIME.get(kind, "질의를 실행하지 못했습니다.")
