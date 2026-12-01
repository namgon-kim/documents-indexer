"""Embedding inputs of a representation (contract 5.1 `embedding_input_hash`; rule `EMBEDDING_INPUT_RULE`).

A space embeds a representation whole when its model takes it (`max_input_bytes`, the model's own limit; no
limit configured: whole). Otherwise the representation is split in that space only — at word boundaries, into
consecutive parts without overlap, so nothing is cut — and every part gets its own vector. The parts record
their character range in the representation's NFC text; the space's record of the representation is complete
only when every part has its vector (`input_hash` of the whole input list identifies it).
"""
from dataclasses import dataclass

from indexer.contract.base import canonical_hash
from indexer.contract.search import Representation
from indexer.embedding_input import EMBEDDING_INPUT_RULE, embedding_text, split_text_ranges


@dataclass(frozen=True)
class EmbeddingPart:
    index: int
    text: str
    start: int  # character range in the representation's NFC text
    end: int
    input_hash: str


def embedding_parts(item: Representation, max_input_bytes: int | None = None) -> list[EmbeddingPart]:
    text = embedding_text(item.text)
    ranges = list(split_text_ranges(text, max_bytes=max_input_bytes)) if text else []
    return [EmbeddingPart(index, part, start, end, input_hash(part))
            for index, (part, start, end) in enumerate(ranges)]


def input_hash(text: str) -> str:
    return canonical_hash({"rule": EMBEDDING_INPUT_RULE, "input": text})


def record_hash(parts: list[EmbeddingPart]) -> str:
    """The representation's embedding input in the space (`EmbeddingRecord.embedding_input_hash`)."""
    return canonical_hash({"rule": EMBEDDING_INPUT_RULE, "parts": [part.input_hash for part in parts]})
