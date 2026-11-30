"""Contract 1.1 identifiers and 1.7 actors, permissions and request context."""
from enum import StrEnum
from typing import Literal, NewType

from pydantic import model_validator

from indexer.contract.base import ContractModel, canonical_hash

DocumentId = NewType("DocumentId", str)
CollectionId = NewType("CollectionId", str)
UserId = NewType("UserId", str)
Generation = NewType("Generation", int)
ElementId = NewType("ElementId", str)
RegionId = NewType("RegionId", str)
SourceUnitId = NewType("SourceUnitId", str)
RepresentationId = NewType("RepresentationId", str)
JobId = NewType("JobId", str)
PublicationId = NewType("PublicationId", str)
SnapshotId = NewType("SnapshotId", str)
RunId = NewType("RunId", str)
ConversationId = NewType("ConversationId", str)
SecurityAssessmentId = NewType("SecurityAssessmentId", str)
SecurityDecisionId = NewType("SecurityDecisionId", str)
ProviderId = NewType("ProviderId", str)
ModelId = NewType("ModelId", str)
AttemptId = NewType("AttemptId", str)
OverrideId = NewType("OverrideId", str)
ReviewItemId = NewType("ReviewItemId", str)
CheckId = NewType("CheckId", str)
ToolCallId = NewType("ToolCallId", str)
EntityId = NewType("EntityId", str)
RelationId = NewType("RelationId", str)
DatasetId = NewType("DatasetId", str)
# Agent run internal objects (unique inside a run, used with the RunId, 1.1)
GoalId = NewType("GoalId", str)
RequirementId = NewType("RequirementId", str)
EvidenceId = NewType("EvidenceId", str)
ActionId = NewType("ActionId", str)
ClaimId = NewType("ClaimId", str)
CitationId = NewType("CitationId", str)


class Role(StrEnum):
    ADMIN = "admin"
    MANAGER = "manager"
    USER = "user"


class Permission(StrEnum):
    DOCUMENT_UPLOAD = "document_upload"
    DOCUMENT_SEARCH = "document_search"
    DOCUMENT_APPROVAL = "document_approval"
    OTHER_DOCUMENT_ACCESS = "other_document_access"
    OTHER_DOCUMENT_DOWNLOAD = "other_document_download"


_MANAGING = frozenset(Permission)
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: _MANAGING,
    Role.MANAGER: _MANAGING,
    Role.USER: frozenset({Permission.DOCUMENT_UPLOAD, Permission.DOCUMENT_SEARCH}),
}


class Actor(ContractModel):
    actor_type: Literal["user", "system"]
    user_id: UserId | None = None
    role: Role | None = None
    system_component: str | None = None

    @model_validator(mode="after")
    def _check_kind(self):
        if self.actor_type == "user" and (not self.user_id or self.role is None):
            raise ValueError("user actor requires user_id and role")
        if self.actor_type == "system" and not self.system_component:
            raise ValueError("system actor requires system_component")
        return self


class AccessScope(ContractModel):
    collection_ids: list[CollectionId] | None = None
    document_ids: list[DocumentId] | None = None
    access_tags: list[str] | None = None
    scope_version: str

    @model_validator(mode="after")
    def _not_all_omitted(self):
        if self.collection_ids is None and self.document_ids is None and self.access_tags is None:
            raise ValueError("access_scope must set at least one condition")
        return self


class DataPolicy(ContractModel):
    external_transfer: Literal["allowed", "denied"]
    policy_version: str


def combine_policies(*policies: DataPolicy) -> Literal["allowed", "denied"]:
    """More restrictive wins (contract 1.7)."""
    return "denied" if any(p.external_transfer == "denied" for p in policies) else "allowed"


class RequestContext(ContractModel):
    actor: Actor
    access_scope: AccessScope
    data_policy: DataPolicy

    @model_validator(mode="after")
    def _user_actor(self):
        if self.actor.actor_type != "user":
            raise ValueError("request actor must be a user")
        return self


def access_fingerprint(context: RequestContext) -> str:
    scope = context.access_scope
    return canonical_hash({
        "user_id": context.actor.user_id, "role": context.actor.role,
        "scope": {"collection_ids": sorted(scope.collection_ids) if scope.collection_ids is not None else None,
                  "document_ids": sorted(scope.document_ids) if scope.document_ids is not None else None,
                  "access_tags": sorted(scope.access_tags) if scope.access_tags is not None else None,
                  "scope_version": scope.scope_version},
        "data_policy": {"external_transfer": context.data_policy.external_transfer,
                        "policy_version": context.data_policy.policy_version},
    })


def permissions_for(actor: Actor) -> frozenset[Permission]:
    """The only role→permission mapping; feature checks use permissions, never roles (contract 1.7)."""
    return ROLE_PERMISSIONS[actor.role] if actor.actor_type == "user" and actor.role else frozenset()


