from indexer.contract.datasets import TableDataset
from indexer.store.errors import store_error

_VOLATILE = {"created_at"}


def same_dataset(stored: TableDataset, new: TableDataset) -> bool:
    """True for the same content (a repeated write); `DATASET_CONFLICT` for other content under the same id."""
    if stored.status == new.status == "ready" and stored.content_hash == new.content_hash:
        return True
    if stored.status == new.status == "failed" and stored.failure == new.failure:
        return True
    left = stored.to_contract() | dict.fromkeys(_VOLATILE)
    right = new.to_contract() | dict.fromkeys(_VOLATILE)
    if left == right:
        return True
    raise store_error("DATASET_CONFLICT", "the dataset id was recorded with other content")
