"""Contract 1.10 `embedding_contract`: the identity of an embedding space (plan F-06 버전 고정 호출, X-06 step 3).

The hash covers the provider kind, connection address, provider model name, document/query encoders,
dimension count, the input rule (representation, preprocessing version, input byte limit, distance) and the
adapter, plus any other result-affecting setting. Settings that do not change vectors (`batch_size`) and
credentials are excluded. The connection address is included because a different address may serve a
different deployment and the contract forbids assuming compatibility that cannot be confirmed.
"""
import hashlib

from indexer.contract.base import canonical_hash
from indexer.contract.model_registry import ModelProvider, RegisteredModel
from indexer.embedding_input import PREPROCESSING_VERSION

NON_RESULT_SETTINGS = frozenset({"batch_size"})
# Values the current embedding path applies (`index_publication.embedding_contract`, `dense_index`).
ADAPTER = "indexer.dense_index.EmbeddingClient"
REPRESENTATION = "chunk-text-v1"
DISTANCE = "cosine"


def embedding_contract(provider: ModelProvider, model: RegisteredModel) -> str:
    settings = {key: value for key, value in model.settings.items() if key not in NON_RESULT_SETTINGS}
    return canonical_hash({
        "provider_kind": provider.provider_kind, "base_url": provider.base_url,
        "provider_model_name": model.provider_model_name, "settings": settings, "adapter": ADAPTER,
        "representation": REPRESENTATION, "preprocessing": PREPROCESSING_VERSION, "distance": DISTANCE})


def legacy_compatibility(legacy: dict, provider: ModelProvider, model: RegisteredModel, *,
                         max_input_bytes_used: int | None = None) -> tuple[str, list[str]]:
    """Compare an existing index's `embedding_profile` dictionary (`index_publication.embedding_contract`)
    with a registered model. Returns (`compatible` | `incompatible` | `unknown`, differing or unconfirmed
    elements). The legacy dictionary does not record the input byte limit, so it is `unknown` unless the
    caller supplies the limit the index was built with (for example from the job's processing record)."""
    settings = model.settings
    expected = {
        "document_model": settings.get("document_model"), "query_model": settings.get("query_model"),
        "dimensions": settings.get("dimension_count"),
        "endpoint_sha256": hashlib.sha256(provider.base_url.encode("utf-8")).hexdigest(),
        "adapter": ADAPTER, "representation": REPRESENTATION, "preprocessing": PREPROCESSING_VERSION,
        "distance": DISTANCE}
    differing = [key for key, value in expected.items() if legacy.get(key) != value]
    if provider.provider_kind != "openai_compatible":
        differing.append("provider_kind")
    if differing:
        return "incompatible", differing
    if max_input_bytes_used is None:
        return "unknown", ["max_input_bytes"]
    if max_input_bytes_used != settings.get("max_input_bytes"):
        return "incompatible", ["max_input_bytes"]
    return "compatible", []
