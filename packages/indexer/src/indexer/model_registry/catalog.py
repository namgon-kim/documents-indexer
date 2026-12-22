"""What the registry needs to know about provider adapters (contract 1.10 `provider_kind`, `settings`, `capabilities`).

`model_gateway` owns the adapters (contract 11.2: `model_gateway → model_registry`), so the registry depends
on this interface only and the application passes the gateway's adapter catalog in.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from indexer.contract.errors import Error
from indexer.contract.model_registry import (
    ModelCapability,
    ModelProvider,
    ModelType,
    PageOcrSupport,
    RegisteredModel,
)
from indexer.model_registry.secrets import Secret


@dataclass(frozen=True)
class Setting:
    """One accepted `settings` key: the JSON value types it takes and whether the adapter needs it."""
    types: tuple[type, ...]
    required: bool = False

    def accepts(self, value: object) -> bool:
        # JSON booleans are not numbers here, although Python's bool is an int.
        return isinstance(value, self.types) and not (isinstance(value, bool) and bool not in self.types)


@dataclass(frozen=True)
class AdapterSpec:
    """An adapter's declaration: model types it serves, capabilities it can provide per type, the non-secret
    `settings` keys it accepts per type with their types and whether they are required (contract 13.1: the
    adapter decides the allowed keys) and whether a credential is required."""
    provider_kind: str
    capabilities: Mapping[ModelType, frozenset[ModelCapability]]
    settings: Mapping[ModelType, Mapping[str, Setting]] = field(default_factory=dict)
    requires_credential: bool = True
    page_ocr: Mapping[ModelType, PageOcrSupport] = field(default_factory=dict)

    @property
    def model_types(self) -> frozenset[ModelType]:
        return frozenset(self.capabilities)

    def settings_problem(self, model_type: ModelType, settings: Mapping[str, object]) -> tuple[str, list[str]] | None:
        """The first problem of `settings` for the model type against this declaration — unknown keys,
        missing required keys or values of the wrong type — as (message, sorted keys); None when accepted."""
        declared = self.settings.get(model_type, {})
        unknown = sorted(set(settings) - set(declared))
        if unknown:
            return "settings has keys the adapter does not accept", unknown
        missing = sorted(key for key, item in declared.items() if item.required and key not in settings)
        if missing:
            return "settings lacks keys the adapter requires", missing
        mistyped = sorted(key for key, value in settings.items() if not declared[key].accepts(value))
        if mistyped:
            return "settings has values of a type the adapter does not accept", mistyped
        return None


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
