"""Failures of dataset queries (design §7, contract 6.9 codes)."""

SQL_INVALID = "SQL_INVALID"          # the SQL does not parse or bind, or fails on the data; the model may rewrite it
SQL_NOT_ALLOWED = "SQL_NOT_ALLOWED"  # outside the allowlist (statement, table, function, clause)
QUERY_TIMEOUT = "QUERY_TIMEOUT"      # wall-clock limit
QUERY_LIMIT = "QUERY_LIMIT"          # memory, result size, cell length, a crashed or busy query process

CODES = frozenset({SQL_INVALID, SQL_NOT_ALLOWED, QUERY_TIMEOUT, QUERY_LIMIT})


class DatasetQueryError(Exception):
    """A refused or failed dataset query. `message` never carries cell values (design §8.1)."""

    def __init__(self, code: str, message: str):
        assert code in CODES, code
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
