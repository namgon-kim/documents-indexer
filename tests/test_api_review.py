"""API and web integration review (feat/api-web): reprocess policy, assessment and progress (R01, R02, R10, R13,
R17), the element view and source units before provision (R03, R09, R18) and the approval review view (R11).
Memory and PostgreSQL stores with the fake assessor and parser."""
import dataclasses
import json

from indexer.contract.jobs import JobKind
from indexer.ingestion.workers.context import JobContext

from tests import test_api_documents as documents
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import ADMIN, context, docx_bytes, use_mode

world, api = documents.world, documents.api  # the document endpoint fixtures (memory and PostgreSQL)
first_element, published = documents.first_element, documents.published


def _jobs(world, document_id, kind):
    return [record for record in world.stores.jobs.list_for_document(document_id) if record.job.job_kind == kind]


# --- R01, R17, R10: the requester's policy, the reprocess priority and its progress ----------------------------


def test_reprocess_runs_under_the_combined_policy_of_its_requests(api, world):
    document_id = published(api, world)
    control = world.ingestion.control
    first = control.reprocess(context(policy="allowed"), document_id, reason="user_request")
    merged = control.reprocess(context(policy="denied"), document_id, reason="user_request")
    assert merged["merged_into"] == first["job_ids"][0]
    job = world.stores.jobs.get(first["job_ids"][0])
    assert job.payload["data_policy"]["external_transfer"] == "denied"  # the merge keeps the stricter policy
    record = world.stores.documents.get_document(document_id)
    assert record.document.data_policy.external_transfer == "allowed"
    seen = JobContext(world.ingestion.runtime, job, None, "t").processing_document(record)
    assert seen.data_policy.external_transfer == "denied"  # every model call of the reprocess
    assert control.status(context(), document_id).reprocess.state == "waiting"
    world.run()
    [publish] = [item for item in _jobs(world, document_id, JobKind.PUBLISH) if item.job.parent_job_id == job.job_id]
    assert publish.payload["data_policy"]["external_transfer"] == "denied"
    assert job.job.priority == publish.job.priority == 100  # R17: a reprocess stays a reprocess
    view = api.get("/v1/documents").json()["items"][0]["status"]
    assert view["searchable"] is True and view["reprocess"]["state"] == "completed"
    states = [event.data["state"] for event in world.stores.documents.list_events(document_id)
              if event.event == "document.reprocess"]
    assert "running" in states and states[-1] == "completed"


# --- R02, R13: a reprocess reads the source again and assesses what changed before publishing -------------------


def test_reprocess_assesses_changed_content_before_publishing(api, world, tmp_path, monkeypatch):
    use_mode(world.stores, "content")  # checks before provision are the content mode's (3.13 #51)
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import assess
    document_id = published(api, world)
    active = world.stores.models.generation_state(document_id).active_generation
    changed = tmp_path / "changed.docx"
    changed.write_bytes(docx_bytes("기밀 계약 조건"))  # an improved reader now finds this content
    calls = []

    def reader(path, document_format, reading=None):
        calls.append(path)
        return local.read_local(changed, document_format)

    monkeypatch.setattr(assess, "read_local", reader)
    world.ingestion.control.reprocess(context(), document_id, reason="operator")
    world.run()
    assert calls  # R13: the source was read again, not the content stored by the first pass
    triggers = [item.trigger for item in world.stores.security.list_assessments(document_id)]
    assert "reprocess" in triggers  # only the changed content, not a whole re-assessment
    assert triggers.count("upload") == 1
    state = world.ingestion.control.status(context(), document_id)
    assert state.approval_state == "pending" and state.reprocess.state == "approval_required"
    assert world.stores.models.generation_state(document_id).active_generation == active  # not published


def test_reprocess_without_changes_assesses_nothing(api, world):
    document_id = published(api, world)
    before = len(world.stores.security.list_assessments(document_id))
    world.ingestion.control.reprocess(context(), document_id, reason="operator")
    world.run()
    assert len(world.stores.security.list_assessments(document_id)) == before
    assert world.ingestion.control.status(context(), document_id).reprocess.state == "completed"


# --- R03, R09: the element view checks what it returns and applies the range ----------------------------------


def _dataset_table(world, document_id):
    state = world.stores.models.generation_state(document_id)
    return next(item for item in world.stores.models.list_elements(
        document_id, state.active_generation, element_type="table").items
        if item.extension and item.extension.data.get("representation") == "dataset")


def _capture(world, monkeypatch):
    security = world.ingestion.security
    original, seen = security.ensure_assessed, []

    def check(document_id, items, *args, **kwargs):
        seen.extend(items)
        return original(document_id, items, *args, **kwargs)
    monkeypatch.setattr(security, "ensure_assessed", check)
    return seen


def test_element_view_of_a_dataset_table_is_checked_by_the_table_items(api, world, monkeypatch):
    use_mode(world.stores, "content")  # checks before provision are the content mode's (3.13 #51)
    from indexer.security.elements import element_check_items
    document_id = api.upload(budget_xlsx(), name="budget.xlsx").json()["document_id"]
    world.run()
    table = _dataset_table(world, document_id)
    seen = _capture(world, monkeypatch)
    view = api.get(f"/v1/documents/{document_id}/elements/{table.element_id}")
    assert view.status_code == 200, view.text
    # #61: the table's check items (its whole content, assessed when it was built), not the summary alone
    assert seen == element_check_items(table) and all(world.ingestion.security.assessed(document_id, seen))


def test_element_view_refuses_a_range_it_cannot_apply(api, world):
    document_id = published(api, world)
    element = first_element(world, document_id)
    nodes = json.dumps({"kind": "nodes", "node_ids": ["n1"]})
    refused = api.get(f"/v1/documents/{document_id}/elements/{element.element_id}?range={nodes}")
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "CAPABILITY_UNAVAILABLE"
    rows = json.dumps({"kind": "row_range", "row_range": {"start_row": 0, "end_row": 1}})
    text = api.get(f"/v1/documents/{document_id}/elements/{element.element_id}?range={rows}")
    assert text.status_code == 422  # a text element has no rows: never the whole element instead


# --- R18: labels taken from the source pass the pre-provision check ---------------------------------------------


def test_source_unit_labels_from_the_source_are_checked(api, world, monkeypatch):
    document_id = api.upload(budget_xlsx(), name="budget.xlsx").json()["document_id"]
    world.run()
    security = world.ingestion.security
    original = security.ensure_assessed

    def withhold(document_id_, items, *args, **kwargs):
        found = original(document_id_, items, *args, **kwargs)
        return dataclasses.replace(found, statuses=tuple(
            "withheld" if "예산" in str(item.content) else status
            for item, status in zip(items, found.statuses, strict=True)))
    monkeypatch.setattr(security, "ensure_assessed", withhold)
    units = api.get(f"/v1/documents/{document_id}/source-units").json()["items"]
    assert units and all(unit.get("label") is None for unit in units)  # the sheet name did not pass
    review = api.get(f"/v1/documents/{document_id}/source-units", ADMIN)
    assert review.status_code == 200


# --- R11: the approval review view is one consistent read --------------------------------------------------------


def test_approval_review_view_is_read_consistently(api, world, monkeypatch):
    from tests.test_api_documents import MANAGER
    document_id = published(api, world, "기밀 계약 조건")
    store = world.ingestion.security._security
    original, calls = store.get_state, []

    def moving(document_id_):  # a new record lands between the first two reads
        state = original(document_id_)
        calls.append(state.state_version)
        return state.model_copy(update={"state_version": state.state_version + 1}) if len(calls) == 2 else state
    monkeypatch.setattr(store, "get_state", moving)
    detail = api.get(f"/v1/documents/{document_id}/security", MANAGER).json()
    assert len(calls) >= 4  # read again after the version moved
    shown = {item["assessment_id"] for item in detail["assessments"]}
    assert set(detail["state"]["approval_basis_assessment_ids"]) <= shown


# --- Round 2 ------------------------------------------------------------------------------------------------------


def test_a_merge_target_that_started_meanwhile_refuses_the_request(api, world, monkeypatch):  # R01-1
    from datetime import timedelta
    document_id = published(api, world)
    control, jobs = world.ingestion.control, world.stores.jobs
    first = control.reprocess(context(), document_id, reason="user_request")
    original = jobs.update_waiting_payload

    def claimed_first(job_id, payload):  # a worker leases the job between the check and the merge
        jobs.claim("worker", timedelta(minutes=5))
        return original(job_id, payload)
    monkeypatch.setattr(jobs, "update_waiting_payload", claimed_first)
    refused = api.send("POST", f"/v1/documents/{document_id}/reprocess", reason="user_request")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "CONTROL_NOT_ALLOWED"
    extracts = [item.job_id for item in _jobs(world, document_id, JobKind.EXTRACT)
                if item.payload.get("reprocess") is not None]
    assert extracts == first["job_ids"]  # no second reprocess beside the running one


def test_items_are_judged_by_the_assessment_records(api, world):  # R02-1
    from indexer.contract.source_units import EvidenceKind
    from indexer.security import AssessmentItem, assessment_value, make_item
    document_id = published(api, world)
    [assessment] = world.stores.security.list_assessments(document_id)
    target = assessment.target.items[0]
    recorded = AssessmentItem(target.source_range, target.evidence_kind, target.content_hash, subject=target.subject)
    changed = make_item(target.source_range, target.evidence_kind,
                        assessment_value(EvidenceKind.BODY_TEXT, text="바뀐 본문입니다."), subject=target.subject)
    # per record (target: range and subject, kind; hash), whatever the page or sheet coverage
    assert world.ingestion.security.assessed(document_id, [recorded, changed]) == [True, False]


def test_a_rejected_reprocess_ends(api, world, tmp_path, monkeypatch):  # R10-1
    use_mode(world.stores, "content")  # checks before provision are the content mode's (3.13 #51)
    from indexer.access import is_processing
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import assess
    document_id = published(api, world)
    changed = tmp_path / "changed.docx"
    changed.write_bytes(docx_bytes("기밀 계약 조건"))
    monkeypatch.setattr(assess, "read_local", lambda path, fmt, reading=None: local.read_local(changed, fmt))
    world.ingestion.control.reprocess(context(), document_id, reason="operator")
    world.run()
    assert world.ingestion.control.status(context(), document_id).reprocess.state == "approval_required"
    state = world.stores.security.get_state(document_id)
    decided = api.send("POST", f"/v1/documents/{document_id}/security/decisions", ADMIN,
                       assessment_ids=state.approval_basis_assessment_ids,
                       expected_state_version=state.state_version, decision="rejected", reason="거부")
    assert decided.status_code == 200, decided.text
    status = world.ingestion.control.status(context(), document_id)
    assert status.reprocess.state == "rejected"
    assert not is_processing(world.ingestion.control.facts(document_id))  # nothing left waiting
    assert any(event.event == "document.reprocess" and event.data["state"] == "rejected"
               for event in world.stores.documents.list_events(document_id))


def test_source_units_check_access_again_after_the_label_check(api, world, monkeypatch):  # R18-1
    document_id = api.upload(budget_xlsx(), name="budget.xlsx").json()["document_id"]
    world.run()
    security = world.ingestion.security
    original = security.ensure_assessed

    def deleted_meanwhile(document_id_, items, *args, **kwargs):
        found = original(document_id_, items, *args, **kwargs)
        world.ingestion.control.cancel(context(), document_id_)  # the document is deleted during the check
        return found
    monkeypatch.setattr(security, "ensure_assessed", deleted_meanwhile)
    response = api.get(f"/v1/documents/{document_id}/source-units")
    assert response.status_code == 404


def test_a_reprocess_cancelled_for_another_reason_is_not_rejected(api, world, tmp_path, monkeypatch):  # R24
    use_mode(world.stores, "content")  # checks before provision are the content mode's (3.13 #51)
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import assess
    document_id = published(api, world)
    changed = tmp_path / "changed.docx"
    changed.write_bytes(docx_bytes("기밀 계약 조건"))
    monkeypatch.setattr(assess, "read_local", lambda path, fmt, reading=None: local.read_local(changed, fmt))
    world.ingestion.control.reprocess(context(), document_id, reason="operator")
    world.run()
    held = [item.job_id for item in world.stores.jobs.list_for_document(document_id)
            if item.payload.get("reprocess") is not None and item.status.value == "queued"]
    world.stores.jobs.cancel_jobs(held)  # ended for another reason before any decision
    state = world.stores.security.get_state(document_id)
    api.send("POST", f"/v1/documents/{document_id}/security/decisions", ADMIN,
             assessment_ids=state.approval_basis_assessment_ids, expected_state_version=state.state_version,
             decision="rejected", reason="거부")
    assert world.ingestion.control.status(context(), document_id).reprocess.state == "cancelled"


# --- Round 6: approval decisions under the document locks; one read of a model and its connection -----------------


def _pending(api, world) -> str:
    document_id = api.upload(docx_bytes("기밀 계약 조건"), name="기밀.docx").json()["document_id"]
    world.run()
    return document_id


def test_a_decision_and_a_publish_do_not_deadlock(api, world):  # R28
    import threading
    import time

    import pytest
    db = world.stores.db
    if not hasattr(db, "one"):
        pytest.skip("the memory database runs one transaction at a time")
    document_id = _pending(api, world)
    state = world.stores.security.get_state(document_id)
    locked, results = threading.Event(), {}

    def publish_like():  # a publish commit: processing row first, then the security state (shared)
        try:
            with db.transaction() as conn:
                world.stores.documents.get_processing_state(document_id, lock=True)
                locked.set()
                time.sleep(0.5)
                db.one(conn, "SELECT 1 FROM {security}.states WHERE document_id = %s FOR SHARE", (document_id,))
            results["publish"] = True
        except Exception as error:  # noqa: BLE001 - the race outcome is what the test checks
            results["publish"] = error

    def decide():
        locked.wait(5)
        try:
            results["decide"] = world.ingestion.security.decide(
                context(ADMIN), document_id, state.approval_basis_assessment_ids, state.state_version,
                "approved", "확인")
        except Exception as error:  # noqa: BLE001
            results["decide"] = error
    threads = [threading.Thread(target=publish_like), threading.Thread(target=decide)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert not any(thread.is_alive() for thread in threads), "a transaction still waits"
    assert set(results) == {"publish", "decide"}, results  # both ran to the end
    assert results["publish"] is True and not isinstance(results["decide"], Exception), results
    assert results["decide"].approval_state == "approved"


def test_a_decision_is_judged_again_on_the_locked_document(api, world, monkeypatch):  # R29
    from indexer.contract.common import AccessScope
    from indexer.security.service import SecurityServiceError
    document_id = _pending(api, world)
    world.stores.documents.set_access_tags(document_id, ["hr"], ADMIN)
    approver = context(ADMIN).model_copy(update={"access_scope": AccessScope(
        collection_ids=["c1"], scope_version="s1", access_tags=["hr"])})
    state = world.stores.security.get_state(document_id)
    documents_store = world.stores.documents
    original = documents_store.lock_for_change

    def moved_first(document_id_):  # the access tags change after the first check, before the decision locks
        documents_store.set_access_tags(document_id_, ["finance"], ADMIN)
        return original(document_id_)
    monkeypatch.setattr(documents_store, "lock_for_change", moved_first)
    try:
        world.ingestion.security.decide(approver, document_id, state.approval_basis_assessment_ids,
                                        state.state_version, "approved", "확인")
        raise AssertionError("an approver outside the document's scope decided")
    except SecurityServiceError as error:
        assert error.error.code == "DOCUMENT_NOT_FOUND"
    assert world.stores.security.get_state(document_id).approval_state == "pending"
