"""Document endpoints of contract 10.2 (list, events 10.3, source units, regions, element view, reprocess 3.12,
tags and access tags 4.9) on memory and PostgreSQL stores with the fake assessor and parser."""
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from indexer.config import Config
from indexer.contract.common import Actor

from apps.api.main import create_app
from tests.support.api import Api, error_of, signed_in, sse, without_request_id
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, OTHER, USER, docx_bytes, memory_world, postgres_world
from tests.support.stores import change_events

world = implementations(memory=memory_world, postgres=postgres_world)
MANAGER = Actor(actor_type="user", user_id="m1", role="manager")


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def published(api, world, text="일반 본문입니다.", actor=USER) -> str:
    document_id = api.upload(docx_bytes(text), actor=actor).json()["document_id"]
    world.run()
    return document_id


def first_element(world, document_id):
    state = world.stores.models.generation_state(document_id)
    generation = state.active_generation or state.latest_generation
    return world.stores.models.list_elements(document_id, generation, limit=10).items[0]


def test_document_list_follows_the_progress_status_path(api, world):
    mine = published(api, world)
    pending = published(api, world, "기밀 계약 조건")
    listed = api.get("/v1/documents").json()
    by_id = {item["status"]["document_id"]: item for item in listed["items"]}
    assert set(by_id) == {mine, pending}
    assert by_id[mine]["document"]["tags"] == [] and by_id[mine]["status"]["searchable"] is True
    assert by_id[pending]["status"]["approval_state"] == "pending"
    assert api.get("/v1/documents", OTHER).json()["items"] == []  # nothing of another user, not even a count
    admin = {item["status"]["document_id"]: item for item in api.get("/v1/documents", ADMIN).json()["items"]}
    assert set(admin) == {mine, pending}
    assert "document" in admin[mine] and "document" not in admin[pending]  # status only without can_access


def test_document_events_resume_after_last_event_id(api, world):
    document_id = published(api, world)
    stream = api.get(f"/v1/documents/{document_id}/events")
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    events = sse(stream.text)
    ids = [event_id for event_id, _, _ in events]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    phases = [data["phase"] for _, name, data in events if name == "document.phase"]
    assert phases[-1] == "basic_published" and "inspecting" in phases
    assert any(name == "document.security" and data["approval_state"] == "not_required"
               for _, name, data in events)
    assert all("findings" not in data for _, _, data in events)
    resumed = sse(api.get(f"/v1/documents/{document_id}/events", **{"Last-Event-ID": str(ids[2])}).text)
    assert [event_id for event_id, _, _ in resumed] == ids[3:]
    error_of(api.get(f"/v1/documents/{document_id}/events", OTHER), 404, "DOCUMENT_NOT_FOUND")


def test_control_requests_are_document_control_events(api, world):
    document_id = api.upload(docx_bytes("본문")).json()["document_id"]
    api.send("POST", f"/v1/documents/{document_id}/pause")
    api.send("POST", f"/v1/documents/{document_id}/retry")
    controls = [event.data for event in world.stores.documents.list_events(document_id)
                if event.event == "document.control"]
    assert controls == [{"action": "pause", "accepted": True, "paused": True},
                        {"action": "retry", "accepted": False, "paused": True}]


def test_source_units_and_element_view_need_content_access(api, world):
    document_id = published(api, world)
    units = api.get(f"/v1/documents/{document_id}/source-units")
    assert units.status_code == 200 and units.json()["items"] and units.json()["continuation"]["has_more"] is False
    element = first_element(world, document_id)
    view = api.get(f"/v1/documents/{document_id}/elements/{element.element_id}")
    assert view.status_code == 200, view.text
    assert view.json()["element"]["element_id"] == element.element_id and "capabilities" in view.json()
    span = json.dumps({"kind": "char_span", "char_span": {"start": 0, "end": 2}})
    cut = api.get(f"/v1/documents/{document_id}/elements/{element.element_id}?range={span}").json()
    assert cut["element"]["text"] == element.text[:2]
    missing = api.get(f"/v1/documents/{uuid4()}/source-units", OTHER)
    hidden = api.get(f"/v1/documents/{document_id}/source-units", OTHER)
    assert without_request_id(hidden) == without_request_id(missing)
    error_of(api.get(f"/v1/documents/{document_id}/elements/{element.element_id}", OTHER), 404, "DOCUMENT_NOT_FOUND")
    error_of(api.get(f"/v1/documents/{document_id}/elements/nope"), 404, "EVIDENCE_NOT_FOUND")


def test_pending_document_content_is_for_the_review_path_only(api, world):
    document_id = published(api, world, "기밀 계약 조건")
    # The uploader sees the status, not the structured content (4.9 관리 경로).
    error_of(api.get(f"/v1/documents/{document_id}/source-units"), 404, "DOCUMENT_NOT_FOUND")
    assert api.get(f"/v1/documents/{document_id}/source-units", MANAGER).status_code == 200


def test_regions_are_not_available_yet(api, world):
    document_id = published(api, world)
    error = error_of(api.get(f"/v1/documents/{document_id}/regions"), 422, "CAPABILITY_UNAVAILABLE")
    assert error["category"] == "unsupported"
    error_of(api.get(f"/v1/documents/{document_id}/regions", OTHER), 404, "DOCUMENT_NOT_FOUND")
    error_of(api.get(f"/v1/documents/{document_id}/regions/r1/image"), 404, "EVIDENCE_NOT_FOUND")  # no such region


def test_reprocess_accepts_merges_and_refuses(api, world):
    document_id = published(api, world)
    first = api.send("POST", f"/v1/documents/{document_id}/reprocess", reason="user_request")
    assert first.status_code == 202, first.text
    assert first.json()["accepted"] is True and len(first.json()["job_ids"]) == 1
    merged = api.send("POST", f"/v1/documents/{document_id}/reprocess", reason="user_request")
    assert merged.json()["merged_into"] == first.json()["job_ids"][0]
    replaced = api.send("POST", f"/v1/documents/{document_id}/reprocess", reason="operator")
    assert replaced.status_code == 202, replaced.text  # 3.16: another request takes the place of the waiting one
    assert replaced.json()["job_ids"] != first.json()["job_ids"]
    assert world.stores.jobs.get(first.json()["job_ids"][0]).status == "cancelled"
    error_of(api.send("POST", f"/v1/documents/{document_id}/reprocess", reason="user_request", from_step="embed"),
             422, "CAPABILITY_UNAVAILABLE")
    error_of(api.send("POST", f"/v1/documents/{document_id}/reprocess", OTHER, reason="user_request"),
             404, "DOCUMENT_NOT_FOUND")
    before = world.stores.models.generation_state(document_id).active_generation
    world.run()
    after = world.stores.models.generation_state(document_id)
    assert after.active_generation > before
    assert api.get(f"/v1/documents/{document_id}/processing").json()["phase"] == "basic_published"
    changes = [(event.action, event.accepted) for event in change_events(world.stores.documents, document_id)]
    assert changes == [*[("reprocess", True)] * 3, *[("reprocess", False)] * 2]


def test_reprocess_of_a_pending_or_processing_document_is_refused(api, world):
    pending = published(api, world, "기밀 계약 조건")
    error_of(api.send("POST", f"/v1/documents/{pending}/reprocess", reason="user_request"),
             409, "SECURITY_APPROVAL_REQUIRED")
    processing = api.upload(docx_bytes("처리 중")).json()["document_id"]
    assert world.stores.jobs.claim("w", timedelta(minutes=1)) is not None  # a worker holds its job (3.16)
    error_of(api.send("POST", f"/v1/documents/{processing}/reprocess", reason="user_request"),
             409, "CONTROL_NOT_ALLOWED")


def test_tags_and_access_tags(api, world):
    processing = api.upload(docx_bytes("본문")).json()["document_id"]
    tagged = api.send("PUT", f"/v1/documents/{processing}/tags", tags=["계약", " 계약 ", "2024"])
    assert tagged.status_code == 200 and tagged.json() == {"document_id": processing, "tags": ["계약", "2024"]}
    error_of(api.send("PUT", f"/v1/documents/{processing}/access-tags", access_tags=["hr"]),
             409, "CONTROL_NOT_ALLOWED")  # 4.9 처리 중 접근 권한 변경
    world.run()
    changed = api.send("PUT", f"/v1/documents/{processing}/access-tags", access_tags=["hr"])
    assert changed.status_code == 200 and changed.json()["access_tags"] == ["hr"]
    error_of(api.send("PUT", f"/v1/documents/{processing}/tags", OTHER, tags=["x"]), 404, "DOCUMENT_NOT_FOUND")
    error_of(api.send("PUT", f"/v1/documents/{processing}/tags", tags=["x" * 70]), 422, "INVALID_REQUEST")
    actions = [(event.action, event.accepted) for event in change_events(world.stores.documents, processing)]
    assert actions == [("set_tags", True), ("set_access_tags", False), ("set_access_tags", True), ("set_tags", False)]
