"""PDF pages read by the parser in ranges with each drawn image sent alone for OCR (issue #50): what is sent, how
the readings are placed, partial failures and recovery, and control of a parser call that does not answer."""
import threading
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contracts import IndexerError
from indexer.ingestion.workers.layout_run import PROGRESS_KEY
from indexer.model_gateway.limits import ProviderLimiter
from indexer.parsing.contracts import ParserConfig, ParseRequest, ParseResult, call_timeout
from indexer.parsing.paddle_vl_adapter import PaddleVLParser
from indexer.parsing.upstage_adapter import UpstageParser

from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, memory_world, pdf_bytes, postgres_world, with_image

world = implementations(memory=memory_world, postgres=postgres_world)
BAD = IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)  # the parser answered, with an error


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


def _sent(w, kind="pdf"):
    """Source pages of each PDF sent, or the gray shade of each image sent alone."""
    return [held for sent_kind, held in w.parser.sent if sent_kind == kind]


def _failing(w, error=BAD):
    """Every parser call fails with `error`; returns the list of page numbers sent."""
    sent = []

    def parse(request):
        sent.append(w.parser.held(request)[1])
        raise error

    w.parser._parse = parse
    return sent


# --- what is sent and how it is placed -------------------------------------------------------------------------


def test_pages_are_read_by_the_parser_in_ranges_on_their_source_pages(world):
    _settings(world, layout_range_pages=2)
    world.parser.pages = {1: "one", 2: "scan two", 3: "three", 4: "scan four", 5: "five"}
    document_id = world.upload(pdf_bytes("one", "", "three", "", "five"), name="r.pdf").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [(1, 2), (3, 4), (5,)] and _sent(world, "png") == []
    by_page = {element.source_locations[0].page_number: element.text for element in _elements(world, document_id)}
    assert by_page == world.parser.pages


def test_a_drawn_image_is_sent_alone_for_ocr_and_placed_in_its_box(world):
    world.parser.pages = {1: "Quarterly report", 2: "Annex"}
    world.parser.figures = {128: "chart label"}  # the shade `with_image` draws
    data = with_image(pdf_bytes("Quarterly report", "Annex"), 1, box=(72, 400, 200, 100))
    document_id = world.upload(data, name="m.pdf").document_id
    world.run()
    assert _sent(world) == [(1, 2)] and _sent(world, "png") == [128]
    elements = _elements(world, document_id)
    assert [element.text for element in elements if element.text] == ["Quarterly report", "chart label", "Annex"]
    [figure] = [element for element in elements if element.text == "chart label"]
    location = figure.source_locations[0]
    assert location.page_number == 1
    # The OCR's box inside the image (0.1-0.9 × 0.1-0.2) placed in the image's box on the page.
    left, top = 72 / 612, (792 - 500) / 792
    assert location.bbox.x0 == pytest.approx(left + 0.1 * 200 / 612)
    assert location.bbox.y0 == pytest.approx(top + 0.1 * 100 / 792)


def test_a_figure_the_parser_found_keeps_its_text_and_the_ocr_is_added_next_to_it(world):
    world.parser.figures = {128: "label read by ocr"}
    original = world.parser._parse
    image_box = [{"x": 72 / 612, "y": 292 / 792}, {"x": 272 / 612, "y": 292 / 792},
                 {"x": 272 / 612, "y": 392 / 792}, {"x": 72 / 612, "y": 392 / 792}]

    def parse(request):
        if request.format != "pdf":
            return original(request)
        world.parser.requests.append(request)
        return ParseResult("upstage", [
            {"page": 1, "category": "paragraph", "content": {"text": "Body", "html": ""}},
            {"page": 1, "category": "figure", "content": {"text": "label read by parser", "html": ""},
             "coordinates": image_box}], {})

    world.parser._parse = parse
    data = with_image(pdf_bytes("Body"), 1, box=(72, 400, 200, 100))
    document_id = world.upload(data, name="f.pdf").document_id
    world.run()
    # An overlap places the OCR; it does not make the two readings the same content: neither is dropped.
    assert _texts(world, document_id) == ["Body", "label read by parser", "label read by ocr"]


def test_an_image_drawn_on_many_pages_is_read_once_and_placed_on_each(world):
    world.parser.pages = {1: "First", 2: "Second"}
    world.parser.figures = {128: "company logo"}
    data = with_image(with_image(pdf_bytes("First", "Second"), 1), 2)
    document_id = world.upload(data, name="r.pdf").document_id
    world.run()
    assert _sent(world, "png") == [128]
    pages = [element.source_locations[0].page_number for element in _elements(world, document_id)
             if element.text == "company logo"]
    assert pages == [1, 2]


def test_a_scan_image_and_a_tiny_image_are_not_sent_alone(world):
    world.parser.pages = {1: "scanned words", 2: "page text"}
    data = with_image(pdf_bytes("scanned words", "page text"), 1, box=(0, 0, 612, 792))  # covers the page
    data = with_image(data, 2, size=4, box=(0, 0, 612, 792))  # a stretched 4px background
    document_id = world.upload(data, name="o.pdf").document_id
    world.run()
    assert _sent(world) == [(1,), (2,)] and _sent(world, "png") == []  # the scan in its own range
    assert [request.ocr for request in world.parser.requests] == ["force", "auto"]
    assert _texts(world, document_id) == ["scanned words", "page text"]


# --- partial failure and recovery ------------------------------------------------------------------------------


def test_a_failed_unit_is_read_again_without_reading_the_units_already_read(world):
    _settings(world, layout_range_pages=2)
    world.parser.pages = {1: "one", 2: "two", 3: "three", 4: "four"}
    calls = []
    original = world.parser.invoke

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:
            raise BAD
        return original(call, operation)

    world.parser.invoke = invoke
    document_id = world.upload(pdf_bytes("one", "two", "three", "four"), name="p.pdf").document_id
    world.run()
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    assert _layout(world, document_id)["failures"] == {"pages-3-4": 1}
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [(1, 2), (3, 4)]  # pages 1-2 were not read again
    assert _texts(world, document_id) == ["one", "two", "three", "four"]


def test_a_range_that_keeps_failing_is_split_and_only_the_bad_page_is_lost(world):
    _settings(world, layout_range_pages=3)
    world.parser.pages = {1: "one", 2: "two", 3: "three"}
    original = world.parser._parse

    def parse(request):
        held = world.parser.held(request)
        if 3 in held[1]:
            world.parser.sent.append(held)
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("one", "two", ""), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-3-3"] and sorted(state["results"]) == ["pages-1-1", "pages-2-2"]
    assert _sent(world) == [(1, 2, 3), (1, 2, 3), (1,), (2,), (3,), (3,)]
    assert _texts(world, document_id) == ["one", "two"]  # the scanned page 3 is a failed page


def test_the_last_attempt_records_unread_units_as_failed_instead_of_failing_the_document(world):
    _settings(world, layout_unit_attempts=5)  # more than the job's attempts (3)
    sent = _failing(world)
    document_id = world.upload(with_image(pdf_bytes("Quarterly report"), 1), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert len(sent) == 6  # the page and the image, once per job attempt
    # built with its gaps, not failed; the failed image is a supplement the quality gate's ratio leaves out, so
    # the page's one failed region of two (not over the policy's half) does not hold it
    assert world.phase(document_id) == "basic_published"
    state = _layout(world, document_id)
    assert state["failed"][0] == "pages-1-1" and state["failed"][1].startswith("image-")
    generation = _extract(world, document_id).result["generation"]
    texts = [element.text for element in world.stores.models.list_elements(document_id, generation).items
             if element.text]
    assert texts == ["Quarterly report"]  # the page's own text layer


def test_an_unreachable_provider_is_retried_without_counting_against_the_units(world):
    _failing(world, IndexerError("PARSER_CONNECTION_FAILED", "down", 503))
    document_id = world.upload(pdf_bytes("text", ""), name="p.pdf").document_id
    world.run()
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    state = _layout(world, document_id)
    assert state["failures"] == {} and state["failed"] == [] and state["last_error"] == "PARSER_CONNECTION_FAILED"


def test_a_parser_timeout_is_not_sent_again_nor_split(world):
    _settings(world, layout_range_pages=2)
    sent = _failing(world, IndexerError("PARSER_SYNC_TIMEOUT", "timeout", 503))
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    world.run()
    assert sent == [(1, 2), (3,)]  # the parser may still be running them: not again, not page by page
    assert _layout(world, document_id)["failed"] == ["pages-1-2", "pages-3-3"]


def test_an_attempt_that_ended_inside_a_call_does_not_send_it_again(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    from indexer.ingestion.workers import extract
    from indexer.ingestion.workers.context import JobContext

    def crash(request):  # the worker dies while the parser runs the request it received
        threading.Event().wait(0.2)  # long enough for the job to record it as sent
        raise SystemExit()

    world.parser._parse = crash
    with pytest.raises(SystemExit):
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)
    stores.jobs.reclaim_expired()
    world.parser._parse = type(world.parser)._parse.__get__(world.parser)
    world.run()
    assert world.parser.requests == []  # started, never seen completed: not sent again
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-1-2"] and state["last_error"] == "REMOTE_SUBMISSION_UNKNOWN"


def test_a_call_that_ended_with_an_unexpected_error_is_not_counted_as_still_running(world):
    _failing(world, ValueError("PARSER_API_KEY를 설정해 주세요"))  # refused before any request is sent
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    world.run()
    state = _layout(world, document_id)
    assert state["running"] is None and state["failed"] == []  # the operator can fix it and the retry reads it


def test_pages_sent_again_stop_at_the_retry_page_limit(world):
    _settings(world, layout_range_pages=2, layout_retry_pages=1)
    sent = _failing(world)
    document_id = world.upload(pdf_bytes("one", "", ""), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    # Sending the range again would resend 2 pages (limit 1): it is split and page 1 takes the one page allowed;
    # pages 2 and 3, and page 1 once more, would exceed it.
    assert sent == [(1, 2), (3,), (1,)]
    assert sorted(_layout(world, document_id)["failed"]) == ["pages-1-1", "pages-2-2", "pages-3-3"]


# --- control of a call that does not answer --------------------------------------------------------------------


class _Hanging:
    """A parser that received the request and does not answer until `release` is set; `started` is set when the
    request reached it."""

    def __init__(self, w):
        self.started, self.release = threading.Event(), threading.Event()
        self.original = w.parser._parse

    def __call__(self, request):
        self.started.set()
        self.release.wait(10)
        return self.original(request)


def _while_hanging(w, action):
    """Run the worker once while `action(hanging)` runs as soon as the parser call started."""
    hanging = _Hanging(w)
    w.parser._parse = hanging
    thread = threading.Thread(target=lambda: (hanging.started.wait(10), action(hanging)))
    thread.start()
    w.ingestion.worker(owner="w").run_once()
    thread.join(10)
    return hanging


def _to_extract(w, document_id):
    worker = w.ingestion.worker(owner="w")
    while next((job for job in w.stores.jobs.list_for_document(document_id)
                if job.job.job_kind == JobKind.EXTRACT), None) is None:
        worker.run_once()


def test_pause_lets_the_call_in_flight_finish_and_resume_never_sends_it_again(world):
    world.parser.pages = {1: "one", 2: "scan two"}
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
    assert list(state["results"]) == ["pages-1-2"] and state["left_behind"] == []  # its result was kept
    world.parser._parse = hanging.original
    world.ingestion.control.resume(context(USER), document_id)
    world.run()
    assert world.phase(document_id) == "basic_published" and "scan two" in _texts(world, document_id)
    assert len(world.parser.requests) == 1  # nothing was sent twice


def test_pause_then_resume_while_the_call_runs_ends_with_the_document_processed(world):
    world.parser.pages = {1: "one", 2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)

    def pause_and_resume(hanging):
        world.ingestion.control.pause(context(USER), document_id)
        world.ingestion.control.resume(context(USER), document_id)
        hanging.release.set()

    hanging = _while_hanging(world, pause_and_resume)
    world.parser._parse = hanging.original
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert not world.ingestion.control.status(context(USER), document_id).paused


def test_delete_while_the_call_runs_leaves_nothing_and_drops_the_late_result(world):
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    hanging = _while_hanging(world, lambda hanging: world.ingestion.control.cancel(context(USER), document_id))
    assert _extract(world, document_id).status == JobStatus.CANCELLED
    hanging.release.set()
    world.parser._parse = hanging.original
    world.run()
    assert world.phase(document_id) == "deleted"
    assert world.stores.objects.list_keys(f"documents/{document_id}") == []


def test_a_stopping_worker_finishes_its_call_and_hands_the_job_back(world):
    _settings(world, layout_range_pages=2)
    world.parser.pages = {1: "one", 2: "scan two", 3: "three", 4: "scan four", 5: "five", 6: "scan six"}
    document_id = world.upload(pdf_bytes("one", "", "three", "", "five", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    original = world.parser._parse
    worker = world.ingestion.worker(owner="stopping")

    def parse(request):
        if len(world.parser.sent) == 1:  # the process is told to stop once the second unit reached the parser
            worker.stopping.set()
            threading.Event().wait(0.1)
        return original(request)

    world.parser._parse = parse
    worker.run_once()
    assert _extract(world, document_id).status == JobStatus.QUEUED
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-1-2", "pages-3-4"] and state["left_behind"] == []
    world.parser._parse = original
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [(1, 2), (3, 4), (5, 6)]


def test_a_call_past_its_deadline_after_sending_is_left_behind_and_never_sent_again(world):
    _settings(world, layout_call_deadline_seconds=0.05)
    world.parser.pages = {2: "scan two"}
    document_id = world.upload(pdf_bytes("one", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    hanging = _while_hanging(world, lambda hanging: None)
    hanging.release.set()
    state = _layout(world, document_id)
    assert state["failed"] == ["pages-1-2"] and state["last_error"] == "DEADLINE_EXCEEDED"
    assert state["left_behind"][-1]["reason"] == "deadline"
    assert _extract(world, document_id).status == JobStatus.SUCCEEDED  # the gap is recorded, the rest goes on


def test_a_call_still_waiting_for_its_turn_is_withdrawn_unsent_and_sent_later(world):
    _settings(world, layout_call_deadline_seconds=0.05)
    world.parser.pages = {1: "one"}
    original = world.parser.invoke
    turn = threading.Event()

    def busy(call, operation):  # the provider's concurrency cap is full: the request waits for its turn
        turn.wait(10)
        return original(call, operation)

    world.parser.invoke = busy
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    world.run()
    turn.set()  # the turn comes after the job stopped waiting: the withdrawn request does not go out
    assert world.parser.requests == []
    state = _layout(world, document_id)
    assert state["failed"] == [] and state["failures"] == {}  # nothing was sent: nothing to hold against it
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    world.parser.invoke = original
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published" and _sent(world) == [(1,)]


def test_the_status_tells_the_parser_calls_while_the_extraction_runs(world):
    _settings(world, layout_range_pages=2)
    world.parser.pages = {1: "one", 2: "scan two", 3: "three", 4: "scan four"}
    document_id = world.upload(pdf_bytes("one", "", "three", ""), name="p.pdf").document_id
    _to_extract(world, document_id)
    original = world.parser._parse
    seen = {}

    def parse(request):  # the second request has gone out and waits for its answer
        if len(world.parser.sent) == 1:
            seen["view"] = world.ingestion.control.status(context(USER), document_id)
        return original(request)

    world.parser._parse = parse
    world.run()
    progress = seen["view"].extraction
    assert (progress.units, progress.done, progress.failed, progress.waiting) == (2, 1, 0, 1)
    assert progress.calling_since is not None and progress.last_progress_at is not None
    events = [event.data for event in world.stores.documents.list_events(document_id)
              if event.event == "document.extraction"]
    assert events and events[-1]["done"] == 2
    assert world.ingestion.control.status(context(USER), document_id).extraction is None  # finished


# --- the rules of Office image analysis, applied to PDF images -------------------------------------------------


def test_an_image_is_read_within_the_parsers_image_timeout(world):
    world.parser.pages = {1: "text"}
    original = world.parser.invoke

    def invoke(call, operation):
        return original(call, lambda adapter: operation(SimpleNamespace(parser=lambda: SimpleNamespace(
            parse=adapter.parser().parse, image_timeout_seconds=12))))

    world.parser.invoke = invoke
    world.upload(with_image(pdf_bytes("text", ""), 1), name="p.pdf")
    world.run()
    assert sorted((request.format, request.timeout_seconds) for request in world.parser.requests) == [
        ("pdf", 600.0), ("png", 12)]


def test_images_beyond_the_image_limit_are_not_sent_alone(world, monkeypatch):
    from indexer.ingestion.workers import layout_run
    monkeypatch.setattr(layout_run, "MAX_IMAGES", 1)
    world.parser.pages = {1: "one", 2: "two"}
    world.parser.figures = {10: "first figure", 200: "second figure"}
    data = with_image(with_image(pdf_bytes("one", "two"), 1, shade=10), 2, shade=200)  # two distinct images
    document_id = world.upload(data, name="p.pdf").document_id
    world.run()
    assert _sent(world, "png") == [10]
    assert "first figure" in _texts(world, document_id) and "second figure" not in _texts(world, document_id)


def test_a_jpeg_2000_image_is_converted_for_ocr():
    import io

    from indexer.parsing.native_documents import image_for_analysis
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(buffer, format="JPEG2000")
    prepared = image_for_analysis(buffer.getvalue(), "jp2")
    assert prepared is not None and prepared[1] == "png"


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


# --- review R01-R07 --------------------------------------------------------------------------------------------


def _coverage(w, document_id, page, kind):
    generation = _extract(w, document_id).result["generation"]
    [unit] = [unit for unit in w.stores.models.list_source_units(document_id, generation) if unit.ordinal == page]
    return next(item for item in unit.evidence_coverage if item.evidence_kind == kind)


def test_a_page_missing_from_the_parsers_answer_is_not_taken_as_read(world):
    world.parser.pages = {1: "one"}
    world.parser.unanswered = {2}  # the parser does not confirm page 2; page 3 it confirms empty
    document_id = world.upload(pdf_bytes("one", "two", ""), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-1-3"]  # pages 1 and 3 kept from the first answer
    assert state["failed"] == ["pages-2-2"]  # only page 2 was read again, on its own
    assert _texts(world, document_id) == ["one", "two"]  # page 2 keeps its text layer
    table = _coverage(world, document_id, 2, "table_structure")  # but its layout was not read
    assert table.extracted.state != "complete" and "failed" in table.extracted.reasons


def test_an_empty_ocr_keeps_the_figure_text_the_parser_read(world):
    original = world.parser._parse
    image_box = [{"x": 72 / 612, "y": 292 / 792}, {"x": 272 / 612, "y": 292 / 792},
                 {"x": 272 / 612, "y": 392 / 792}, {"x": 72 / 612, "y": 392 / 792}]

    def parse(request):
        if request.format != "pdf":
            return original(request)  # the OCR reads nothing (no `figures`)
        world.parser.sent.append(world.parser.held(request))
        return ParseResult("upstage", [
            {"page": 1, "category": "paragraph", "content": {"text": "Body", "html": ""}},
            {"page": 1, "category": "figure", "content": {"text": "label read by parser", "html": ""},
             "coordinates": image_box}], {})

    world.parser._parse = parse
    document_id = world.upload(with_image(pdf_bytes("Body"), 1, box=(72, 400, 200, 100)), name="f.pdf").document_id
    world.run()
    assert _texts(world, document_id) == ["Body", "label read by parser"]


def test_a_call_withdrawn_unsent_uses_nothing_of_the_resend_limits(world):
    _settings(world, layout_call_deadline_seconds=0.05)
    world.parser.pages = {1: "one"}
    original = world.parser.invoke
    turn = threading.Event()
    world.parser.invoke = lambda call, operation: (turn.wait(10), original(call, operation))[1]
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    world.run()
    turn.set()
    state = _layout(world, document_id)
    assert (state["sent_pages"], state["resent_pages"], state["image_bytes"]) == ([], 0, 0)


def test_a_pause_while_a_call_waits_for_its_turn_sends_nothing(world):
    world.parser.pages = {1: "one"}
    original = world.parser.invoke
    waiting, turn = threading.Event(), threading.Event()

    def busy(call, operation):  # waits for the provider's concurrency cap
        waiting.set()
        turn.wait(10)
        return original(call, operation)

    world.parser.invoke = busy
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    _to_extract(world, document_id)
    pauser = threading.Thread(target=lambda: (waiting.wait(10), world.ingestion.control.pause(context(USER),
                                                                                               document_id)))
    pauser.start()
    world.ingestion.worker(owner="w").run_once()
    pauser.join(10)
    turn.set()
    assert _extract(world, document_id).status == JobStatus.PAUSED and world.parser.requests == []
    assert _layout(world, document_id)["running"] is None  # not a request left running
    world.parser.invoke = original
    world.ingestion.control.resume(context(USER), document_id)
    world.run()
    assert world.phase(document_id) == "basic_published" and _sent(world) == [(1,)]


def test_images_with_the_same_stream_but_another_size_are_different_images(world):
    from pypdf.generic import DecodedStreamObject, NameObject, NumberObject

    from tests.support.ingestion import _append_drawing

    def image(width, height):
        def build(writer):
            stream = DecodedStreamObject()
            stream.set_data(bytes([90]) * 1024)  # the same bytes: 32x32 or 16x64 gray pixels
            stream.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                           NameObject("/Width"): NumberObject(width), NameObject("/Height"): NumberObject(height),
                           NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                           NameObject("/BitsPerComponent"): NumberObject(8)})
            return writer._add_object(stream)
        return build

    data = _append_drawing(pdf_bytes("one"), 1, b"q 100 0 0 100 72 500 cm /A Do Q q 50 0 0 100 300 500 cm /B Do Q",
                           {"/A": image(32, 32), "/B": image(16, 64)})
    world.upload(data, name="p.pdf")
    world.run()
    assert len(_sent(world, "png")) == 2  # two images, two OCR requests


@pytest.mark.parametrize("parser", ["upstage", "paddle_vl"])
@pytest.mark.parametrize(("failure", "code"), [
    (httpx.ConnectTimeout, "PARSER_CONNECTION_FAILED"),  # nothing reached the parser: it may be sent again
    (httpx.ReadTimeout, "PARSER_SYNC_TIMEOUT"),  # sent, no answer: never sent again
    (httpx.RemoteProtocolError, "REMOTE_SUBMISSION_UNKNOWN"),  # sent, then the connection broke
])
def test_sync_parsers_tell_unsent_from_unconfirmed_requests(tmp_path, parser, failure, code):
    path = tmp_path / "page.pdf"
    path.write_bytes(b"%PDF-1.4")

    def respond(request):
        raise failure("failure", request=request)

    config = ParserConfig(parser, "https://example.test/v1", "key")
    adapter = UpstageParser if parser == "upstage" else PaddleVLParser
    with httpx.Client(transport=httpx.MockTransport(respond)) as client, pytest.raises(IndexerError) as error:
        adapter(config, client).parse(ParseRequest(path, "pdf", page_count=1))
    assert error.value.code == code


# --- review R01-1, R04-1, R05-1, R08-R10 -----------------------------------------------------------------------


def test_upstage_does_not_confirm_a_page_it_returned_nothing_for(tmp_path):
    path = tmp_path / "pages.pdf"
    path.write_bytes(b"%PDF-1.4")
    answer = {}

    def respond(request):
        return httpx.Response(200, json=answer)

    element = {"id": 0, "page": 1, "category": "paragraph", "content": {"text": "one", "html": ""}}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = UpstageParser(ParserConfig("upstage", "https://example.test/v1", "key"), client)
        answer.update({"elements": [element]})  # page 2: nothing back, nothing said
        assert parser.parse(ParseRequest(path, "pdf", page_count=2)).unavailable == {2}
        answer.update({"usage": {"pages": 2}})  # it says it read both: page 2 is empty
        assert parser.parse(ParseRequest(path, "pdf", page_count=2)).unavailable == set()


def test_an_unsent_connection_failure_counts_nothing_against_the_limits(world):
    _failing(world, IndexerError("PARSER_CONNECTION_FAILED", "refused", 503))  # raised after the call was cleared
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    world.run()
    state = _layout(world, document_id)
    assert (state["sent_pages"], state["resent_pages"], state["running"]) == ([], 0, None)


def test_a_pause_that_lands_just_before_the_send_withdraws_the_call(world):
    _settings(world, control_poll_seconds=30)  # the wait does not poll in between: only the send can see the pause
    world.parser.pages = {1: "one"}
    original = world.parser.invoke
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    _to_extract(world, document_id)

    def pause_then_take_the_turn(call, operation):
        world.ingestion.control.pause(context(USER), document_id)
        return original(call, operation)

    world.parser.invoke = pause_then_take_the_turn
    world.ingestion.worker(owner="w").run_once()
    assert world.parser.requests == [] and _extract(world, document_id).status == JobStatus.PAUSED


def test_a_worker_dying_right_after_the_send_does_not_send_it_again(world):
    world.parser.pages = {1: "one"}
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    _to_extract(world, document_id)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    from indexer.ingestion.workers import extract
    from indexer.ingestion.workers.context import JobContext

    def die(request):  # at once: no poll of the waiting job comes in between
        raise SystemExit()

    world.parser._parse = die
    with pytest.raises(SystemExit):
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    world.clock.advance(seconds=settings.lease_ttl.total_seconds() + 1)
    stores.jobs.reclaim_expired()
    world.parser._parse = type(world.parser)._parse.__get__(world.parser)
    world.run()
    assert world.parser.requests == []  # it may have reached the parser: not sent again
    assert _layout(world, document_id)["failed"] == ["pages-1-1"]


def test_an_image_whose_ocr_failed_stays_as_a_failed_region_on_a_read_page(world):
    world.parser.pages = {1: "Body"}  # the page read reports no figure
    original = world.parser._parse

    def parse(request):
        if request.format == "png":
            world.parser.sent.append(world.parser.held(request))
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(with_image(pdf_bytes("Body"), 1), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    image_text = _coverage(world, document_id, 1, "image_text")
    assert "failed" in image_text.extracted.reasons


def test_a_provider_down_to_the_last_attempt_builds_from_what_was_read(world):
    _failing(world, IndexerError("PARSER_CONNECTION_FAILED", "down", 503))
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert world.phase(document_id) != "failed"
    assert _layout(world, document_id)["failed"] == ["pages-1-1"]


# --- review R01-2, R09-1, R11-R13 ------------------------------------------------------------------------------


def test_upstage_cross_checks_the_page_count_with_the_pages_it_lists(tmp_path):
    path = tmp_path / "pages.pdf"
    path.write_bytes(b"%PDF-1.4")
    answer = {"elements": [{"id": 0, "page": 1, "category": "paragraph", "content": {"text": "one", "html": ""}}]}
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer))) as client:
        parser = UpstageParser(ParserConfig("upstage", "https://example.test/v1", "key"), client)
        answer["usage"] = {"pages": 2, "standard": [1], "enhanced": []}  # the count and the list disagree
        assert parser.parse(ParseRequest(path, "pdf", page_count=2)).unavailable == {2}
        answer["usage"] = {"pages": 2, "standard": [1], "enhanced": [2]}  # both listed: page 2 is empty
        assert parser.parse(ParseRequest(path, "pdf", page_count=2)).unavailable == set()


def test_a_processed_page_without_content_keeps_its_text_layer_and_the_gap_is_measured(world):
    world.parser.pages = {1: "one"}  # page 2 comes back empty, confirmed, though it has a text layer
    document_id = world.upload(pdf_bytes("one", "two"), name="p.pdf").document_id
    world.run()
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-1-2"] and state["failures"] == {}  # processed: not read again
    assert _texts(world, document_id) == ["one", "two"]  # what the file says is not dropped
    assert _extract(world, document_id).result["source_text_recall"] == 0.5  # completeness, measured


def test_a_figure_the_parser_found_empty_whose_ocr_failed_keeps_the_failure(world):
    image_box = [{"x": 72 / 612, "y": 292 / 792}, {"x": 272 / 612, "y": 292 / 792},
                 {"x": 272 / 612, "y": 392 / 792}, {"x": 72 / 612, "y": 392 / 792}]

    def parse(request):
        world.parser.sent.append(world.parser.held(request))
        if request.format == "png":
            raise BAD
        return ParseResult("upstage", [
            {"page": 1, "category": "paragraph", "content": {"text": "Body", "html": ""}},
            {"page": 1, "category": "figure", "content": {"text": "", "html": ""}, "coordinates": image_box}], {})

    world.parser._parse = parse
    document_id = world.upload(with_image(pdf_bytes("Body"), 1, box=(72, 400, 200, 100)), name="f.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert "failed" in _coverage(world, document_id, 1, "image_text").extracted.reasons


def test_scanned_pages_are_read_with_forced_ocr_in_their_own_ranges(world):
    world.parser.pages = {1: "one", 2: "scan two", 3: "scan three", 4: "four"}
    data = with_image(with_image(pdf_bytes("one", "", "", "four"), 2, box=(0, 0, 612, 792)), 3, box=(0, 0, 612, 792))
    world.upload(data, name="m.pdf")
    world.run()
    sent = [(held, request.ocr) for (kind, held), request in zip(world.parser.sent, world.parser.requests)
            if kind == "pdf"]
    assert sent == [((1,), "auto"), ((2, 3), "force"), ((4,), "auto")]


def test_a_worker_dying_right_after_sending_an_image_keeps_its_bytes_counted(world):
    world.parser.pages = {1: "one"}
    document_id = world.upload(with_image(pdf_bytes("one"), 1), name="p.pdf").document_id
    _to_extract(world, document_id)
    stores, settings = world.stores, world.ingestion.runtime.settings
    record, fence = stores.jobs.claim("old", settings.lease_ttl, {JobKind.EXTRACT})
    from indexer.ingestion.workers import extract
    from indexer.ingestion.workers.context import JobContext
    original = world.parser._parse

    def die_on_the_image(request):
        if request.format == "png":
            raise SystemExit()
        return original(request)

    world.parser._parse = die_on_the_image
    with pytest.raises(SystemExit):
        extract.run(JobContext(world.ingestion.runtime, record, fence, "old"))
    assert stores.jobs.get(record.job_id).progress["layout"]["image_bytes"] > 0


def test_a_page_range_stays_within_the_synchronous_page_limit():
    from indexer.ingestion.runtime import IngestionSettings
    with pytest.raises(ValueError):
        IngestionSettings(layout_range_pages=101)


# --- review R14-R16, R11-1 -------------------------------------------------------------------------------------


def test_the_ocr_of_a_logo_inside_a_chart_does_not_take_the_charts_place(world):
    chart_box = [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.9}, {"x": 0.1, "y": 0.9}]
    world.parser.figures = {128: "LOGO"}
    original = world.parser._parse

    def parse(request):
        if request.format != "pdf":
            return original(request)
        world.parser.sent.append(world.parser.held(request))
        return ParseResult("upstage", [{"page": 1, "category": "chart", "coordinates": chart_box, "content": {
            "text": "100 200", "html": "<table><tr><td>100</td><td>200</td></tr></table>"}}], {})

    world.parser._parse = parse
    data = with_image(pdf_bytes("Body"), 1, box=(150, 600, 60, 30))  # a small logo inside the chart
    document_id = world.upload(data, name="c.pdf").document_id
    world.run()
    texts = _texts(world, document_id)
    assert "100 200" in " ".join(texts) and "LOGO" in texts


def test_pages_an_answer_confirmed_are_kept_and_only_the_missing_page_is_read_again(world):
    world.parser.pages = {1: "one", 2: "two", 3: "three"}
    world.parser.unanswered = {2}
    document_id = world.upload(pdf_bytes("one", "two", "three"), name="p.pdf").document_id
    world.run()
    assert _sent(world) == [(1, 2, 3), (2,)]  # the range once, then page 2 alone
    world.parser.unanswered = set()
    world.clock.advance(minutes=1)
    world.run()
    assert _sent(world) == [(1, 2, 3), (2,), (2,)]
    assert _texts(world, document_id) == ["one", "two", "three"]


def test_an_empty_figure_is_not_the_content_of_a_page_with_text(world):
    original = world.parser._parse

    def parse(request):
        if request.format != "pdf":
            return original(request)
        world.parser.sent.append(world.parser.held(request))
        return ParseResult("upstage", [{"page": 1, "category": "figure", "content": {"text": "", "html": ""}}], {})

    world.parser._parse = parse
    document_id = world.upload(pdf_bytes("Body"), name="e.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    assert _texts(world, document_id) == ["Body"]  # an empty figure is not content: the text layer is kept
    assert _extract(world, document_id).result["source_text_recall"] == 0.0  # and the parser read none of it


def test_operator_options_never_replace_what_the_request_needs(tmp_path):
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF-1.4")
    seen = {}

    def respond(request):
        seen["body"] = request.content.decode("latin-1")
        return httpx.Response(200, json={"elements": [], "usage": {"pages": 1}})

    config = ParserConfig("upstage", "https://example.test/v1", "key", options={"ocr": "auto", "language": "ko"})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        UpstageParser(config, client).parse(ParseRequest(path, "pdf", ocr="force", page_count=1))
    assert 'name="ocr"\r\n\r\nforce' in seen["body"] and 'name="language"' in seen["body"]


# --- review: logical elements, page outcome, what a failed page keeps ------------------------------------------


def _table_answer(world, ocr_table: bool):
    """The page read returns a table; the image's OCR returns the same table (or nothing)."""
    table = {"category": "table", "content": {"text": "", "html": "<table><tr><td>Sales</td><td>100</td></tr></table>"}}
    box = [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.5}, {"x": 0.1, "y": 0.5}]

    def parse(request):
        world.parser.requests.append(request)
        world.parser.sent.append(world.parser.held(request))
        if request.format == "png":
            return ParseResult("upstage", [{**table, "page": 1, "coordinates": box}] if ocr_table else [], {})
        return ParseResult("upstage", [{**table, "page": 1, "coordinates": box}], {})

    world.parser._parse = parse


def test_a_table_read_by_the_page_and_by_the_images_ocr_is_one_table(world):
    _table_answer(world, ocr_table=True)
    document_id = world.upload(with_image(pdf_bytes("Sales 100"), 1, box=(72, 400, 400, 300)), name="t.pdf").document_id
    world.run()
    tables = [element for element in _elements(world, document_id) if element.element_type == "table"]
    assert len(tables) == 1  # the OCR is kept as the image's content, not as a second table


def test_a_page_answered_with_an_html_only_table_is_read(world):
    _table_answer(world, ocr_table=False)
    document_id = world.upload(pdf_bytes("Sales 100"), name="h.pdf").document_id
    world.run()
    state = _layout(world, document_id)
    assert list(state["results"]) == ["pages-1-1"] and state["failures"] == {}
    assert [element.element_type for element in _elements(world, document_id)].count("table") == 1


def test_a_failed_page_keeps_the_ocr_its_image_already_has(world):
    _settings(world, layout_range_pages=1)
    world.parser.pages = {1: "one"}
    world.parser.figures = {128: "company logo"}
    original = world.parser._parse

    def parse(request):
        if request.format == "pdf" and world.parser.held(request)[1] == (2,):
            world.parser.sent.append(world.parser.held(request))
            raise BAD
        return original(request)

    world.parser._parse = parse
    data = with_image(with_image(pdf_bytes("one", ""), 1), 2)  # page 2: the same image, no text layer
    document_id = world.upload(data, name="p.pdf").document_id
    for _ in range(3):
        world.run()
        world.clock.advance(minutes=1)
    generation = _extract(world, document_id).result["generation"]
    pages = [element.source_locations[0].page_number for element in world.stores.models.list_elements(
        document_id, generation).items if element.text == "company logo"]
    assert 2 in pages


# --- review: OCR structure kept, source text kept, evidence follows completeness -------------------------------


def _answers(world, page_elements, ocr_elements):
    """The page read answers `page_elements` (page 1), the image's OCR `ocr_elements`."""
    def parse(request):
        world.parser.requests.append(request)
        world.parser.sent.append(world.parser.held(request))
        found = ocr_elements if request.format == "png" else page_elements
        return ParseResult("upstage", [{**element, "page": 1} for element in found], {})

    world.parser._parse = parse


_TABLE = {"category": "table", "content": {"text": "", "html": "<table><tr><td>Sales</td><td>100</td></tr></table>"},
          "coordinates": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.5}, {"x": 0.1, "y": 0.5}]}
_OTHER = {**_TABLE, "content": {"text": "", "html": "<table><tr><td>Cost</td><td>70</td></tr></table>"}}
_BODY = {"category": "paragraph", "content": {"text": "Report body", "html": ""}}


def _tables(world, document_id) -> int:
    return [element.element_type for element in _elements(world, document_id)].count("table")


def test_a_table_only_the_images_ocr_found_is_a_table(world):
    _answers(world, [_BODY], [_TABLE])
    document_id = world.upload(with_image(pdf_bytes("Report body"), 1), name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 1


def test_different_tables_from_the_page_and_the_image_are_two_tables(world):
    _answers(world, [_BODY, _TABLE], [_OTHER])
    document_id = world.upload(with_image(pdf_bytes("Report body"), 1), name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 2


def test_source_text_the_parser_left_out_is_kept(world):
    world.parser.pages = {1: "Title"}  # the parser returns the title only
    data = pdf_bytes("Title")
    data = data.replace(b"(Title) Tj", b"(Title) Tj 0 -14 Td (Body line one) Tj 0 -14 Td (Body line two) Tj")
    document_id = world.upload(data, name="p.pdf").document_id
    world.run()
    texts = " ".join(_texts(world, document_id))
    assert "Title" in texts and "Body line one" in texts and "Body line two" in texts


def test_a_page_the_parser_read_incompletely_does_not_claim_its_evidence_complete(world):
    _answers(world, [{"category": "figure", "content": {"text": "", "html": ""}}], [])
    document_id = world.upload(pdf_bytes("Body"), name="e.pdf").document_id
    world.run()
    table = _coverage(world, document_id, 1, "table_structure")
    assert table.extracted.state != "complete" and "method_incomplete" in table.extracted.reasons


def test_a_line_read_with_other_spacing_is_held_not_repeated(world):
    world.parser.pages = {1: "Annualreport 2026"}  # spacing differs from the text layer, the text does not
    document_id = world.upload(pdf_bytes("Annual report 2026"), name="s.pdf").document_id
    world.run()
    assert _texts(world, document_id) == ["Annualreport 2026"]
    assert _extract(world, document_id).result["source_text_recall"] == 1.0
    assert _coverage(world, document_id, 1, "table_structure").extracted.state == "complete"


# --- independent review: text authority, page kinds in one place, unit size, wait time -------------------------


def test_text_layer_lines_are_compared_in_their_normal_form():
    from indexer.ingestion.routes.layout import _source_lines
    text = [{"page": 1, "category": "paragraph", "content": {"text": "The ﬁnancial state-\nment\n① Sales", "html": ""}}]
    parsed = [{"page": 1, "category": "paragraph", "content": {"text": "The financial statement 1 Sales", "html": ""}}]
    kept, found, total = _source_lines(text, parsed)
    assert kept == [] and found == total  # a ligature, a line-end hyphen and a circled number are the same text


def test_an_invisible_ocr_layer_is_not_taken_for_the_pages_text(world):
    world.parser.pages = {1: "report 2024"}  # the forced OCR reads it right; the hidden OCR layer misread it
    data = pdf_bytes("rep0rt 2O24").replace(b"BT /F1 12 Tf", b"BT 3 Tr /F1 12 Tf")  # drawn invisible
    data = with_image(data, 1, box=(0, 0, 612, 792))
    document_id = world.upload(data, name="s.pdf").document_id
    world.run()
    assert _texts(world, document_id) == ["report 2024"]
    assert _extract(world, document_id).result["source_text_recall"] is None  # no digital text to measure against


def test_an_image_on_a_rotated_page_gets_no_ocr_placed_from_another_page(world):
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject
    world.parser.pages = {1: "one", 2: "two"}
    world.parser.figures = {128: "LOGO CO"}
    data = with_image(with_image(pdf_bytes("one", "two"), 1), 2)
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    writer.pages[1][NameObject("/Rotate")] = NumberObject(90)
    buffer = io.BytesIO()
    writer.write(buffer)
    document_id = world.upload(buffer.getvalue(), name="r.pdf").document_id
    world.run()
    pages = [element.source_locations[0].page_number for element in _elements(world, document_id)
             if element.text == "LOGO CO"]
    assert pages == [1]


def test_a_range_carries_only_the_images_its_pages_draw(tmp_path):
    import io

    from indexer.ingestion.routes.pdf_pages import pages_pdf
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

    writer = PdfWriter()
    images = {}
    for index in range(3):
        image = DecodedStreamObject()
        image.set_data(bytes([index]) * 200_000)
        image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                      NameObject("/Width"): NumberObject(400), NameObject("/Height"): NumberObject(500),
                      NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                      NameObject("/BitsPerComponent"): NumberObject(8)})
        images[NameObject(f"/Im{index}")] = writer._add_object(image)
    shared = writer._add_object(DictionaryObject({NameObject("/XObject"): DictionaryObject(images)}))
    for index in range(3):  # every page shares one resource dictionary holding all three images
        page = writer.add_blank_page(612, 792)
        page[NameObject("/Resources")] = shared
        stream = DecodedStreamObject()
        stream.set_data(f"q 100 0 0 100 72 72 cm /Im{index} Do Q".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "shared.pdf"
    buffer = io.BytesIO()
    writer.write(buffer)
    path.write_bytes(buffer.getvalue())
    single = PdfReader(io.BytesIO(pages_pdf(path, (1,))))
    assert set(single.pages[0]["/Resources"]["/XObject"]) == {"/Im0"}
    assert len(pages_pdf(path, (1,))) < len(buffer.getvalue()) / 2


def test_the_wait_shown_is_the_wait_for_an_answer_not_for_a_turn(world):
    world.parser.pages = {1: "one"}
    original = world.parser.invoke
    seen = {}

    def busy(call, operation):  # still waiting for its turn under the provider's cap
        seen["view"] = world.ingestion.control.status(context(USER), document_id)
        return original(call, operation)

    world.parser.invoke = busy
    document_id = world.upload(pdf_bytes("one"), name="p.pdf").document_id
    world.run()
    assert seen["view"].extraction.calling_since is None


# --- review: element identity is place and content, text authority is visibility, no meaning dropped -----------


def _ocr_table_in(world, page_table, ocr_table):
    """The page read answers `page_table`; the image's OCR answers `ocr_table` covering the whole image."""
    whole = [{"x": 0.0, "y": 0.0}, {"x": 1.0, "y": 0.0}, {"x": 1.0, "y": 1.0}, {"x": 0.0, "y": 1.0}]
    _answers(world, [_BODY, page_table], [{**ocr_table, "coordinates": whole}])


_TOP = [{"x": 0.1, "y": 0.1}, {"x": 0.5, "y": 0.1}, {"x": 0.5, "y": 0.3}, {"x": 0.1, "y": 0.3}]
_IMAGE_AT_TOP = (61.2, 792 - 0.3 * 792, 0.4 * 612, 0.2 * 792)  # the image drawn exactly where _TOP is
_IMAGE_AT_BOTTOM = (61.2, 792 - 0.9 * 792, 0.4 * 612, 0.2 * 792)


def test_the_same_table_in_the_same_place_is_one_table(world):
    _ocr_table_in(world, {**_TABLE, "coordinates": _TOP}, _TABLE)
    data = with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_TOP)
    document_id = world.upload(data, name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 1


def test_tables_with_the_same_values_in_different_places_are_two_tables(world):
    _ocr_table_in(world, {**_TABLE, "coordinates": _TOP}, _TABLE)  # domestic at the top, overseas below
    data = with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_BOTTOM)
    document_id = world.upload(data, name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 2


def test_tables_with_the_same_text_and_other_cells_are_two_tables(world):
    merged = {**_TABLE, "content": {"text": "", "html": '<table><tr><td colspan="2">Sales 100</td></tr></table>'}}
    _ocr_table_in(world, {**_TABLE, "coordinates": _TOP}, merged)
    data = with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_TOP)
    document_id = world.upload(data, name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 2


def test_digital_text_on_a_page_mostly_covered_by_an_image_is_kept(world):
    world.parser.pages = {1: "Title"}  # the parser returns the title only
    data = pdf_bytes("Title").replace(b"(Title) Tj", b"(Title) Tj 0 -14 Td (Caption under the photo) Tj")
    data = with_image(data, 1, box=(0, 0, 612, 0.7 * 792))  # a photo over 70% of the page
    document_id = world.upload(data, name="p.pdf").document_id
    world.run()
    assert "Caption under the photo" in " ".join(_texts(world, document_id))
    assert _coverage(world, document_id, 1, "table_structure").extracted.state != "complete"


def test_a_hyphen_that_carries_meaning_is_not_dropped_to_match():
    from indexer.ingestion.routes.layout import _source_lines
    text = [{"page": 1, "category": "paragraph", "content": {"text": "Period 2025-\nnext", "html": ""}}]
    parsed = [{"page": 1, "category": "paragraph", "content": {"text": "Period 2025 next", "html": ""}}]
    kept, found, total = _source_lines(text, parsed)
    assert [item["content"]["text"] for item in kept] == ["Period 2025-"] and found < total


# --- review: substituted boxes, everything a table reading holds ------------------------------------------------


def test_ocr_text_without_its_own_box_is_never_judged_a_repeat(world):
    same = {"category": "paragraph", "content": {"text": "Sales up", "html": ""}}
    page_text = {**same, "coordinates": _TOP}  # read where the image is drawn
    _answers(world, [_BODY, page_text], [same])  # the OCR gives no box: it is shown at the image
    document_id = world.upload(with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_TOP), name="o.pdf").document_id
    world.run()
    assert _texts(world, document_id).count("Sales up") == 2


def test_a_table_reading_with_a_caption_the_page_read_lacks_is_kept(world):
    captioned = {**_TABLE, "content": {"text": "", "html": "<table><caption>(단위: 억원)</caption>"
                                                          "<tr><td>Sales</td><td>100</td></tr></table>"}}
    _ocr_table_in(world, {**_TABLE, "coordinates": _TOP}, captioned)
    document_id = world.upload(with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_TOP), name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 2


def test_a_table_reading_with_another_header_direction_is_kept(world):
    by_column = {**_TABLE, "content": {"text": "", "html": '<table><tr><th scope="col">Sales</th>'
                                                           '<td>100</td></tr></table>'}}
    by_row = {**_TABLE, "content": {"text": "", "html": '<table><tr><th scope="row">Sales</th>'
                                                        '<td>100</td></tr></table>'}}
    _ocr_table_in(world, {**by_column, "coordinates": _TOP}, by_row)
    document_id = world.upload(with_image(pdf_bytes("Report body"), 1, box=_IMAGE_AT_TOP), name="t.pdf").document_id
    world.run()
    assert _tables(world, document_id) == 2
