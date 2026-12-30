"""A new request and the document's work (contract 3.16): while a worker holds a job only cancel, pause and resume
are taken; work that only waits is replaced step by step, without paying again for what was already read."""
from datetime import timedelta

import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.publication import PublicationStatus
from indexer.contracts import IndexerError
from indexer.ingestion.errors import IngestionError

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, docx_bytes, memory_world, pdf_bytes, postgres_world

world = implementations(memory=memory_world, postgres=postgres_world)


def _jobs(w, document_id, kind):
    return [job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == kind]


def _reprocess(w, document_id, reason="user_request"):
    return w.ingestion.control.reprocess(context(USER), document_id, reason=reason)


def _published(w) -> str:
    document_id = w.upload(docx_bytes("본문"), name="a.docx").document_id
    w.run()
    return document_id


def _until_publish_waits(w, document_id, count):
    worker = w.ingestion.worker(owner="w")
    while len(_jobs(w, document_id, JobKind.PUBLISH)) < count:
        worker.run_once()


def test_a_held_job_refuses_a_reprocess_and_an_expired_lease_does_not(world):
    document_id = _published(world)
    _reprocess(world, document_id)
    record, _ = world.stores.jobs.claim("gone", timedelta(seconds=30))
    with pytest.raises(IngestionError) as refused:
        _reprocess(world, document_id, "operator")
    assert refused.value.error.code == "CONTROL_NOT_ALLOWED"
    assert world.stores.jobs.get(record.job_id).status == JobStatus.LEASED  # nothing of it was touched
    world.clock.advance(minutes=5)  # the worker is gone: its job only waits
    assert _reprocess(world, document_id, "operator")["accepted"]
    assert world.stores.jobs.get(record.job_id).status == JobStatus.CANCELLED


def test_discarding_leaves_a_claimed_job_alone(world):
    document_id = world.upload(docx_bytes("본문"), name="a.docx").document_id
    record, _ = world.stores.jobs.claim("w", timedelta(minutes=1))
    assert world.stores.jobs.discard_waiting([record.job_id], {"cancel_reason": "superseded"}) == 0
    assert world.stores.jobs.get(record.job_id).status == JobStatus.LEASED
    assert world.phase(document_id) is not None


def test_a_reprocess_discards_a_generation_that_waits_to_be_published(world):
    document_id = _published(world)
    before = world.stores.publication.generation_state(document_id).active_generation
    _reprocess(world, document_id)
    _until_publish_waits(world, document_id, 2)
    unpublished = _jobs(world, document_id, JobKind.PUBLISH)[-1]
    _reprocess(world, document_id, "operator")
    assert world.stores.jobs.get(unpublished.job_id).status == JobStatus.CANCELLED
    world.run()
    after = world.stores.publication.generation_state(document_id).active_generation
    assert after > unpublished.job.expected_generation > before
    assert not [m for m in world.stores.publication.list_for_document(document_id)
                if m.generation == unpublished.job.expected_generation and m.status == PublicationStatus.ACTIVE]


def test_the_first_pass_can_be_asked_again_while_it_only_waits(world):
    document_id = world.upload(docx_bytes("본문"), name="a.docx").document_id
    assert _reprocess(world, document_id)["accepted"]
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert all(job.payload.get("reprocess") is None for job in _jobs(world, document_id, JobKind.EXTRACT))


def test_a_replacing_reprocess_takes_over_the_pages_already_read(world):
    world.parser.pages = {1: "one", 2: "two"}
    document_id = _published_pdf(world)
    original, calls = world.parser.invoke, []

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:
            raise IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)
        return original(call, operation)

    world.parser.invoke = invoke
    world.parser.sent.clear()
    _reprocess(world, document_id)
    world.run()  # pages 1 read, page 2 failed once: the job waits for its retry
    assert _jobs(world, document_id, JobKind.EXTRACT)[-1].status == JobStatus.RETRY_WAIT
    _reprocess(world, document_id, "operator")
    world.run()
    assert [held for kind, held in world.parser.sent if kind == "pdf"] == [(1,), (2,)]  # page 1 was not sent again
    assert world.phase(document_id) == "basic_published"


def _published_pdf(w) -> str:
    from dataclasses import replace

    w.ingestion.runtime.settings = replace(w.ingestion.runtime.settings, layout_range_pages=1)
    document_id = w.upload(pdf_bytes("one", "two"), name="p.pdf").document_id
    w.run()
    return document_id
