"""Contract 4.1–4.2 basic publication (store side) and the worker loop's retry, failure and recovery paths
(group 1 I-05, I-10 basic part; appendix A case 36) on memory and PostgreSQL stores."""
from datetime import timedelta

import pytest
from indexer.contract.errors import make_error
from indexer.contract.ingestion import ApprovalState
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.publication import PublicationComponents, PublicationStatus
from indexer.ingestion.workers import assess
from indexer.ingestion.workers.context import JobContext
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import JobFence, NewJob

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context, docx_bytes, memory_world, pdf_bytes, postgres_world

world = implementations(memory=memory_world, postgres=postgres_world)
COMPONENTS = PublicationComponents(elements=True, datasets=False, entities=False, relations=False,
                                   evidence_coverage=True, capabilities=True, lineage=False)


def run_until(w, kind: JobKind):
    """Run jobs until the next job of `kind` is queued; return its lease without running it."""
    worker = w.ingestion.worker(owner="w")
    for _ in range(20):
        claimed = w.stores.jobs.claim("probe", w.ingestion.runtime.settings.lease_ttl, kinds=[kind])
        if claimed:
            return claimed
        worker.run_once()
    raise AssertionError(f"no {kind} job")


def test_4_2_commit_checks_approval_and_keeps_the_manifest_ready(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    record, fence = run_until(world, JobKind.PUBLISH)
    publication = world.stores.publication
    manifest = publication.prepare(document_id, record.job.expected_generation, COMPONENTS, fence)
    assert manifest.status == PublicationStatus.PREPARING
    assert publication.prepare(document_id, record.job.expected_generation, COMPONENTS, fence) == manifest
    ready = publication.mark_ready(manifest.publication_id, fence)
    assert ready.status == PublicationStatus.READY
    # a later assessment made the document pending: commit is refused, the manifest waits as `ready`
    state = world.stores.security.get_state(document_id)
    _force_security_state(world, document_id, state.model_copy(update={"approval_state": ApprovalState.PENDING}))
    with pytest.raises(StoreError) as error:
        publication.commit(document_id, manifest.publication_id, None, fence)
    assert error.value.code == "SECURITY_APPROVAL_REQUIRED"
    assert publication.get(manifest.publication_id).status == PublicationStatus.READY
    _force_security_state(world, document_id, state)
    with pytest.raises(StoreError) as error:
        publication.commit(document_id, manifest.publication_id, 7, fence)  # expected active differs
    assert error.value.code == "GENERATION_MISMATCH"
    active = publication.commit(document_id, manifest.publication_id, None, fence)
    assert active.status == PublicationStatus.ACTIVE and active.activated_at is not None
    assert publication.commit(document_id, manifest.publication_id, None, fence) == active  # idempotent
    with pytest.raises(StoreError) as error:
        publication.commit(document_id, manifest.publication_id, None, JobFence(record.job_id, 999))
    assert error.value.code == "STALE_WORKER"


def _force_security_state(w, document_id, state):
    """Test-only: set the approval state directly (deriving it is the security module's job, tested there)."""
    stores = w.stores
    if hasattr(stores.db, "table"):
        stores.db.table("security.states")[document_id] = state
        return
    with stores.db.transaction() as conn:
        stores.db.run(conn, "UPDATE {security}.states SET approval_state = %s WHERE document_id = %s",
                      (state.approval_state.value, document_id))


def test_case_36_publish_job_recovers_after_commit_and_waits_while_approval_is_pending(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    record, fence = run_until(world, JobKind.PUBLISH)
    world.stores.jobs.park(fence, JobStatus.QUEUED)
    state = world.stores.security.get_state(document_id)
    _force_security_state(world, document_id, state.model_copy(update={"approval_state": ApprovalState.PENDING}))
    assert world.run() == 0  # pending: the publish job is not leased
    _force_security_state(world, document_id, state)
    # the job commits, then "crashes" before recording success: its lease expires and it runs again
    record, fence = world.stores.jobs.claim("w", world.ingestion.runtime.settings.lease_ttl)
    ctx = JobContext(world.ingestion.runtime, record, fence, "w")
    manifest = world.stores.publication.prepare(document_id, record.job.expected_generation, COMPONENTS, fence)
    world.stores.publication.mark_ready(manifest.publication_id, fence)
    world.stores.publication.commit(document_id, manifest.publication_id, None, ctx.fence)
    world.clock.advance(minutes=10)
    world.run()
    publish = [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.PUBLISH]
    assert publish[0].status == JobStatus.SUCCEEDED and publish[0].job.attempt_count == 3
    assert world.phase(document_id) == "basic_published"


def test_second_generation_supersedes_the_first(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    world.run()
    models, publication = world.stores.models, world.stores.publication
    generation = models.issue_generation(document_id)
    lease = models.generation_leases.acquire((document_id, generation), "t", timedelta(minutes=1))
    units = models.list_source_units(document_id, 1)
    elements = models.list_elements(document_id, 1).items
    overview = models.get_overview(document_id, 1)
    coverage = models.get_evidence_coverage(document_id, 1)
    models.write_generation(
        document_id, generation, fencing_token=lease.fencing_token, source_units=units,
        elements=[element.model_copy(update={"generation": generation}) for element in elements],
        evidence_coverage={unit: [item.model_copy(update={"generation": generation}) for item in items]
                           for unit, items in coverage.items()},
        overview=overview.model_copy(update={"generation": generation, "capabilities": overview.capabilities
                                             .model_copy(update={"generation": generation})}),
        model_version=models.get_generation(document_id, 1).model_version)
    models.seal_generation(document_id, generation, lease.fencing_token)
    world.stores.jobs.enqueue(NewJob(JobKind.PUBLISH, document_id, "republish", 100, expected_generation=generation))
    world.run()
    manifests = publication.list_for_document(document_id)
    assert [m.status for m in manifests] == [PublicationStatus.SUPERSEDED, PublicationStatus.ACTIVE]
    assert manifests[1].base_generation == 1 and manifests[0].superseded_at is not None
    assert publication.generation_state(document_id).active_generation == generation == 2


def test_mark_ready_requires_a_sealed_generation_and_abort_ends_preparation(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    _record, fence = run_until(world, JobKind.PUBLISH)
    models = world.stores.models
    generation = models.issue_generation(document_id)
    lease = models.generation_leases.acquire((document_id, generation), "t", timedelta(minutes=1))
    models.write_generation(document_id, generation, fencing_token=lease.fencing_token,
                            model_version=models.get_generation(document_id, 1).model_version)
    publication = world.stores.publication
    manifest = publication.prepare(document_id, generation, COMPONENTS, fence)
    with pytest.raises(StoreError) as error:
        publication.mark_ready(manifest.publication_id, fence)
    assert error.value.code == "PUBLICATION_NOT_READY"
    assert publication.abort(manifest.publication_id, fence).status == PublicationStatus.ABORTED
    assert publication.abort(manifest.publication_id, fence).status == PublicationStatus.ABORTED


class _Unavailable(Exception):
    def __init__(self, code="DEPENDENCY_UNAVAILABLE"):
        super().__init__(code)
        self.error = make_error(code, "provider down")


def test_provider_errors_retry_with_backoff_then_fail_the_document(world):
    calls = []

    def invoke(call, operation):
        calls.append(call)
        raise _Unavailable()

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("text"), name="p.pdf").document_id
    world.run()
    extract = [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.EXTRACT]
    assert extract[0].status == JobStatus.RETRY_WAIT and world.phase(document_id) == "extracting"
    for _ in range(3):
        world.clock.advance(minutes=1)
        world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.phase == "failed" and state.failure.reason == "provider_unavailable"
    assert len(calls) == 3 and world.stores.jobs.get(extract[0].job_id).status == JobStatus.FAILED


def test_document_policy_without_a_usable_parser_fails_without_retry(world):
    def invoke(call, operation):
        raise _Unavailable("EXTERNAL_PROCESSING_DISABLED")

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("text"), name="p.pdf",
                               document_external_transfer="denied").document_id
    world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert state.failure.reason == "provider_unavailable" and state.failure.error.code == "EXTERNAL_PROCESSING_DISABLED"
    assert world.stores.documents.get_document(document_id).document.data_policy.external_transfer == "denied"


def test_lease_expiry_hands_the_job_to_another_worker(world):
    document_id = world.upload(docx_bytes("일반 본문")).document_id
    _record, fence = world.stores.jobs.claim("slow", world.ingestion.runtime.settings.lease_ttl)
    world.clock.advance(minutes=6)
    world.run()
    assert world.phase(document_id) == "basic_published"
    with pytest.raises(StoreError) as error:
        world.stores.documents.transition(document_id, "failed", expected={"inspecting"}, fence=fence)
    assert error.value.code in {"STALE_WORKER", "PHASE_MISMATCH"}
    with pytest.raises(StoreError) as error:
        world.stores.jobs.complete(fence)
    assert error.value.code == "STALE_WORKER"


def test_approval_racing_the_end_of_the_assessment_enqueues_one_extract(world):
    document_id = world.upload(docx_bytes("기밀 본문")).document_id
    world.ingestion.worker(owner="w").run_once()  # inspect
    record, fence = world.stores.jobs.claim("w", world.ingestion.runtime.settings.lease_ttl)
    ctx = JobContext(world.ingestion.runtime, record, fence, "w")
    units = world.stores.documents.list_source_units(document_id)
    content = assess.load_local_content(ctx, ctx.document())
    items, coverage = assess.assessment_items(document_id, ctx.document().document, units, content)
    world.ingestion.security.assess(document_id, items, trigger="upload", requested_by=USER, coverage=coverage)
    state = world.stores.security.get_state(document_id)
    world.ingestion.security.decide(context(ADMIN), document_id, state.approval_basis_assessment_ids,
                                    state.state_version, "approved", "ok")  # before the job finished
    assess.run(ctx)  # the job now sees `approved` and enqueues the same extract key
    world.run()
    kinds = [kind for kind, _ in world.jobs(document_id)]
    assert kinds.count("extract") == 1 and world.phase(document_id) == "basic_published"
