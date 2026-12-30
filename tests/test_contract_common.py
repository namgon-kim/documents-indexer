import pytest
from indexer.contract.base import canonical_hash
from indexer.contract.common import (
    AccessScope,
    Actor,
    DataPolicy,
    Permission,
    RequestContext,
    access_fingerprint,
    combine_policies,
    permissions_for,
)
from indexer.contract.errors import ErrorCategory, http_status, make_error
from pydantic import ValidationError


def context(role="user", user="u1", tags=("t",)):
    return RequestContext(actor=Actor(actor_type="user", user_id=user, role=role),
                          access_scope=AccessScope(access_tags=list(tags), scope_version="v1"),
                          data_policy=DataPolicy(external_transfer="allowed", policy_version="p1"))


def test_role_permissions_contract_1_7():
    assert permissions_for(Actor(actor_type="user", user_id="a", role="admin")) == frozenset(Permission)
    assert permissions_for(Actor(actor_type="user", user_id="m", role="manager")) == frozenset(Permission)
    assert permissions_for(Actor(actor_type="user", user_id="u", role="user")) == {
        Permission.DOCUMENT_UPLOAD, Permission.DOCUMENT_SEARCH}
    assert permissions_for(Actor(actor_type="system", system_component="indexer")) == frozenset()


def test_actor_and_context_validation():
    with pytest.raises(ValidationError):
        Actor(actor_type="user", user_id="u")
    with pytest.raises(ValidationError):
        Actor(actor_type="user", user_id="u", role="owner")
    with pytest.raises(ValidationError):
        AccessScope(scope_version="v")
    with pytest.raises(ValidationError):
        RequestContext(actor=Actor(actor_type="system", system_component="x"),
                       access_scope=AccessScope(document_ids=[], scope_version="v"),
                       data_policy=DataPolicy(external_transfer="allowed", policy_version="p"))


def test_unset_optional_fields_are_omitted_and_unknown_fields_ignored():
    actor = Actor.model_validate({"actor_type": "user", "user_id": "u", "role": "user", "future": 1})
    assert actor.to_contract() == {"actor_type": "user", "user_id": "u", "role": "user"}


def test_fingerprint_and_hash_are_order_and_normalization_stable():
    assert access_fingerprint(context(tags=("a", "b"))) == access_fingerprint(context(tags=("b", "a")))
    assert access_fingerprint(context(role="user")) != access_fingerprint(context(role="manager"))
    assert canonical_hash({"t": "가"}) == canonical_hash({"t": "가"})
    assert canonical_hash({"a": 1, "b": 2}) == canonical_hash({"b": 2, "a": 1})
    assert canonical_hash({"a": 1, "b": 2}).startswith("sha256:")


def test_policy_combination_and_error_status():
    allowed = DataPolicy(external_transfer="allowed", policy_version="1")
    denied = DataPolicy(external_transfer="denied", policy_version="1")
    assert combine_policies(allowed, denied) == "denied" and combine_policies(allowed) == "allowed"
    assert http_status(make_error("DOCUMENT_NOT_FOUND", "없음")) == 404
    assert http_status(make_error("PERMISSION_DENIED", "권한 없음")) == 403
    assert make_error("DEPENDENCY_UNAVAILABLE", "장애").retryable is True
    assert http_status(make_error("SIZE_LIMIT_EXCEEDED", "큼"), size_limit=True) == 413
    assert http_status(make_error("DUPLICATE_DOCUMENT", "중복", category=ErrorCategory.CONFLICT)) == 409
