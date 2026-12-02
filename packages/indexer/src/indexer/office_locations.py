"""Carry only explicit parser-provided Office locations, validated against the source."""

import re

CELL = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$")


def valid_cell(value):
    match = CELL.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return False
    column = 0
    for char in match.group(1):
        column = column * 26 + ord(char) - ord("A") + 1
    return column <= 16384 and int(match.group(2)) <= 1048576


