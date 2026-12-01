"""Per-`ModelType` adapter interfaces the gateway hands to callers' operations."""
from typing import Any, Protocol

from indexer.parsing.contracts import Parser


class LLMAdapter(Protocol):
    def complete(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Send an OpenAI-compatible chat completion; `model` is set by the adapter. Returns the response JSON.
        Response interpretation stays with the caller."""


class EmbeddingAdapter(Protocol):
    dimension_count: int
    batch_size: int
    max_input_bytes: int | None  # the model's input limit (UTF-8 bytes); None: not limited

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]: ...


class RerankerAdapter(Protocol):
    def rerank(self, query: str, documents: list[str], limit: int) -> list[tuple[int, float]]:
        """(index into `documents`, relevance score), best first, at most `limit`."""


class DocumentParserAdapter(Protocol):
    def parser(self) -> Parser: ...
