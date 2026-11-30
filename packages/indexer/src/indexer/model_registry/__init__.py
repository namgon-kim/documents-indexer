"""Contract 1.10 model registration: providers, models, task defaults, validation and credential references."""
from indexer.model_registry.errors import ModelError, model_error
from indexer.model_registry.service import ModelRegistryService

__all__ = ["ModelError", "ModelRegistryService", "model_error"]
