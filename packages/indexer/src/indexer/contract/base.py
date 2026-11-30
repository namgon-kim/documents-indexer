"""Contract serialization rules (contract 0.3, 0.4) and the single hash normalization rule (plan F-01)."""
import hashlib
import json
import unicodedata
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

CONTRACT_VERSION = "0.5.0"
HASH_NORMALIZATION_VERSION = "1"


class ContractModel(BaseModel):
    """Y: required, Y?: required and nullable (always emitted), N: optional and omitted when not set."""

    model_config = ConfigDict(extra="ignore", frozen=True, use_enum_values=False)

    def to_contract(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_unset=True)


def _normalize(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _normalize(value.model_dump(mode="json", exclude_unset=True))
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {_normalize(str(k)): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    return value


def canonical_hash(value: Any) -> str:
    """The only hash function for structured values (content hash, RepresentationId, fingerprints)."""
    text = json.dumps(_normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{HASH_NORMALIZATION_VERSION}:{text}".encode()).hexdigest()
    return f"sha256:{digest}"
