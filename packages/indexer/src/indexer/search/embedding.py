"""Embedding inputs of a representation (contract 5.1 `embedding_input_hash`; rule `EMBEDDING_INPUT_RULE`).

A space embeds a representation whole when its model takes it (`max_input_bytes`, the model's own limit; no
limit configured: whole). A provider that still rejects an input as too long teaches the space a lower limit
(half the longest input sent, `smaller_limit`), stored for the space (`PublicationStore.lower_space_input_limit`)
so that every later split — a retry included — makes the same parts; nothing is cut either way. Otherwise the representation is split in that space only — at word boundaries, into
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


MIN_INPUT_BYTES = 64  # below this a length error is not split further: the space fails


def space_limit(configured: int | None, learned: int | None) -> int | None:
    """The limit a space splits with: the model's registered limit, lowered by one its provider showed."""
    limits = [limit for limit in (configured, learned) if limit is not None]
    return min(limits) if limits else None


def smaller_limit(texts: list[str]) -> int | None:
    """After a provider's length error: half of the longest input sent (None when it cannot get smaller)."""
    longest = max((len(text.encode("utf-8")) for text in texts), default=0)
    return longest // 2 if longest // 2 >= MIN_INPUT_BYTES else None


def length_error(error: BaseException) -> bool:
    found = getattr(error, "error", None)
    return bool(found is not None and found.details and found.details.get("reason") == "input_too_long")


def input_hash(text: str) -> str:
    return canonical_hash({"rule": EMBEDDING_INPUT_RULE, "input": text})


def record_hash(parts: list[EmbeddingPart]) -> str:
    """The representation's embedding input in the space (`EmbeddingRecord.embedding_input_hash`)."""
    return canonical_hash({"rule": EMBEDDING_INPUT_RULE, "parts": [part.input_hash for part in parts]})
