"""Per-`ModelType` adapter interfaces the gateway hands to callers' operations."""
from collections.abc import Callable
from typing import Any, Protocol

from indexer.parsing.contracts import Parser
from indexer.search_engine import SearchHit


class LLMAdapter(Protocol):
    def complete(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Send an OpenAI-compatible chat completion; `model` is set by the adapter. Returns the response JSON.
        Response interpretation stays with the caller."""


class EmbeddingAdapter(Protocol):
    dimension_count: int
    batch_size: int
    max_input_bytes: int

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]: ...


class RerankerAdapter(Protocol):
    def rerank(self, query: str, candidates: list[SearchHit], limit: int,
               load_text: Callable[[str], str]) -> list[SearchHit]: ...


class DocumentParserAdapter(Protocol):
    def parser(self) -> Parser: ...
