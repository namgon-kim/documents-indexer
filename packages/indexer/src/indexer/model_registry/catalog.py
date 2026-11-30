"""What the registry needs to know about provider adapters (contract 1.10 `provider_kind`, `settings`, `capabilities`).

`model_gateway` owns the adapters (contract 11.2: `model_gateway → model_registry`), so the registry depends
on this interface only and the application passes the gateway's adapter catalog in.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from indexer.contract.errors import Error
from indexer.contract.model_registry import ModelCapability, ModelProvider, ModelType, RegisteredModel
from indexer.model_registry.secrets import Secret


@dataclass(frozen=True)
class AdapterSpec:
    """An adapter's declaration: model types it serves, capabilities it can provide per type, the non-secret
    `settings` keys it accepts per type (contract 13.1: the adapter decides the allowed keys) and whether a
    credential is required."""
    provider_kind: str
    capabilities: Mapping[ModelType, frozenset[ModelCapability]]
    settings_keys: Mapping[ModelType, frozenset[str]] = field(default_factory=dict)
    requires_credential: bool = True

    @property
    def model_types(self) -> frozenset[ModelType]:
        return frozenset(self.capabilities)


@dataclass(frozen=True)
class ValidationOutcome:
    """Result of a connection or model validation call. `capabilities` is what the validation confirmed
    (None: the adapter cannot confirm beyond its declaration). `error` never carries credential content."""
    ok: bool
    capabilities: frozenset[ModelCapability] | None = None
    error: Error | None = None


class AdapterCatalog(Protocol):
    def spec(self, provider_kind: str) -> AdapterSpec | None: ...

    def validate(self, provider: ModelProvider, credential: Secret | None,
                 model: RegisteredModel | None = None) -> ValidationOutcome:
        """Check the connection (and the model when given) with the provider. A failure of the model's own
        settings carries `details.scope = "model"`; any other failure is a connection failure."""
