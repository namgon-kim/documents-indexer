"""Contract 1.10 `embedding_contract`: the identity of an embedding space (plan F-06 버전 고정 호출).

The hash covers the provider kind, connection address, provider model name, document/query encoders,
dimension count, the input rule (representation, preprocessing version, input byte limit, distance) and the
adapter, plus any other result-affecting setting. Settings that do not change vectors (`batch_size`) and
credentials are excluded. The connection address is included because a different address may serve a
different deployment and the contract forbids assuming compatibility that cannot be confirmed.
"""
from indexer.contract.base import canonical_hash
from indexer.contract.model_registry import ModelProvider, RegisteredModel
from indexer.embedding_input import EMBEDDING_INPUT_RULE, PREPROCESSING_VERSION

NON_RESULT_SETTINGS = frozenset({"batch_size"})
# Values the embedding path applies (`adapters.clients.EmbeddingClient`, `search.embedding.embedding_input`).
ADAPTER = "indexer.model_gateway.adapters.clients.EmbeddingClient"
REPRESENTATION = EMBEDDING_INPUT_RULE
DISTANCE = "cosine"


def embedding_contract(provider: ModelProvider, model: RegisteredModel) -> str:
    settings = {key: value for key, value in model.settings.items() if key not in NON_RESULT_SETTINGS}
    return canonical_hash({
        "provider_kind": provider.provider_kind, "base_url": provider.base_url,
        "provider_model_name": model.provider_model_name, "settings": settings, "adapter": ADAPTER,
        "representation": REPRESENTATION, "preprocessing": PREPROCESSING_VERSION, "distance": DISTANCE})

