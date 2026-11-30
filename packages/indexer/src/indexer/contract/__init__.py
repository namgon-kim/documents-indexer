"""Contract types (reports/02 계약 정의). This package must not import other indexer modules."""
from indexer.contract.base import CONTRACT_VERSION, ContractModel, canonical_hash

__all__ = ["CONTRACT_VERSION", "ContractModel", "canonical_hash"]
