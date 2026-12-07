"""PDF reading with the layout route only where the text layer cannot carry the page (issue #50): what is sent,
what is kept, partial failures and recovery, and control of a parser call that does not answer."""
import threading
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contracts import IndexerError
from indexer.ingestion.workers.layout_run import PROGRESS_KEY
from indexer.model_gateway.limits import ProviderLimiter
from indexer.parsing.contracts import ParserConfig, ParseRequest, call_timeout
from indexer.parsing.paddle_vl_adapter import PaddleVLParser
from indexer.parsing.upstage_adapter import UpstageParser

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    USER,
    context,
    memory_world,
    pdf_bytes,
    postgres_world,
    with_image,
    with_ruled_table,
)

world = implementations(memory=memory_world, postgres=postgres_world)


def _settings(w, **values):
    w.ingestion.runtime.settings = replace(w.ingestion.runtime.settings, **values)


def _elements(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    return w.stores.models.list_elements(document_id, generation).items


def _texts(w, document_id) -> list[str]:
    return [element.text for element in _elements(w, document_id) if element.text]


def _extract(w, document_id):
    return next(job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.EXTRACT)


def _layout(w, document_id) -> dict:
    return (_extract(w, document_id).progress or {})[PROGRESS_KEY]


# --- what is sent ----------------------------------------------------------------------------------------------


def test_a_text_pdf_is_read_locally_without_a_parser_call(world):
    document_id = world.upload(pdf_bytes("Alpha page", "Beta page"), name="t.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert world.parser.requests == [] and _texts(world, document_id) == ["Alpha page", "Beta page"]


def test_a_mixed_pdf_sends_only_the_image_and_keeps_the_text_in_reading_order(world):
    world.parser.figures = {1: "chart label"}
    data = with_image(pdf_bytes("Quarterly report", "Annex"), 1, box=(72, 400, 200, 100))
    document_id = world.upload(data, name="m.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    [request] = world.parser.requests
    assert request.format == "png" and request.page_numbers == (1,)  # the image alone, never the page or the file
    elements = _elements(world, document_id)
    assert [element.text for element in elements if element.text] == ["Quarterly report", "chart label", "Annex"]
    [figure] = [element for element in elements if element.text == "chart label"]
    location = figure.source_locations[0]
    assert location.page_number == 1
    # The parser's box inside the image (0.1-0.9 × 0.1-0.2) placed in the image's box on the page.
    left, top = 72 / 612, (792 - 500) / 792
    assert location.bbox.x0 == pytest.approx(left + 0.1 * 200 / 612)
    assert location.bbox.y0 == pytest.approx(top + 0.1 * 100 / 792)


def test_an_image_drawn_on_many_pages_is_read_once_and_placed_on_each(world):
    world.parser.figures = {1: "company logo"}
    data = with_image(with_image(pdf_bytes("First", "Second"), 1), 2)
    document_id = world.upload(data, name="r.pdf").document_id
    world.run()
    [request] = world.parser.requests
    assert request.page_numbers == (1, 2)
    pages = [element.source_locations[0].page_number for element in _elements(world, document_id)
             if element.text == "company logo"]
    assert pages == [1, 2]


def test_scanned_and_ruled_pages_are_read_whole_in_ranges_on_their_source_pages(world):
    _settings(world, layout_range_pages=2)
    world.parser.pages = {2: "scan two", 3: "scan three", 4: "scan four", 6: "table page"}
    data = with_ruled_table(pdf_bytes("one", "", "", "", "five", "table text"), 6)
    document_id = world.upload(data, name="s.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert [request.page_numbers for request in world.parser.requests] == [(2, 3), (4,), (6,)]
    assert [request.format for request in world.parser.requests] == ["pdf"] * 3
    by_page = {element.source_locations[0].page_number: element.text for element in _elements(world, document_id)}
    assert by_page == {1: "one", 2: "scan two", 3: "scan three", 4: "scan four", 5: "five", 6: "table page"}


def test_a_scan_with_a_text_layer_is_read_whole_not_twice(world):
    world.parser.pages = {1: "scanned words"}
    data = with_image(pdf_bytes("scanned words"), 1, box=(0, 0, 612, 792))  # the image covers the page
    document_id = world.upload(data, name="o.pdf").document_id
    world.run()
    assert [request.format for request in world.parser.requests] == ["pdf"]
    assert _texts(world, document_id) == ["scanned words"]


# --- partial failure and recovery ------------------------------------------------------------------------------


def test_a_failed_unit_is_read_again_without_reading_the_units_already_read(world):
    world.parser.pages = {2: "scan two", 4: "scan four"}
    calls = []
    original = world.parser.invoke

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:  # the parser answers the second unit with an invalid result once
            raise IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)
        return original(call, operation)

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("one", "", "three", ""), name="p.pdf").document_id
    world.run()
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    assert _layout(world, document_id)["failures"] == {"pages-4-4": 1}
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert [request.page_numbers for request in world.parser.requests] == [(2,), (4,)]  # page 2 was not read again
    assert "scan four" in _texts(world, document_id)


def test_a_range_that_keeps_failing_is_split_and_only_the_bad_page_is_lost(world):
    _settings(world, layout_range_pages=3)
    world.parser.pages = {2: "scan two", 3: "scan three"}
    original = world.parser._parse

    def parse(request):
        if 3 in (request.page_numbers or ()):
            world.parser.requests.append(request)
            raise IndexerError("PARSE_RESPONSE_INVALID", "bad page", 502)
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert world.phase(document_id) in ("basic_published", "held_for_review")
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-3-3"] and "pages-2-2" in state["results"]
    sent = [request.page_numbers for request in world.parser.requests]
    assert sent[:2] == [(2, 3), (2, 3)] and (2,) in sent and sent.count((3,)) == 2
    assert "scan two" in _texts(world, document_id)
    coverage = world.stores.security.get_state(document_id).assessment_coverage
    assert coverage.state == "partial"


def test_the_last_attempt_records_unread_units_as_failed_instead_of_failing_the_document(world):
    _settings(world, layout_unit_attempts=5)  # more than the job's attempts (3)
    world.parser.figures = {}
    calls = []

    def invoke(call, operation):
        calls.append(call)
        raise IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)

    world.parser.invoke = invoke
    data = with_image(pdf_bytes("Quarterly report"), 1)
    document_id = world.upload(data, name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert len(calls) == 3
    assert world.phase(document_id) == "basic_published"  # published with the gap, not failed
    state = _layout(world, document_id)
    assert len(state["failed"]) == 1 and state["failed"][0].startswith("image-")
    assert _texts(world, document_id) == ["Quarterly report"]


def test_an_unreachable_provider_is_retried_without_counting_against_the_units(world):
    def invoke(call, operation):
        raise IndexerError("PARSER_CONNECTION_FAILED", "down", 503)

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("text", ""), name="p.pdf").document_id
    world.run()
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    state = _layout(world, document_id)
    assert state["failures"] == {} and state["failed"] == [] and state["last_error"] == "PARSER_CONNECTION_FAILED"


# --- control of a call that does not answer --------------------------------------------------------------------


class _Hanging:
    """A parser call that blocks until `release` is set; `started` is set when it begins."""

    def __init__(self, w):
        self.started, self.release = threading.Event(), threading.Event()
        self.original, self.w = w.parser.invoke, w

    def __call__(self, call, operation):
        self.started.set()
        self.release.wait(10)
        return self.original(call, operation)


def _while_hanging(w, action):
    """Run the worker once while `action(hanging)` runs as soon as the parser call started."""
    hanging = _Hanging(w)
    w.parser.invoke = hanging
    thread = threading.Thread(target=lambda: (hanging.started.wait(10), action(hanging)))
    thread.start()
    w.ingestion.worker(owner="w").run_once()
    thread.join(10)
    return hanging


def _to_extract(w, document_id):
    worker = w.ingestion.worker(owner="w")
    while _extract_or_none(w, document_id) is None:
        worker.run_once()


def _extract_or_none(w, document_id):
    return next((job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.EXTRACT),
                None)


def test_pause_lets_the_call_in_flight_finish_and_resume_never_sends_it_again(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    seen = {}

    def pause(hanging):
        seen["while_running"] = world.ingestion.control.pause(context(USER), document_id).pause_state
        hanging.release.set()  # the parser answers after the pause

    hanging = _while_hanging(world, pause)
    assert seen["while_running"] == "stopping"  # the job still finishes its call
    assert _extract(world, document_id).status == JobStatus.PAUSED
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.paused and view.pause_state == "stopped"
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-2-2"] and state["left_behind"] == []  # its result was kept
    world.parser.invoke = hanging.original
    world.ingestion.control.resume(context(USER), document_id)
    world.run()
    assert world.phase(document_id) == "basic_published" and "scan two" in _texts(world, document_id)
    assert len(world.parser.requests) == 1  # nothing was sent twice


def test_pause_then_resume_while_the_call_runs_ends_with_the_document_processed(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)

    def pause_and_resume(hanging):
        world.ingestion.control.pause(context(USER), document_id)
        world.ingestion.control.resume(context(USER), document_id)
        hanging.release.set()

    hanging = _while_hanging(world, pause_and_resume)
    world.parser.invoke = hanging.original
    world.run()
    assert world.phase(document_id) == "basic_published", (_extract(world, document_id).job.error, _layout(world, document_id).get("last_error"), _layout(world, document_id).get("left_behind"))
    assert not world.ingestion.control.status(context(USER), document_id).paused


def test_delete_while_the_call_runs_leaves_nothing_and_drops_the_late_result(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    hanging = _while_hanging(world, lambda hanging: world.ingestion.control.cancel(context(USER), document_id))
    assert _extract(world, document_id).status == JobStatus.CANCELLED
    hanging.release.set()
    world.parser.invoke = hanging.original
    world.run()
    assert world.phase(document_id) == "deleted"
    assert world.stores.objects.list_keys(f"documents/{document_id}") == []


def test_a_stopping_worker_finishes_its_call_and_hands_the_job_back(world):
    world.parser.pages = {2: "scan two", 4: "scan four", 6: "scan six"}
    document_id = world.upload(pdf_bytes("one", "", "three", "", "five", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    original = world.parser.invoke
    worker = world.ingestion.worker(owner="stopping")
    calls = []

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:  # the process is told to stop while the second unit is read
            worker.stopping.set()
        return original(call, operation)

    world.parser.invoke = invoke
    worker.run_once()
    assert _extract(world, document_id).status == JobStatus.QUEUED
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-2-2", "pages-4-4"] and state["left_behind"] == []
    world.parser.invoke = original
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert [request.page_numbers for request in world.parser.requests] == [(2,), (4,), (6,)]


def test_a_call_past_its_deadline_is_left_behind_and_never_sent_again(world):
    _settings(world, layout_call_deadline_seconds=0.05)
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    hanging = _while_hanging(world, lambda hanging: None)
    hanging.release.set()
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-2-2"] and state["last_error"] == "DEADLINE_EXCEEDED"
    assert state["left_behind"][-1]["reason"] == "deadline"
    assert _extract(world, document_id).status == JobStatus.SUCCEEDED  # the gap is recorded, the rest goes on


def test_a_parser_timeout_is_not_sent_again_nor_split(world):
    _settings(world, layout_range_pages=2)
    sent = []

    def parse(request):
        sent.append(request.page_numbers)
        raise IndexerError("PARSER_SYNC_TIMEOUT", "timeout", 503)

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    world.run()
    assert sent == [(2, 3)]  # the parser may still be running it: not again, not page by page
    assert _layout(world, document_id)["failed"] == ["pages-2-3"]


def test_an_attempt_that_ended_inside_a_call_does_not_send_it_again(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    from indexer.ingestion.workers import extract
    from indexer.ingestion.workers.context import JobContext

    def crash(call, operation):  # the worker dies while the parser runs the request
        raise SystemExit()

    world.parser.invoke = crash
    with pytest.raises(SystemExit):
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)
    stores.jobs.reclaim_expired()
    world.parser.invoke = type(world.parser).invoke.__get__(world.parser)
    world.run()
    assert world.parser.requests == []  # started, never seen completed: not sent again
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-2-2"] and state["last_error"] == "REMOTE_SUBMISSION_UNKNOWN"


def test_the_status_tells_the_parser_calls_while_the_extraction_runs(world):
    world.parser.pages = {2: "scan two", 4: "scan four"}
    document_id = world.upload(pdf_bytes("one", "", "three", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    original = world.parser.invoke
    seen = {}
    calls = []

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:
            seen["view"] = world.ingestion.control.status(context(USER), document_id)
        return original(call, operation)

    world.parser.invoke = invoke
    world.run()
    progress = seen["view"].extraction
    assert (progress.units, progress.done, progress.failed, progress.waiting) == (2, 1, 0, 1)
    assert progress.calling_since is not None and progress.last_progress_at is not None
    events = [event.data for event in world.stores.documents.list_events(document_id)
              if event.event == "document.extraction"]
    assert events and events[-1]["done"] == 2
    assert world.ingestion.control.status(context(USER), document_id).extraction is None  # finished


# --- adapters and the gateway ----------------------------------------------------------------------------------


def test_parser_calls_separate_connecting_from_reading():
    timeout = call_timeout(120, 900)
    assert (timeout.read, timeout.connect) == (120, 10)
    assert call_timeout(None, 900).read == 900 and call_timeout(2000, 900).read == 900


def test_paddle_tells_an_unreachable_parser_from_a_bad_response(tmp_path):
    path = tmp_path / "page.pdf"
    path.write_bytes(b"%PDF-1.4")

    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(refuse)) as client, pytest.raises(IndexerError) as error:
        PaddleVLParser(ParserConfig("paddle_vl", "http://parser", ""), client).parse(ParseRequest(path, "pdf"))
    assert error.value.code == "PARSER_CONNECTION_FAILED"


def test_upstage_reads_an_image_unit_synchronously(tmp_path):
    path = tmp_path / "figure.png"
    path.write_bytes(b"png")
    seen = []

    def respond(request):
        seen.append((str(request.url), request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"elements": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        UpstageParser(ParserConfig("upstage", "https://example.test/v1", "key"), client).parse(
            ParseRequest(path, "png", page_count=1, timeout_seconds=60))
    assert seen == [("https://example.test/v1/document-digitization", 60)]


def test_the_gateway_limiter_does_not_send_a_timed_out_parser_call_again():
    calls = []

    def operation():
        calls.append(1)
        raise IndexerError("PARSER_SYNC_TIMEOUT", "timeout", 503)

    with pytest.raises(IndexerError):
        ProviderLimiter(sleep=lambda seconds: None).run("parser", operation)
    assert calls == [1]  # adapters turn timeouts into their own error: one call, the job decides the retry


# --- limits of Office image analysis, applied to PDF images ----------------------------------------------------


def test_an_image_is_read_within_the_parsers_image_timeout(world):
    world.parser.image_timeout_seconds = 12  # read by the layout route from the parser, as PaddleOCR-VL has it
    original = world.parser.invoke

    def invoke(call, operation):
        return original(call, lambda adapter: operation(SimpleNamespace(parser=lambda: SimpleNamespace(
            parse=adapter.parser().parse, image_timeout_seconds=12))))

    world.parser.invoke = invoke
    world.upload(with_image(pdf_bytes("text", ""), 1), name="p.pdf")
    world.run()
    assert sorted((request.format, request.timeout_seconds) for request in world.parser.requests) == [
        ("pdf", 600.0), ("png", 12)]


def test_images_beyond_the_image_limit_are_not_sent_and_stay_visible_as_failed(world, monkeypatch):
    from indexer.ingestion.routes import layout
    monkeypatch.setattr(layout, "MAX_IMAGES", 1)
    world.parser.figures = {1: "first figure", 2: "second figure"}
    data = with_image(with_image(pdf_bytes("one", "two"), 1, shade=10), 2, shade=200)  # two distinct images
    document_id = world.upload(data, name="p.pdf").document_id
    world.run()
    assert [request.page_numbers for request in world.parser.requests] == [(1,)]
    assert "first figure" in _texts(world, document_id) and "second figure" not in _texts(world, document_id)


def test_pages_sent_again_stop_at_the_retry_page_limit(world):
    _settings(world, layout_range_pages=2, layout_retry_pages=1)
    sent = []

    def parse(request):
        sent.append(request.page_numbers)
        raise IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    # Sending the range again would resend 2 pages (limit 1): it is split; page 2 is resent once, page 3 is not.
    assert sent == [(2, 3), (2,)]
    assert sorted(_layout(world, document_id)["failed"]) == ["pages-2-2", "pages-3-3"]


def test_a_call_that_ended_with_an_unexpected_error_is_not_counted_as_still_running(world):
    def parse(request):  # e.g. a parser refusing its own settings before any request is sent
        raise ValueError("PARSER_API_KEY를 설정해 주세요")

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    world.run()
    state = _layout(world, document_id)
    assert state["running"] is None and state["failed"] == []  # the operator can fix it and the retry reads it


def test_a_tiny_stretched_background_image_does_not_send_the_page(world):
    data = with_image(pdf_bytes("page text"), 1, size=4, box=(0, 0, 612, 792))
    document_id = world.upload(data, name="p.pdf").document_id
    world.run()
    assert world.parser.requests == [] and _texts(world, document_id) == ["page text"]
