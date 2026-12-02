"""Operator settings of the API process, read from the environment only.

Model providers, credentials and defaults are not here: they are in the model registry (plan F-06), read by
reference. The ingestion jobs run in `ingest-worker` (`indexer.ingestion.cli`) and question runs in `run-worker`
(`indexer.agent.cli`), which take their own options.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path


def flag(key: str) -> bool:
    return os.getenv(key, "").lower() in {"1", "true", "yes"}


def base_path(value: str) -> str:
    """Public path prefix such as /ai/labs/app; empty when the app is served at the root."""
    value = value.strip().rstrip("/")
    if value and not re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", value):
        raise ValueError("PUBLIC_BASE_PATH must look like /path/to/app")
    return value


def _optional_path(key: str) -> Path | None:
    value = os.getenv(key, "")
    return Path(value).resolve() if value else None


@dataclass(frozen=True)
class Config:
    data_dir: Path
    access_key: str = ""
    dev_auth: bool = False
    frame_origins: tuple[str, ...] = ()
    public_origin: str = ""
    public_base_path: str = ""
    embed_secret: str = ""
    web_dir: Path = Path("apps/web/dist")
    # PostgreSQL connection (plan F-02). It may hold a password, so it is never shown or logged. Empty: the API
    # runs on memory stores (development only; nothing survives a restart and no worker sees the uploads).
    database_url: str = ""
    # Object store root of uploaded sources; `ingest-worker --objects-root` must point at the same directory.
    objects_dir: Path | None = None
    # Security assessment base instructions (its content hash is the version). The API only registers uploads
    # and controls documents, so it is optional here; `ingest-worker` requires it.
    base_instructions_file: Path | None = None
    secrets_dir: Path | None = None  # mounted credential files of the model registry (`credential_ref`)
    # Qdrant server of the dense channels (plan P-11). Empty with PostgreSQL: the lexical channel only.
    qdrant_url: str = ""
    # Question runs (plan 2.3): `run-worker` leases and executes them. With `inline_runs` the API executes runs
    # itself (development; always on with memory stores, which no worker can see). `run_wait_seconds` bounds
    # how long `POST /v1/runs` with `wait = true` waits for a worker before returning the current state.
    inline_runs: bool = False
    run_wait_seconds: float = 120.0
    # Development only (plan D-01): a JSON `RequestContext` the API injects into loopback requests that carry no
    # context. Refused unless `dev_auth`; production relies on a trusted front proxy (contract 10.1).
    dev_actor: str = ""

    @property
    def objects_root(self) -> Path:
        return self.objects_dir or self.data_dir / "objects"

    @property
    def secrets_root(self) -> Path:
        """Credential files of the model registry; the workers must be given the same directory (`--secrets-dir`)."""
        return self.secrets_dir or self.data_dir / "secrets"

    @classmethod
    def from_env(cls):
        return cls(
            data_dir=Path(os.getenv("DATA_DIR", "data")).resolve(),
            access_key=os.getenv("INDEXER_ACCESS_KEY", ""),
            dev_auth=flag("INDEXER_DEV_AUTH"),
            frame_origins=tuple(filter(None, os.getenv("ALLOWED_FRAME_ANCESTORS", "").split())),
            public_origin=os.getenv("PUBLIC_ORIGIN", ""),
            public_base_path=base_path(os.getenv("PUBLIC_BASE_PATH", "")),
            embed_secret=os.getenv("EMBED_SIGNING_SECRET", ""),
            web_dir=Path(os.getenv("WEB_DIR", "apps/web/dist")).resolve(),
            database_url=os.getenv("INDEXER_DATABASE_URL", ""),
            objects_dir=_optional_path("INDEXER_OBJECTS_DIR"),
            base_instructions_file=_optional_path("INDEXER_BASE_INSTRUCTIONS_FILE"),
            secrets_dir=_optional_path("INDEXER_SECRETS_DIR"),
            qdrant_url=os.getenv("INDEXER_QDRANT_URL", ""),
            inline_runs=flag("INDEXER_INLINE_RUNS"),
            run_wait_seconds=float(os.getenv("INDEXER_RUN_WAIT_SECONDS", "120")),
            dev_actor=os.getenv("INDEXER_DEV_ACTOR", ""),
        )
