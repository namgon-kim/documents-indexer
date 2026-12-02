"""API and web integration review (feat/api-web): reprocess policy, assessment and progress (R01, R02, R10, R13,
R17), the element view and source units before provision (R03, R09, R18) and the approval review view (R11).
Memory and PostgreSQL stores with the fake assessor and parser."""
import dataclasses
import json

from indexer.contract.jobs import JobKind
from indexer.ingestion.workers.context import JobContext

from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import ADMIN, context, docx_bytes
from tests.test_api_documents import api, first_element, published, world  # noqa: F401 (fixtures)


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
    from indexer.ingestion.routes import local
    from indexer.ingestion.workers import assess
    document_id = published(api, world)
    active = world.stores.models.generation_state(document_id).active_generation
    changed = tmp_path / "changed.docx"
    changed.write_bytes(docx_bytes("기밀 계약 조건"))  # an improved reader now finds this content
    calls = []

    def reader(path, document_format):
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


def test_element_view_of_a_dataset_table_checks_its_header_cells(api, world, monkeypatch):
    from indexer.contract.source_units import EvidenceKind
    document_id = api.upload(budget_xlsx(), name="budget.xlsx").json()["document_id"]
    world.run()
    table = _dataset_table(world, document_id)
    seen = _capture(world, monkeypatch)
    view = api.get(f"/v1/documents/{document_id}/elements/{table.element_id}")
    assert view.status_code == 200, view.text
    assert any(item.evidence_kind == EvidenceKind.TABLE_VALUE for item in seen)  # not the summary alone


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
