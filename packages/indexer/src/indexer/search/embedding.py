"""Embedding input of a representation (contract 5.1 `embedding_input_hash`; rule `EMBEDDING_INPUT_RULE`)."""
from indexer.contract.base import canonical_hash
from indexer.contract.search import Representation
from indexer.embedding_input import EMBEDDING_INPUT_RULE, MAX_INPUT_BYTES, context_prefix, embedding_text


def embedding_input(item: Representation, max_input_bytes: int = MAX_INPUT_BYTES) -> str:
    """The NFC text, cut to the space's byte limit keeping both ends. The limit is part of the space's
    `embedding_contract` (model settings), so a cut input is that space's own preprocessing (plan P-06 step 5)."""
    return context_prefix(embedding_text(item.text), max_input_bytes)


def input_hash(text: str) -> str:
    return canonical_hash({"rule": EMBEDDING_INPUT_RULE, "input": text})
