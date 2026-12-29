"""Model registration service over `ModelRegistryStore` (contract 1.10, 4.5, 10.2; plan F-06 model_registry).

- Providers and models are versioned by the store; this service checks adapter registration, allowed
  `settings` keys and declared capabilities, computes `settings_hash`, keeps `availability`, moves credentials
  to the secret provider (only `credential_ref` is stored) and refuses deletion of referenced models
  (`MODEL_IN_USE`).
- Credentials are accepted write-only (`credential`); they are never returned, logged or put into errors.
"""
import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from indexer.contract.base import canonical_hash
from indexer.contract.common import Actor, ModelId, ProviderId
from indexer.contract.documents import PageOcr
from indexer.contract.errors import Error
from indexer.contract.model_refs import ModelRef, TaskType
from indexer.contract.model_registry import (
    TASK_MODEL_REQUIREMENTS,
    ModelAvailability,
    ModelCapability,
    ModelProvider,
    PageOcrSupport,
    RegisteredModel,
    TaskModelDefault,
    supports_fallback,
)
from indexer.model_registry.catalog import AdapterCatalog, AdapterSpec, ValidationOutcome
from indexer.model_registry.errors import ModelError, model_error
from indexer.model_registry.secrets import NAME, Secret, SecretProvider, SecretUnavailable, SecretWriter
from indexer.store.base import utc_now
from indexer.store.errors import StoreError
from indexer.store.registry.interface import ModelRegistryStore, model_scoped_failure


def _check_servable(spec: AdapterSpec, model: RegisteredModel) -> None:
    """Contract 1.10: the connection's adapter serves the model's type and accepts its settings."""
    if model.model_type not in spec.model_types:
        raise model_error("MODEL_TYPE_MISMATCH", "the provider's adapter does not serve this model type")
    problem = spec.settings_problem(model.model_type, model.settings)
    if problem:
        raise model_error("INVALID_REQUEST", problem[0], keys=",".join(problem[1]))


class ModelReferences(Protocol):
    """References outside the registry store that block deletion (contract 1.10: processing history and
    active/retained publication lists). Returns short reason labels, never content."""

    def model_references(self, model_id: ModelId) -> list[str]: ...


class NoExternalReferences:
    """Stage 1-A placeholder.

    TODO(plan F-06 → group 2 P-05/P-06, group 3 run records): processing history (`ModelUsage` in job and run
    records) and active/retained publication lists are not queryable by model yet. Until they are, only task
    defaults and provider→model references (enforced by the store) block deletion. Wire the real checkers
    here when those stores gain a by-model lookup; do not invent tables for it.
    """

    def model_references(self, model_id: ModelId) -> list[str]:
        return []


def settings_hash(provider: ModelProvider, provider_model_name: str, settings: dict) -> str:
    """Contract 1.10: normalized hash of `provider_kind`, `base_url`, `provider_model_name`, `settings`."""
    return canonical_hash({"provider_kind": provider.provider_kind, "base_url": provider.base_url,
                           "provider_model_name": provider_model_name, "settings": settings})


def availability(state: str, checked_at: datetime | None = None, error: Error | None = None) -> ModelAvailability:
    values = {"state": state, "checked_at": checked_at}
    return ModelAvailability.model_validate(values | ({"error": error} if error else {}))


def effective_availability(model: RegisteredModel, provider: ModelProvider | None,
                           spec: AdapterSpec | None) -> ModelAvailability:
    """The availability a call must respect now: `disabled` when the model or its connection is disabled,
    `misconfigured` when the adapter is missing or a required credential reference is absent (contract 1.10)."""
    if not model.enabled or provider is None or not provider.enabled:
        return availability("disabled", model.availability.checked_at)
    if spec is None or model.model_type not in spec.model_types or (
            spec.requires_credential and not provider.credential_ref):
        return availability("misconfigured", model.availability.checked_at)
    if model.availability.state == "disabled":  # stored while disabled; enabled again but not checked since
        return availability("ready")
    return model.availability


def model_misconfigured(model: RegisteredModel) -> bool:
    """The stored availability is a failed validation of the model itself (its settings), not of the
    connection: the adapter marks those errors with `details.scope = model`."""
    return model_scoped_failure(model.availability)


def meets_task(model: RegisteredModel, task_type: TaskType) -> bool:
    types, capabilities = TASK_MODEL_REQUIREMENTS[task_type]
    return model.model_type in types and capabilities <= set(model.capabilities)


_RECONCILE_ATTEMPTS = 5


class _RegisteredMeanwhile(Exception):
    """A first registration found the provider created by another one in the meantime (`put_provider`)."""


CREDENTIAL_SUFFIX = 17  # `-` and 16 hex digits `SecretWriter.store` appends to make each reference unique
_MAX_NAME = 128  # `NAME`


def credential_name(provider_id: str) -> str:
    """The base name of a provider's stored credentials, short enough for the unique suffix (`NAME` limit)."""
    name = f"provider-{provider_id}"
    if NAME.fullmatch(name) and len(name) + CREDENTIAL_SUFFIX <= _MAX_NAME:
        return name
    return "provider-" + hashlib.sha256(provider_id.encode()).hexdigest()[:32]


_SYSTEM_CREDENTIAL = re.compile(r"file:provider-[A-Za-z0-9_.-]+-[0-9a-f]{16}")


def system_credential(provider_id: str, credential_ref: str | None) -> bool:
    """A credential this registry stored for the provider (`file:<credential_name>-<16 hex>`), the only kind it
    may discard; a reference an operator set (a mounted or shared secret) is never removed by it."""
    return bool(credential_ref) and re.fullmatch(
        rf"file:{re.escape(credential_name(provider_id))}-[0-9a-f]{{16}}", credential_ref) is not None


def _converted(error: StoreError) -> ModelError:
    return ModelError(error.error)


class ModelRegistryService:
    def __init__(self, store: ModelRegistryStore, catalog: AdapterCatalog, secrets: SecretProvider, *,
                 secret_writer: SecretWriter | None = None, references: ModelReferences | None = None,
                 clock: Callable[[], datetime] = utc_now):
        self.store, self.catalog, self.secrets = store, catalog, secrets
        self.secret_writer, self.references, self.clock = secret_writer, references or NoExternalReferences(), clock

    # Providers -------------------------------------------------------------------------------------------

    def put_provider(self, provider: ModelProvider, credential: str | None = None, *, create_only: bool = False,
                     expected_updated_at: datetime | None = None) -> ModelProvider:
        """Create or change a connection. `credential` is write-only; omitted keeps the current one (10.2).
        `connection_version` and `updated_at` in the input are ignored (the store assigns them).

        A new credential is stored under its own new reference (`SecretWriter.store`), so the connection
        version that refers to it is the only one that uses it; the reference is confirmed with that version in
        the store, and only then the replaced credential is discarded — when this registry stored it for this
        provider (`system_credential`); such a reference can never be set on another provider, so no other
        provider loses it — and a call pinned to an older connection version fails `MODEL_UNAVAILABLE` rather
        than running with another credential. The connection and
        the state of its models (availability, settings hash, capabilities) are written in one transaction
        (`_refresh_provider_models`): a failure leaves neither, and the new credential is discarded again."""
        if create_only and expected_updated_at is not None:
            raise model_error("INVALID_REQUEST", "create_only and expected_updated_at are mutually exclusive")
        if self.catalog.spec(provider.provider_kind) is None:
            raise model_error("INVALID_REQUEST", "provider_kind has no registered adapter")
        written = None
        if credential is not None:
            if self.secret_writer is None:
                raise model_error("INVALID_REQUEST", "credentials cannot be stored in this deployment")
            written = self.secret_writer.store(credential_name(provider.provider_id), credential)
        try:
            for attempt in range(2):
                try:
                    stored, replaced = self._change_provider(
                        provider, written, last=attempt == 1, create_only=create_only,
                        expected_updated_at=expected_updated_at)
                    break
                except _RegisteredMeanwhile:
                    continue  # rolled back: the row another first registration created is locked and read now
        except BaseException:
            if written is not None:
                self.secret_writer.discard(written)
            raise
        if replaced and replaced != written and system_credential(provider.provider_id, replaced):
            self.secret_writer.discard(replaced)  # replaced and stored for this provider only: nobody may use it
        return stored

    def _change_provider(self, provider: ModelProvider, written: str | None, *, last: bool, create_only: bool = False,
                         expected_updated_at: datetime | None = None
                         ) -> tuple[ModelProvider, str | None]:
        """One transaction of `put_provider`: the stored connection and the credential it replaced."""
        with self.store.transaction():
            # The current connection is read under its lock: a concurrent change (a replaced credential, another
            # field) is never undone by values read before it.
            current = self.store.lock_provider(provider.provider_id, exclusive=True)
            if expected_updated_at is not None and (current is None or current.updated_at != expected_updated_at):
                raise model_error("STATE_VERSION_MISMATCH", "model service changed; read it again")
            kept = provider.credential_ref if current is None else current.credential_ref
            if current is None and kept and _SYSTEM_CREDENTIAL.fullmatch(kept):
                # A credential this registry stored belongs to the one provider it was stored for: nobody else
                # may refer to it, so discarding it after a replacement can never take it from another provider.
                raise model_error("INVALID_REQUEST", "credential_ref names a credential stored for another provider")
            candidate = provider.model_copy(update={"credential_ref": written or kept})
            try:
                stored = (self.store.put_provider(candidate, create_only=True) if create_only
                          else self.store.put_provider(candidate))
            except StoreError as error:
                raise _converted(error) from None
            if current is None and stored.connection_version != 1 and not last:
                # A concurrent first registration of the same id created the row (nothing was locked yet): this
                # change was made on values read without it. Roll back and do it again on the locked row.
                raise _RegisteredMeanwhile()
            # A new connection (address, kind, credential, data location: a new `connection_version`) is not the
            # one that was validated.
            reconnected = current is None or stored.connection_version != current.connection_version
            if reconnected:
                self._check_connection_serves_models(stored)
            self._refresh_provider_models(stored, reconnected=reconnected)
            replaced = current.credential_ref if current is not None and written is not None else None
        return stored, replaced

    def _check_connection_serves_models(self, provider: ModelProvider) -> None:
        """A changed connection passes the checks its models passed at registration, or the change is refused and
        rolled back. Capabilities need no check: a new connection declares them again from the adapter
        (`_refresh_provider_models`)."""
        spec = self._spec(provider)
        refused: list[tuple[ModelId, ModelError]] = []
        for model in self._provider_models(provider.provider_id):
            try:
                _check_servable(spec, model)
            except ModelError as error:
                refused.append((model.model_id, error))
        if refused:
            ids = ", ".join(model_id for model_id, _ in refused)
            raise model_error(refused[0][1].code, f"the changed connection cannot serve its registered models: {ids}",
                              provider_id=provider.provider_id, model_ids=ids)

    def set_provider_enabled(self, provider_id: ProviderId, enabled: bool) -> ModelProvider:
        with self.store.transaction():
            current = self.store.lock_provider(provider_id, exclusive=True)
            if current is None:
                raise model_error("PROVIDER_NOT_FOUND", "provider is not registered")
            stored = self.store.put_provider(current.model_copy(update={"enabled": enabled}))
            self._refresh_provider_models(stored)
        return stored

    def providers(self) -> list[ModelProvider]:
        return self.store.list_providers()

    def provider(self, provider_id: ProviderId) -> ModelProvider:
        return self._provider(provider_id)

    def _provider(self, provider_id: ProviderId) -> ModelProvider:
        provider = self.store.get_provider(provider_id)
        if provider is None:
            raise model_error("PROVIDER_NOT_FOUND", "provider is not registered")
        return provider

    def _provider_models(self, provider_id: ProviderId) -> list[RegisteredModel]:
        return [model for model in self.store.list_models() if model.provider_id == provider_id]

    def _refresh_provider_models(self, provider: ModelProvider, *, reconnected: bool = False) -> None:
        """The models' state after a connection change, inside the caller's transaction (`put_provider`).
        Only the validation fields are written, compare-and-swap on the model read (`record_validation`); a
        model changed meanwhile is read again and reconciled until its stored hash is the one it runs with
        now, or the whole change fails and is rolled back (no connection without its models' state).

        `reconnected`: every earlier validation result of the provider's models is void, a stored failure
        included — they take the state the connection's structure gives (`ready` and not yet checked, or
        disabled/misconfigured by the current values), and their capabilities are the adapter's declaration again
        until a validation narrows them — what was confirmed on an earlier connection (another kind, address or
        credential, which may be another account) is not assumed of this one. The model is stored as it runs on
        the new connection: its `settings_hash` becomes a new model version when it changed (earlier versions
        keep theirs)."""
        spec = self.catalog.spec(provider.provider_kind)
        for read in self._provider_models(provider.provider_id):
            for _ in range(_RECONCILE_ATTEMPTS):
                model = self.store.get_model(read.model_id)
                if model is None:
                    break
                hashed = settings_hash(provider, model.provider_model_name, dict(model.settings))
                running = model.model_copy(update={"settings_hash": hashed})
                if reconnected:  # results of the old connection are no input of the new state (structure is)
                    running = running.model_copy(update={"availability": availability("ready")})
                refreshed = self._availability_after_change(None if reconnected else model, running, provider)
                capabilities = None
                if reconnected and spec is not None and model.model_type in spec.model_types:
                    capabilities = [ModelCapability(item) for item in sorted(spec.capabilities[model.model_type])]
                if capabilities is not None and set(capabilities) == set(model.capabilities):
                    capabilities = None  # already the declaration: no new model version for the same set
                if refreshed == model.availability and hashed == model.settings_hash and capabilities is None:
                    break
                stored = self.store.record_validation(model, provider, refreshed, capabilities,
                                                      connection_scoped=not reconnected, settings_hash=hashed)
                if stored is not None:
                    break
                latest = self.store.get_model(model.model_id)
                if latest is None or (latest.model_version, latest.enabled) == (model.model_version, model.enabled):
                    break  # deleted, or kept on purpose (a model's own failure on an unchanged connection)
                # changed meanwhile (a validation or an edit): read it again and reconcile
            else:
                raise model_error("MODEL_IN_USE", "a model of the connection kept changing; try again",
                                  model_id=read.model_id, reason="reconcile_conflict")

    def delete_provider(self, provider_id: ProviderId) -> None:
        self._provider(provider_id)
        for model in self._provider_models(provider_id):
            self._check_unreferenced(model.model_id)
        try:
            self.store.delete_provider(provider_id)
        except StoreError as error:
            raise _converted(error) from None

    # Models ----------------------------------------------------------------------------------------------

    def _spec(self, provider: ModelProvider) -> AdapterSpec:
        spec = self.catalog.spec(provider.provider_kind)
        if spec is None:
            raise model_error("INVALID_REQUEST", "provider_kind has no registered adapter")
        return spec

    def _availability_after_change(self, current: RegisteredModel | None, model: RegisteredModel,
                                   provider: ModelProvider) -> ModelAvailability:
        """A changed setting or connection needs validation again; until then the model is `ready` with
        `checked_at = null` (not yet checked). Disabled or misconfigured states follow the current values."""
        effective = effective_availability(model, provider, self.catalog.spec(provider.provider_kind))
        if effective.state != "ready":
            return availability(effective.state)
        # A validation result holds for the conditions it checked: the same hash (kind, address, model name,
        # settings), model type and provider. A connection change voids it as well (`_refresh_provider_models`,
        # in the same transaction as the new connection version).
        if current is not None and current.availability.state != "disabled" and \
                current.settings_hash == model.settings_hash and current.model_type == model.model_type and \
                current.provider_id == model.provider_id:
            return current.availability
        return availability("ready")

    def put_model(self, model: RegisteredModel, *, create_only: bool = False,
                  expected_model_version: int | None = None, expected_enabled: bool | None = None) -> RegisteredModel:
        """Create or change a model. `model_version`, `settings_hash` and `availability` in the input are
        recomputed. Empty `capabilities` means the adapter's declaration for a new model or new execution
        conditions; with unchanged conditions the validated capabilities are kept (at most narrowed).

        The provider is read under a shared lock held until the model is stored (lock order: provider, then
        model), so the hash is computed on the connection version the model is stored with: a connection change
        waits for this write or this write waits for it, and then `_refresh_provider_models` sees the model."""
        if create_only and (expected_model_version is not None or expected_enabled is not None):
            raise model_error("INVALID_REQUEST", "create_only and expected model state are mutually exclusive")
        with self.store.transaction():
            provider = self.store.lock_provider(model.provider_id, exclusive=False)
            if provider is None:
                raise model_error("PROVIDER_NOT_FOUND", "provider is not registered")
            return self._put_model(model, provider, create_only=create_only, expected_model_version=expected_model_version,
                                   expected_enabled=expected_enabled)

    def _put_model(self, model: RegisteredModel, provider: ModelProvider, *, create_only: bool = False,
                   expected_model_version: int | None = None, expected_enabled: bool | None = None) -> RegisteredModel:
        spec = self._spec(provider)
        _check_servable(spec, model)
        declared = spec.capabilities[model.model_type]
        requested = list(model.capabilities)
        if not set(requested) <= declared:
            raise model_error("INVALID_REQUEST", "capabilities exceed the adapter's declaration")
        hashed = settings_hash(provider, model.provider_model_name, dict(model.settings))
        current = self.store.lock_model(model.model_id)  # read under the lock it is written under
        if ((expected_model_version is not None and
             (current is None or current.model_version != expected_model_version)) or
                (expected_enabled is not None and (current is None or current.enabled != expected_enabled))):
            raise model_error("STATE_VERSION_MISMATCH", "model changed; read it again")
        if current is not None and current.settings_hash == hashed and current.model_type == model.model_type \
                and current.provider_id == model.provider_id:
            # Same execution conditions: the capabilities a validation confirmed stay; a change of the name or
            # of the enabled flag never restores one it removed (it may only narrow them).
            kept = set(current.capabilities)
            capabilities = [item for item in requested if item in kept] if requested else sorted(kept)
        else:
            capabilities = requested or sorted(declared)  # new conditions: checked again by the next validation
        candidate = model.model_copy(update={
            "capabilities": [ModelCapability(item) for item in capabilities], "settings_hash": hashed})
        candidate = candidate.model_copy(
            update={"availability": self._availability_after_change(current, candidate, provider)})
        try:
            return (self.store.put_model(candidate, create_only=True) if create_only
                    else self.store.put_model(candidate))
        except StoreError as error:
            raise _converted(error) from None

    def set_model_enabled(self, model_id: ModelId, enabled: bool) -> RegisteredModel:
        read = self._model(model_id)
        with self.store.transaction():  # provider (shared), then the model: the registry's lock order
            provider = self.store.lock_provider(read.provider_id, exclusive=False)
            current = self.store.lock_model(model_id)  # read under the lock it is written under
            if current is None:
                raise model_error("MODEL_NOT_FOUND", "model is not registered")
            if provider is None or current.provider_id != read.provider_id:
                raise model_error("MODEL_IN_USE", "the model changed meanwhile; try again", model_id=model_id)
            changed = current.model_copy(update={"enabled": enabled})
            return self.store.put_model(changed.model_copy(
                update={"availability": self._availability_after_change(current, changed, provider)}))

    def _model(self, model_id: ModelId) -> RegisteredModel:
        model = self.store.get_model(model_id)
        if model is None:
            raise model_error("MODEL_NOT_FOUND", "model is not registered")
        return model

    def get_model(self, model_ref: ModelRef | ModelId) -> RegisteredModel:
        model = self.store.get_model(model_ref)
        if model is None:
            raise model_error("MODEL_NOT_FOUND", "model is not registered")
        return model

    def _check_unreferenced(self, model_id: ModelId) -> None:
        if any(model_id == item.model_id or model_id in item.fallback_model_ids
               for item in self.store.get_task_defaults()):
            raise model_error("MODEL_IN_USE", "a task default refers to the model; disable it instead",
                              model_id=model_id, reference="task_default")
        reasons = self.references.model_references(model_id)
        if reasons:
            raise model_error("MODEL_IN_USE", "the model is referenced; disable it instead",
                              model_id=model_id, reference=",".join(sorted(set(reasons))))

    def delete_model(self, model_id: ModelId) -> None:
        self._model(model_id)
        self._check_unreferenced(model_id)
        try:
            self.store.delete_model(model_id)
        except StoreError as error:
            raise _converted(error) from None

    # Validation and availability -------------------------------------------------------------------------

    def credential(self, provider: ModelProvider) -> Secret | None:
        """Resolve the provider's credential. Raises `SecretUnavailable` (reference only, no value)."""
        return self.secrets.resolve(provider.credential_ref) if provider.credential_ref else None

    def _validate(self, provider: ModelProvider, model: RegisteredModel | None) -> ValidationOutcome:
        spec = self.catalog.spec(provider.provider_kind)
        if spec is None:
            return ValidationOutcome(False, error=model_error(
                "PROVIDER_VALIDATION_FAILED", "provider_kind has no registered adapter").error)
        if spec.requires_credential and not provider.credential_ref:
            return ValidationOutcome(False, error=model_error(
                "PROVIDER_VALIDATION_FAILED", "the connection has no credential").error)
        try:
            secret = self.credential(provider)
        except SecretUnavailable:
            return ValidationOutcome(False, error=model_error(
                "PROVIDER_VALIDATION_FAILED", "the connection's credential cannot be read").error)
        return self.catalog.validate(provider, secret, model)

    def _record(self, model: RegisteredModel, provider: ModelProvider, outcome: ValidationOutcome,
                now: datetime, *, connection_scoped: bool = False) -> RegisteredModel | None:
        """Store the validation result on the model and connection it checked. Only the validation fields
        (`availability`, confirmed `capabilities`) are written, and only while the model still exists with the
        version and `enabled` read before the call and its connection is unchanged; otherwise the result is
        discarded (None) so it cannot re-enable, resurrect or overwrite a concurrent change."""
        result = availability("ready", now) if outcome.ok else availability("misconfigured", now, outcome.error)
        capabilities = None
        if outcome.ok and outcome.capabilities is not None:
            confirmed = [item for item in model.capabilities if item in outcome.capabilities]
            if confirmed != list(model.capabilities):
                capabilities = confirmed
        spec = self.catalog.spec(provider.provider_kind)
        if effective_availability(model.model_copy(update={"availability": result}), provider,
                                  spec).state == "disabled":
            result = availability("disabled", now)
        return self.store.record_validation(model, provider, result, capabilities,
                                            connection_scoped=connection_scoped)

    def validate_provider(self, provider_id: ProviderId) -> ValidationOutcome:
        """Connection check; the models of the connection get the result as their availability. A model's own
        misconfiguration (a failed `validate_model`, `details.scope = model`) is not a connection result: the
        connection check neither sets nor clears it, only `validate_model` does. The store decides that again on
        the current row (`connection_scoped`), so a model validation recorded during the check is kept (R14-1)."""
        provider = self._provider(provider_id)
        models = self._provider_models(provider_id)
        outcome, now = self._validate(provider, None), self.clock()
        for model in models:
            if not model_misconfigured(model):
                self._record(model, provider, outcome, now, connection_scoped=True)
        return outcome

    def validate_model(self, model_id: ModelId) -> ValidationOutcome:
        """Validate the model and its connection. The outcome is returned even when a concurrent change made
        it stale and it was not stored (see `_record`)."""
        model = self._model(model_id)
        provider = self._provider(model.provider_id)
        outcome = self._validate(provider, model)
        self._record(model, provider, outcome, self.clock())
        return outcome

    # Task defaults ---------------------------------------------------------------------------------------

    def _check_page_ocr(self, task_type: TaskType, model_id: ModelId, page_ocr: PageOcr | None) -> None:
        """The operator default of the page reading (contract 2.4) belongs to `layout_analysis` and must be one the
        default model's adapter declares it can take."""
        if page_ocr is None:
            return
        if task_type != TaskType.LAYOUT_ANALYSIS:
            raise model_error("INVALID_REQUEST", "page_ocr belongs to the layout_analysis task default",
                              task_type=task_type.value)
        if page_ocr.whole_document is not None:
            raise model_error("INVALID_REQUEST", "whether the whole-document parser is used is chosen for each document, "
                                                 "not by the operator's default")
        model = self._model(model_id)
        spec = self.catalog.spec(self._provider(model.provider_id).provider_kind)
        support = (spec.page_ocr.get(model.model_type) if spec is not None else None) or PageOcrSupport()
        problem = support.problem(force=page_ocr.ocr == "force", dpi=page_ocr.dpi)
        if problem is not None:
            raise model_error(problem[0], problem[1], model_id=model_id)

    def _check_task_default(self, task_type: TaskType, model_id: ModelId, fallback_model_ids: list[ModelId],
                            page_ocr: PageOcr | None) -> None:
        if fallback_model_ids and not supports_fallback(task_type):
            raise model_error("INVALID_REQUEST", "this task type takes no fallback models", task_type=task_type.value)
        ids = [model_id, *fallback_model_ids]
        if len(set(ids)) != len(ids):
            raise model_error("INVALID_REQUEST", "a model appears twice in the default and fallbacks")
        for item in ids:
            if not meets_task(self._model(item), task_type):
                raise model_error("MODEL_TYPE_MISMATCH", "model type or capabilities do not fit the task type",
                                  model_id=item, task_type=task_type.value)
        self._check_page_ocr(task_type, model_id, page_ocr)  # after the type: a wrong model is told as that

    def put_task_default(self, task_type: TaskType, model_id: ModelId, fallback_model_ids: list[ModelId],
                         actor: Actor, expected_updated_at: datetime | None,
                         page_ocr: PageOcr | None = None) -> TaskModelDefault:
        self._check_task_default(task_type, model_id, fallback_model_ids, page_ocr)
        default = TaskModelDefault(task_type=task_type, model_id=model_id, fallback_model_ids=fallback_model_ids,
                                   page_ocr=page_ocr, updated_by=actor, updated_at=self.clock())
        try:
            return self.store.put_task_defaults(default, expected_updated_at)
        except StoreError as error:
            raise _converted(error) from None

    def put_task_defaults(self, items: list[tuple], actor: Actor,
                          *, expected: dict[TaskType, datetime | None] | None = None
                          ) -> list[TaskModelDefault]:
        """Several task defaults at once: every item is checked first (`put_task_default`'s rules), then all are
        written in one transaction (compare-and-set on each stored `updated_at`); a failure keeps none. An item is
        `(task_type, model_id, fallback_model_ids)` with the operator default of the page reading (`PageOcr`) as an
        optional fourth element."""
        if len({item[0] for item in items}) != len(items):
            raise model_error("INVALID_REQUEST", "a task type appears twice")
        current = {item.task_type: item for item in self.store.get_task_defaults()}
        defaults = []
        for task_type, model_id, fallback_model_ids, *rest in items:
            page_ocr = rest[0] if rest else None
            self._check_task_default(task_type, model_id, fallback_model_ids, page_ocr)
            found = current.get(task_type)
            defaults.append((TaskModelDefault(task_type=task_type, model_id=model_id,
                                              fallback_model_ids=fallback_model_ids, page_ocr=page_ocr,
                                              updated_by=actor, updated_at=self.clock()),
                             (expected or {}).get(task_type, found.updated_at if found else None)))
        try:
            return self.store.put_task_defaults_all(defaults)
        except StoreError as error:
            raise _converted(error) from None

    def clear_task_default(self, task_type: TaskType, expected_updated_at: datetime) -> None:
        try:
            self.store.clear_task_default(task_type, expected_updated_at)
        except StoreError as error:
            raise _converted(error) from None

    def task_default(self, task_type: TaskType) -> TaskModelDefault | None:
        return next((item for item in self.store.get_task_defaults() if item.task_type == task_type), None)

    def options(self, task_type: TaskType) -> list[RegisteredModel]:
        """Models a user may pick for the task: right type and capabilities, enabled and ready (X-06 선택지)."""
        result = []
        for model in self.store.list_models(task_type=task_type):
            provider = self.store.get_provider(model.provider_id)
            spec = provider and self.catalog.spec(provider.provider_kind)
            if effective_availability(model, provider, spec).state == "ready":
                result.append(model)
        return result

