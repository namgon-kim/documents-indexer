"""Building the gateway for a process entrypoint (plan 2.3: `api`, `run-worker`, `ingest-worker`).

Credentials are read by reference only (`credential_ref`, plan F-06): environment variables and, when a directory
is given, mounted files. Callers outside `model_registry`/`model_gateway` never touch adapters or secrets.
"""
from pathlib import Path

import httpx

from indexer.model_gateway.adapters import ProviderAdapters
from indexer.model_gateway.gateway import ModelGateway
from indexer.model_gateway.policy import store_document_policies
from indexer.model_registry.secrets import (
    EnvironmentSecretProvider,
    MountedFileSecretProvider,
    SchemeSecretProvider,
)
from indexer.model_registry.service import ModelRegistryService


def build_gateway(registry_store, documents, *, secrets_dir: Path | None = None,
                  client: httpx.Client | None = None) -> ModelGateway:
    """`registry_store`: a `ModelRegistryStore`; `documents`: the `DocumentStore` the document policies come from."""
    providers, writer = [EnvironmentSecretProvider()], None
    if secrets_dir is not None:
        writer = MountedFileSecretProvider(secrets_dir)  # credentials entered in the settings API land here
        providers.append(writer)
    adapters = ProviderAdapters(client or httpx.Client())
    registry = ModelRegistryService(registry_store, adapters, SchemeSecretProvider(*providers), secret_writer=writer)
    return ModelGateway(registry, adapters, store_document_policies(documents))
