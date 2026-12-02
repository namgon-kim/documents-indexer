"""Provider adapters behind per-`ModelType` interfaces (plan F-06 공급자 어댑터; contract 1.10, 11.1).

The adapters wrap the existing clients instead of reimplementing them:
- `document_parser`: `parsing.registry` factories (`UpstageParser`, `PaddleVLParser`)
- `embedding`: `clients.EmbeddingClient` (moved from the PoC `dense_index`)
- `reranker`: `clients.CohereReranker` (moved from the PoC `reranker`)
- `llm`: the OpenAI-compatible `/chat/completions` call (agent reasoning, answer generation, security assessment)

Only `model_registry` and `model_gateway` may use them (plan 2.2). Existing call sites move here in the
group work; until then they keep their own calls.
"""
from indexer.model_gateway.adapters.base import (
    DocumentParserAdapter,
    EmbeddingAdapter,
    LLMAdapter,
    RerankerAdapter,
)
from indexer.model_gateway.adapters.catalog import SPECS, ProviderAdapters

__all__ = ["SPECS", "DocumentParserAdapter", "EmbeddingAdapter", "LLMAdapter", "ProviderAdapters",
           "RerankerAdapter"]
