"""Error messages of dataset queries without cell values or literals (design §8.1, contract 6.5).

DuckDB's messages echo the SQL and, when running, the data, without escaping either, so no part of its text is safe
to pass on by looking for quotes in it. A message is rebuilt instead. For a parse or bind error `mask_message` knows
the forms that tell the model what to correct; it writes our copy of the form and fills in only names the session
knows (for a parse error also keywords and punctuation), allowed function names and type names. Any other form gives
the kind of error and what to check. Errors raised while running give their kind only (`runtime_message`).
"""
import re
from collections.abc import Collection

from indexer.datasets.sql_functions import ALLOWED_FUNCTIONS, ALLOWED_WINDOW_FUNCTIONS

MASK = "«값»"
_KIND = re.compile(r"(Parser|Binder|Catalog|Not implemented) Error: ")
# one type name can match in one way only, and a list needs its commas: an ambiguous split backtracks exponentially
_TYPE = r'(?:"NULL"|(?:TIMESTAMP|TIME) WITH TIME ZONE|[A-Z_]+)(?:\(\d+(?:, ?\d+)?\))?(?:\[\d*\])*'
_TYPES = re.compile(rf"(?:{_TYPE}(?:, {_TYPE})*)?")
_UNREAD = "SQL을 해석하지 못했습니다. 열·표 이름, 타입, 집계와 GROUP BY 규칙을 확인하세요."

# (form of the message's first line, what is written). A group's name says what may fill it: `n…` a known name,
# `t…` types, `f…` a function, `w…` one of the form's own fixed words.
_FORMS = tuple((re.compile(form), written) for form, written in (
    (r'syntax error at or near "(?P<n>.*)"', 'syntax error at or near "{n}"'),
    (r"syntax error at end of input", "syntax error at end of input"),
    (r"unterminated (?P<w>string literal|quoted string|quoted identifier|/\* comment|dollar-quoted string)\b.*",
     "unterminated {w}"),
    (r'Referenced column "(?P<n>.*)" not found in FROM clause!.*', 'Referenced column "{n}" not found in FROM clause!'),
    (r'(?P<w>Values list|Table) "(?P<n1>.*)" does not have a column named "(?P<n2>.*)"',
     '{w} "{n1}" does not have a column named "{n2}"'),
    (r'Referenced table "(?P<n>.*)" not found!', 'Referenced table "{n}" not found!'),
    (r'column "(?P<n>.*)" must appear in the GROUP BY clause.*',
     'column "{n}" must appear in the GROUP BY clause or be used in an aggregate function'),
    (r'Ambiguous reference to column name "(?P<n>.*?)" \(use: .*', 'Ambiguous reference to column name "{n}"'),
    (r'Column "(?P<n>.*)" in (?P<w>EXCLUDE|REPLACE) list not found in FROM clause',
     'Column "{n}" in {w} list not found in FROM clause'),
    (r'Column "(?P<n>.*)" does not exist on (?P<w>left|right) side of join!',
     'Column "{n}" does not exist on {w} side of join!'),
    (r"No function matches the given name and argument types '(?P<f>[^'(]+)\((?P<t>[^']*)\)'\..*",
     "No function matches the given name and argument types '{f}({t})'. You might need to add explicit type casts."),
    (r"Cannot mix values of type (?P<t1>.*) and (?P<t2>.*) in (?P<w>CASE expression|COALESCE operator|BETWEEN clause) - .*",
     "Cannot mix values of type {t1} and {t2} in {w} - an explicit cast is required"),
    (r"Cannot compare values of type (?P<t1>.*?) and (?:type )?(?P<t2>[A-Z_(), 0-9\[\]]*?)(?: -.*| –.*)?",
     "Cannot compare values of type {t1} and {t2} - an explicit cast is required"),
    (r'Could not choose a best candidate function for the function call "(?P<f>[^"(]+)\((?P<t>.*)\)"\..*',
     'Could not choose a best candidate function for the function call "{f}({t})". Please add explicit type casts.'),
    (r'Could not ORDER BY column "(?:memory\.main\.[^".]+\.)?(?P<n>.*)": .*',
     'Could not ORDER BY column "{n}": add it to every SELECT, or move the UNION into a FROM clause'),
    (r"UNNEST\(\) can only be applied to lists, structs and NULL, not (?P<t>.*)",
     "UNNEST() can only be applied to lists, structs and NULL, not {t}"),
    # forms without anything of the query in them
    ((r"(?P<w>aggregate function calls cannot be nested"
     r"|aggregate function calls cannot contain window function calls"
     r"|aggregate functions are not allowed in FILTER"
     r"|(?:WHERE|GROUP BY) clause cannot contain (?:aggregates|window functions)!"
     r"|at least one window function must appear in the SELECT column or QUALIFY clause"
     r"|Set operations can only apply to expressions with the same number of result columns"
     r"|Subquery returns \d+ columns - expected \d+"
     r"|(?:ORDER|GROUP BY) term out of range - should be between \d+ and \d+)"), "{w}"),
))


def mask_message(message: str, *, names: Collection[str] = ()) -> str:
    """What a parse or bind error may say (module doc); `names` are the names the session knows."""
    first = (message or "").strip().split("\n", 1)[0]
    kind = _KIND.match(first)
    if kind is None:
        return _UNREAD
    known = {name.lower() for name in names}

    def filled(group: str, text: str) -> str:
        if group.startswith("w"):
            return text
        if group.startswith("t"):
            return text if _TYPES.fullmatch(text) else MASK
        if group.startswith("f"):
            operator = not any(char.isalnum() for char in text)
            return text if operator or text.lower() in ALLOWED_FUNCTIONS | ALLOWED_WINDOW_FUNCTIONS else MASK
        # a parse error stops at any token; punctuation says where without saying anything of the content
        punctuation = not any(char.isalnum() or char in "'\"$" for char in text)
        return text if punctuation or text.replace('""', '"').lower() in known else MASK

    for form, written in _FORMS:
        found = form.fullmatch(first, kind.end())
        if found:
            return kind.group() + written.format(**{group: filled(group, text)
                                                    for group, text in found.groupdict().items()})
    return kind.group() + _UNREAD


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
