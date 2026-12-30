"""Log records as the processes write them (`StructuredFormatter`): a value an operator needs has to be in here,
not only in the record's arguments."""
import json

from indexer.observability import StructuredFormatter


def written(records) -> list[dict]:
    formatter = StructuredFormatter()
    return [json.loads(formatter.format(record)) for record in records]
