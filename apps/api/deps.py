"""What the routers share: the services `create_app` wired, and the sign-in and settings access checks."""
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Request
from indexer.access import has_permission, not_found_error
from indexer.agent.service import AgentService
from indexer.config import Config
from indexer.contract.common import DocumentId, Permission, RequestContext
from indexer.ingestion.assembly import Ingestion
from indexer.ingestion.errors import IngestionError
from indexer.model_registry import ModelRegistryService
from indexer.security import SecurityServiceError
from pydantic import BaseModel, ConfigDict

from apps.api.auth import Auth

# `SecurityAssessmentSettings.base_instructions_version` of an API started without the base instructions file.
BASE_NOT_LOADED = "not-loaded"


@dataclass
class Services:
    config: Config
    auth: Auth
    ingestion: Ingestion
    agent: AgentService
    models: ModelRegistryService | None
    inline_runs: bool
    runner: str


def services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(services)]


def signed_in(request: Request) -> None:
    """A login session or an embed token (`Auth.require`)."""
    services(request).auth.require(request)


def settings_access(request: Request) -> None:
    """Contract 10.1 settings access check: a login session, not an embed token (`Auth.require_settings`)."""
    services(request).auth.require_settings(request)


def require_permission(context: RequestContext, *permissions: Permission) -> None:
    """Feature permission (contract 1.8): `PERMISSION_DENIED` only when none of `permissions` is held."""
    from indexer.access import permission_denied_error

    if not any(has_permission(context, permission) for permission in permissions):
        raise SecurityServiceError(permission_denied_error())


def document_id(value: Any) -> DocumentId:
    return DocumentId(str(value))


def not_found() -> IngestionError:
    return IngestionError(not_found_error())


class Body(BaseModel):
    """Request bodies of 10.2: `context` is read by the request-context dependency (it may be absent only when
    the development context is injected)."""
    model_config = ConfigDict(extra="forbid")
    context: dict[str, Any] | None = None
