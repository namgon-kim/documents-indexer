"""Secret provider interface (plan F-06 인증 정보; contract 1.10 `credential_ref`, 4.7, 10.2).

The registry stores only `credential_ref`. A secret provider resolves the reference to the value at call time.
The secret store product is undecided (contract 13.1, plan F-06 확인 필요), so this module defines one
interface and the environment-variable / mounted-file implementation the plan names as option (가).

Reference forms: `env:NAME` (environment variable) and `file:NAME` (a file `NAME` under the mounted
directory). Values never appear in `repr`, `str`, exception messages or logs; only references do.
"""
import logging
import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from indexer.observability import log_event

LOG = logging.getLogger("indexer.model_registry.secrets")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class Secret:
    """A credential value that does not print itself. Call `reveal()` only at the provider call boundary."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(****)"

    __str__ = __repr__

    def __eq__(self, other) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(("secret", self._value))

    def __reduce__(self):
        raise TypeError("secrets are not serializable")


class SecretUnavailable(Exception):
    """The reference cannot be resolved. The message names the reference, never a value."""

    def __init__(self, credential_ref: str, reason: str):
        super().__init__(f"credential {credential_ref!r} is unavailable: {reason}")
        self.credential_ref, self.reason = credential_ref, reason


class SecretProvider(Protocol):
    def resolve(self, credential_ref: str) -> Secret:
        """Raises `SecretUnavailable` when the reference is unknown or has no value."""


class SecretWriter(Protocol):
    def store(self, name: str, value: str) -> str:
        """Store `value` under a new reference made from `name` and return that `credential_ref`. Every stored
        value gets its own reference (a replaced credential never overwrites the one an earlier connection
        version refers to)."""

    def discard(self, credential_ref: str) -> None:
        """Remove a stored credential (a replaced one once its replacement is confirmed, or a new one whose
        registration failed). A connection version that still refers to it then fails `SecretUnavailable`."""


def _split(credential_ref: str) -> tuple[str, str]:
    scheme, _, name = credential_ref.partition(":")
    if not scheme or not NAME.fullmatch(name):
        raise SecretUnavailable(credential_ref, "malformed reference")
    return scheme, name


class EnvironmentSecretProvider:
    """`env:NAME` → the environment variable `NAME`. Read only."""

    scheme = "env"

    def __init__(self, environ: Mapping[str, str] | None = None):
        self._environ = os.environ if environ is None else environ

    def resolve(self, credential_ref: str) -> Secret:
        scheme, name = _split(credential_ref)
        value = self._environ.get(name) if scheme == self.scheme else None
        if not value:
            raise SecretUnavailable(credential_ref, "not set")
        return Secret(value)


class MountedFileSecretProvider:
    """`file:NAME` → the file `root/NAME` (for example a mounted secret volume). Also writable for
    credentials entered through the registry."""

    scheme = "file"

    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, credential_ref: str) -> Path:
        scheme, name = _split(credential_ref)
        if scheme != self.scheme:
            raise SecretUnavailable(credential_ref, "unsupported scheme")
        return self.root / name

    def resolve(self, credential_ref: str) -> Secret:
        try:
            value = self._path(credential_ref).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError:
            raise SecretUnavailable(credential_ref, "not readable") from None
        if not value:
            raise SecretUnavailable(credential_ref, "empty")
        return Secret(value)

    def reference(self, name: str) -> str:
        if not NAME.fullmatch(name):
            raise ValueError("secret name is invalid")
        return f"{self.scheme}:{name}"

    def store(self, name: str, value: str) -> str:
        if not value:
            raise ValueError("secret value is empty")
        reference = self.reference(f"{name}-{secrets.token_hex(8)}")  # one reference per stored value
        path = self._path(reference)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".secret-", dir=self.root)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(value)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return reference

    def discard(self, credential_ref: str) -> None:
        """Best effort: a file that cannot be removed is logged by its reference (never its value) and left;
        the registration it belongs to is already decided and must not be reported as failed."""
        try:
            self._path(credential_ref).unlink(missing_ok=True)
        except SecretUnavailable:
            pass
        except OSError as error:
            log_event(LOG, "a credential was not removed", logging.WARNING, credential_ref=credential_ref,
                      error_type=type(error).__name__)


class SchemeSecretProvider:
    """Dispatch by reference scheme to one provider per scheme."""

    def __init__(self, *providers):
        self._providers = {provider.scheme: provider for provider in providers}

    def resolve(self, credential_ref: str) -> Secret:
        scheme, _ = _split(credential_ref)
        provider = self._providers.get(scheme)
        if provider is None:
            raise SecretUnavailable(credential_ref, "unsupported scheme")
        return provider.resolve(credential_ref)
