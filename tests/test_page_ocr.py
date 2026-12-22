"""The OCR of the page reading (issue #59, contract 2.4 `PageOcr`): what is in force and where each value comes
from, what the parser is asked (forced OCR on every page, the DPI), what a parser that cannot take it refuses, and the
separate OCR model that reads images (never the document parser)."""
import io
import itertools

import pytest
from indexer.contract.documents import DocumentFormat, PageOcr
from indexer.contract.model_refs import TaskType
from indexer.contract.model_registry import PageOcrSupport
from indexer.contracts import IndexerError
from indexer.ingestion import page_ocr
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.workers.layout_run import PROGRESS_KEY
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    USER,
    _append_drawing,
    context,
    memory_world,
    pdf_bytes,
    postgres_world,
    with_image,
)

world = implementations(memory=memory_world, postgres=postgres_world)
SOURCES = [None, PageOcr(ocr="auto"), PageOcr(ocr="force"), PageOcr(dpi=300), PageOcr(ocr="force", dpi=150),
           PageOcr(whole_document=True), PageOcr(whole_document=False, ocr="force")]


def _extract(w, document_id):
    return next(job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind.value == "extract")


def _state(w, document_id) -> dict:
    return (_extract(w, document_id).progress or {})[PROGRESS_KEY]


def _pdf_requests(w):
    return [request for request in w.parser.requests if request.format == "pdf"]


# --- what is in force: each field from the first source that has it ------------------------------------------------


@pytest.mark.parametrize("document_format", [DocumentFormat.PDF, DocumentFormat.PNG, DocumentFormat.JPEG,
                                             DocumentFormat.DOCX, DocumentFormat.TXT])
@pytest.mark.parametrize("requested,document,operator", list(itertools.product(SOURCES, repeat=3)))
def test_each_field_is_taken_from_the_first_source_that_has_it(document_format, requested, document, operator):
    applied = page_ocr.resolve(document_format, requested=requested, document=document, operator=operator)
    if document_format not in page_ocr.PAGE_FORMATS:
        assert applied is None  # a document without a page reading has no page OCR in force
        return
    for name, label in (("whole_document", "whole_document_basis"), ("ocr", "ocr_basis"), ("dpi", "dpi_basis")):
        if name == "dpi" and document_format != DocumentFormat.PDF:
            assert applied.dpi is None  # only a PDF is rendered at a resolution
            continue
        sources = list(zip((requested, document, operator), ("request", "document", "operator_default"), strict=True))
        if name == "whole_document":  # the user's choice for the document: no default of the operator's decides it
            sources = sources[:2]
        order = [(source, basis) for source, basis in sources
                 if source is not None and getattr(source, name) is not None]
        value, basis = (getattr(order[0][0], name), order[0][1]) if order else (None, "product_default")
        assert getattr(applied, name) == (value or ("auto" if name == "ocr" else False if name == "whole_document" else None))
        assert getattr(applied, label) == basis


@pytest.mark.parametrize("document_format,page,fails", [
    (DocumentFormat.PDF, PageOcr(ocr="force", dpi=300), False),
    (DocumentFormat.PNG, PageOcr(ocr="force"), False),
    (DocumentFormat.PNG, PageOcr(dpi=300), True),  # a resolution is a PDF's
    (DocumentFormat.JPEG, PageOcr(dpi=300), True),
    (DocumentFormat.DOCX, PageOcr(ocr="force"), True),  # no page reading
    (DocumentFormat.TXT, PageOcr(ocr="auto"), True),
    (DocumentFormat.PDF, PageOcr(dpi=0), True),
    (DocumentFormat.PDF, PageOcr(dpi=-5), True),
    (DocumentFormat.DOCX, PageOcr(), False),  # nothing declared is nothing declared
])
def test_a_declaration_is_accepted_only_where_the_format_has_a_page_reading(document_format, page, fails):
    if fails:
        with pytest.raises(IngestionError) as error:
            page_ocr.declare(page, document_format)
        assert error.value.code == "INVALID_REQUEST"
    else:
        page_ocr.declare(page, document_format)


def test_a_change_keeps_what_it_leaves_out_and_auto_takes_the_declaration_back():
    current = PageOcr(ocr="force", dpi=300)
    settled, asked = page_ocr.settle(current, {"dpi": 200}, DocumentFormat.PDF)
    assert settled == PageOcr(ocr="force", dpi=200) and asked == PageOcr(dpi=200)
    assert page_ocr.settle(current, "auto", DocumentFormat.PDF) == (None, None)
    assert page_ocr.settle(current, None, DocumentFormat.PDF) == (current, None)
    with pytest.raises(IngestionError):
        page_ocr.settle(current, {"dpi": 200}, DocumentFormat.PNG)  # the result holds a dpi a PNG cannot take


@pytest.mark.parametrize("force,dpi,forced,low,span,has_range", list(itertools.product(
    (False, True), (None, -1, 0, 49, 50, 300, 600, 601), (False, True), (50,), (0, 550), (False, True))))
def test_a_parser_takes_what_its_declaration_covers_and_refuses_the_rest_with_the_reason(
        force, dpi, forced, low, span, has_range):
    support = PageOcrSupport(forced_ocr=forced, dpi_range=(low, low + span) if has_range else None)
    problem = support.problem(force=force, dpi=dpi)
    if force and not forced:
        assert problem[0] == "CAPABILITY_UNAVAILABLE"
    elif dpi is None:
        assert problem is None
    elif not has_range:
        assert problem[0] == "CAPABILITY_UNAVAILABLE"
    elif low <= dpi <= low + span:
        assert problem is None
    else:
        assert problem[0] == "INVALID_REQUEST"


# --- what the parser is asked --------------------------------------------------------------------------------------


def _upload(w, data, **options):
    return w.upload(data, name="r.pdf", **options).document_id


def test_forced_ocr_sends_every_page_with_the_dpi_and_no_image_alone(world):
    world.parser.pages = {1: "text one", 2: "text two", 3: "text three"}
    world.parser.figures = {128: "chart label"}
    data = with_image(pdf_bytes("text one", "text two", "text three"), 1, box=(72, 400, 200, 100))
    document_id = _upload(world, data, page_ocr={"whole_document": True, "ocr": "force", "dpi": 300})
    world.run()
    assert world.phase(document_id) == "basic_published"
    requests = _pdf_requests(world)
    assert requests and all(request.ocr == "force" and request.dpi == 300 for request in requests)
    assert [r for r in world.parser.requests if r.format != "pdf"] == []  # the page read is the image read
    units = _state(world, document_id)["units"]
    assert all(unit["ocr"] == "force" and unit["dpi"] == 300 and unit["image"] is None for unit in units)
    assert sorted(page for unit in units for page in unit["pages"]) == [1, 2, 3]
    recorded = _extract(world, document_id).result["page_ocr"]  # contract 2.4: what was applied, with the parser
    assert recorded == {"whole_document": {"value": True, "basis": "document"},
                        "ocr": {"value": "force", "basis": "document"}, "dpi": {"value": 300, "basis": "document"},
                        "parser": {"model": "fake-parser"}}


def test_the_default_reads_only_scanned_pages_with_forced_ocr_and_sends_the_dpi_with_them(world):
    world.parser.pages = {1: "scanned words", 2: "page text"}
    data = with_image(pdf_bytes("scanned words", "page text"), 1, box=(0, 0, 612, 792))  # page 1 is a picture
    document_id = _upload(world, data, page_ocr={"dpi": 200})
    world.run()
    assert sorted((r.ocr, r.dpi) for r in _pdf_requests(world)) == [("auto", 200), ("force", 200)]  # every page at it
    assert _state(world, document_id)["page_ocr"]["ocr"] == {"value": "auto", "basis": "product_default"}


def test_without_any_setting_nothing_beyond_the_default_is_asked(world):
    world.parser.pages = {1: "a", 2: "b"}
    document_id = _upload(world, pdf_bytes("a", "b"))
    world.run()
    assert [(r.ocr, r.dpi) for r in _pdf_requests(world)] == [("auto", None)]
    assert _state(world, document_id)["page_ocr"]["dpi"] == {"value": None, "basis": "product_default"}


def test_an_image_file_is_read_with_forced_ocr_when_asked(world):
    from io import BytesIO

    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", (40, 40), (128, 0, 0)).save(buffer, format="PNG")
    world.parser.figures = {(128, 0, 0): "photo text"}
    document_id = world.upload(buffer.getvalue(), name="p.png", page_ocr={"ocr": "force"}).document_id
    world.run()
    assert [(r.format, r.ocr, r.dpi) for r in world.parser.requests] == [("png", "force", None)]
    assert world.phase(document_id) == "basic_published"


def test_each_reader_is_asked_by_its_own_task_pages_by_the_parser_and_images_by_the_ocr_model(world):
    world.parser.pages = {1: "text"}
    world.parser.figures = {128: "label"}
    _upload(world, with_image(pdf_bytes("text"), 1, box=(72, 400, 200, 100)))
    world.run()
    assert [(call.task_type, request.format) for call, request in
            zip(world.parser.calls, world.parser.requests, strict=True)] == [
        (TaskType.LAYOUT_ANALYSIS, "pdf"), (TaskType.OCR, "png")]


# --- what is refused, and why --------------------------------------------------------------------------------------


@pytest.mark.parametrize("page,code", [
    ({"dpi": 700}, "INVALID_REQUEST"), ({"dpi": 10}, "INVALID_REQUEST"),
    ({"ocr": "force", "dpi": 49}, "INVALID_REQUEST"),
])
def test_a_dpi_outside_the_range_the_parser_declares_is_refused_at_upload(world, page, code):
    with pytest.raises(IngestionError) as error:
        _upload(world, pdf_bytes("a"), page_ocr=page)
    assert error.value.code == code and "50" in error.value.error.message
    assert world.parser.calls == []


def test_a_parser_without_forced_ocr_or_dpi_refuses_them_with_the_reason(world):
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()
    for page in ({"ocr": "force"}, {"dpi": 300}, {"ocr": "force", "dpi": 300}):
        with pytest.raises(IngestionError) as error:
            _upload(world, pdf_bytes("a"), page_ocr=page)
        assert error.value.code == "CAPABILITY_UNAVAILABLE"
    _upload(world, pdf_bytes("a"), page_ocr={"ocr": "auto"})  # nothing beyond the default: nothing to refuse


def test_the_operator_default_is_checked_too_not_only_what_the_request_says(world):
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()
    world.parser.operator_page_ocr = lambda: PageOcr(ocr="force")
    with pytest.raises(IngestionError) as error:
        _upload(world, pdf_bytes("a"))
    assert error.value.code == "CAPABILITY_UNAVAILABLE"


def test_a_parser_that_changed_since_the_request_fails_the_extraction_instead_of_reading_it_as_auto(world):
    document_id = _upload(world, pdf_bytes("a"), page_ocr={"ocr": "force"})
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()  # the registered parser was replaced
    world.parser.pages = {1: "a"}
    world.run()
    assert world.parser.requests == []  # nothing was read, in any mode
    [extract] = [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind.value == "extract"]
    assert extract.status.value == "failed" and extract.job.error.code == "CAPABILITY_UNAVAILABLE"


# --- operator default, request and document ------------------------------------------------------------------------


def test_the_operator_default_applies_where_nothing_is_declared_and_each_field_is_decided_on_its_own(world):
    world.parser.operator_page_ocr = lambda: PageOcr(ocr="force", dpi=300)
    world.parser.pages = {1: "a", 2: "b"}
    plain = _upload(world, pdf_bytes("a", "b"))
    declared = _upload(world, pdf_bytes("c", "d"), page_ocr={"dpi": 100})
    world.run()
    assert _state(world, plain)["page_ocr"] == {"whole_document": {"value": True, "basis": "document"},
                                                 "ocr": {"value": "force", "basis": "operator_default"},
                                                 "dpi": {"value": 300, "basis": "operator_default"}}
    assert _state(world, declared)["page_ocr"] == {"whole_document": {"value": True, "basis": "document"},
                                                    "ocr": {"value": "force", "basis": "operator_default"},
                                                    "dpi": {"value": 100, "basis": "document"}}


def test_a_reprocess_reads_with_the_new_setting_and_the_document_takes_it_when_published(world):
    world.parser.pages = {1: "a", 2: "b"}
    document_id = _upload(world, pdf_bytes("a", "b"))
    world.run()
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(whole_document=True)
    before = len(world.parser.requests)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                      page_ocr={"ocr": "force", "dpi": 250})
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(whole_document=True)  # not yet
    world.run()
    new = world.parser.requests[before:]
    assert new and all(r.ocr == "force" and r.dpi == 250 for r in new)  # the earlier reading was not reused
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(
        whole_document=True, ocr="force", dpi=250)
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.reading.page_ocr == {"whole_document": True, "ocr": "force", "dpi": 250,
                                     "basis": {"whole_document": "document", "ocr": "request", "dpi": "request"},
                                     "parser": view.reading.page_ocr["parser"]}


def test_a_reprocess_that_fails_leaves_the_declaration_and_the_generation(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"), page_ocr={"dpi": 100})
    world.run()
    generation = world.stores.publication.generation_state(document_id).active_generation
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", page_ocr={"ocr": "force"})
    world.parser.page_ocr_support = lambda decision: PageOcrSupport(dpi_range=(50, 600))  # no forced OCR any more
    world.run()
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(whole_document=True, dpi=100)
    assert world.stores.publication.generation_state(document_id).active_generation == generation


@pytest.mark.parametrize("options,code", [
    ({"scope": "unprocessed"}, "INVALID_REQUEST"),  # reused results were read under the old setting
    ({"from_step": "build_model"}, "INVALID_REQUEST"),  # a change of the reading starts at the extraction
    ({"from_step": "embed"}, "INVALID_REQUEST"),
])
def test_a_page_ocr_change_is_taken_only_as_a_reading_of_the_whole_document(world, options, code):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"))
    world.run()
    with pytest.raises(IngestionError) as error:
        world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                          page_ocr={"ocr": "force"}, **options)
    assert error.value.code == code


def test_a_reprocess_that_would_ask_the_parser_for_more_than_it_declares_is_refused(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"))
    world.run()
    for page in ({"dpi": 9000}, {"dpi": 1}):
        with pytest.raises(IngestionError) as error:
            world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", page_ocr=page)
        assert error.value.code == "INVALID_REQUEST"
    assert [job.job.job_kind.value for job in world.stores.jobs.list_for_document(document_id)
            ].count("extract") == 1  # nothing was queued


def test_auto_as_the_change_takes_the_declaration_back(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"), page_ocr={"ocr": "force", "dpi": 120})
    world.run()
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", page_ocr="auto")
    world.run()
    assert world.stores.documents.get_document(document_id).document.page_ocr is None
    # the declaration is gone with the whole-document choice in it: the default reading asks the parser for no page
    assert [(r.ocr, r.dpi) for r in _pdf_requests(world)] == [("force", 120)]


def test_the_same_change_requested_twice_is_one_reprocess(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"))
    world.run()
    first = world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                              page_ocr={"ocr": "force"})
    second = world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                               page_ocr={"ocr": "force"})
    other = None
    try:
        other = world.ingestion.control.reprocess(context(USER), document_id, reason="user_request",
                                                  page_ocr={"ocr": "force", "dpi": 100})
    except IngestionError:
        pass  # a different request while one waits is refused: never run beside it
    assert second["merged_into"] == first["job_ids"][0] and other is None


# --- the model that is called is the one the OCR in force was checked against ----------------------------------------


def _read(applied, unit, support, tmp_path):
    from types import SimpleNamespace

    from indexer.contract.common import DataPolicy
    from indexer.ingestion.routes.layout import LayoutUnit, read_unit

    requests = []
    adapter = SimpleNamespace(page_ocr_support=support, parser=lambda: SimpleNamespace(parse=requests.append))
    gateway = SimpleNamespace(invoke=lambda call, operation: operation(adapter))
    document = SimpleNamespace(document_id="d", data_policy=DataPolicy(external_transfer="allowed", policy_version="p"),
                               model_selection=None)
    unit = LayoutUnit("pages-1-1", (1,), ocr=unit[0], dpi=unit[1])
    return requests, lambda: read_unit(gateway, document, unit, b"x", "pdf", timeout_seconds=1,
                                       call=SimpleNamespace(send=lambda: None), page_ocr=applied)


@pytest.mark.parametrize("force,dpi,support,code", [
    (True, None, PageOcrSupport(), "CAPABILITY_UNAVAILABLE"),  # a fallback that cannot force OCR
    (False, 300, PageOcrSupport(), "CAPABILITY_UNAVAILABLE"),  # ... or take a dpi
    (False, 300, PageOcrSupport(forced_ocr=True, dpi_range=(50, 200)), "INVALID_REQUEST"),
])
def test_a_model_the_decision_falls_back_to_is_refused_what_it_cannot_take_before_any_request(tmp_path, force, dpi,
                                                                                            support, code):
    applied = page_ocr.Applied("force" if force else "auto", "document", dpi, "document", True, "document")
    requests, read = _read(applied, ("force", dpi), support, tmp_path)
    with pytest.raises(Exception) as error:
        read()
    assert error.value.code == code
    assert requests == []


def test_a_scanned_page_of_the_default_mode_is_still_read_by_a_parser_that_ignores_ocr(tmp_path):
    applied = page_ocr.Applied("auto", "product_default", None, "product_default", True, "document")
    requests, read = _read(applied, ("force", None), PageOcrSupport(), tmp_path)
    with pytest.raises(AttributeError):  # past the check: the fake reader answers nothing, the request was made
        read()
    assert len(requests) == 1


def test_a_failed_document_is_retried_with_a_changed_page_ocr_that_becomes_the_documents(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"), page_ocr={"ocr": "force"})
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()  # the parser cannot force OCR: the document fails
    world.run()
    assert world.phase(document_id) == "failed"
    world.parser.page_ocr_support = lambda decision: PageOcrSupport(forced_ocr=True, dpi_range=(50, 600))
    with pytest.raises(IngestionError) as error:  # a setting the parser cannot take is refused, the document is kept
        world.ingestion.control.retry(context(USER), document_id, page_ocr={"dpi": 9999})
    assert error.value.code == "INVALID_REQUEST"
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(
        whole_document=True, ocr="force")
    world.ingestion.control.retry(context(USER), document_id, page_ocr={"ocr": "auto", "dpi": 120})
    assert world.stores.documents.get_document(document_id).document.page_ocr == PageOcr(
        whole_document=True, ocr="auto", dpi=120)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert [(r.ocr, r.dpi) for r in _pdf_requests(world)] == [("auto", 120)]


def test_reprocess_and_retry_tell_at_once_when_what_is_in_force_cannot_be_taken_even_if_they_change_nothing(world):
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"))
    world.run()
    world.parser.operator_page_ocr = lambda: PageOcr(ocr="force")  # the operator's default changed since
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()  # and the parser cannot take it
    jobs = len(world.stores.jobs.list_for_document(document_id))
    with pytest.raises(IngestionError) as error:
        world.ingestion.control.reprocess(context(USER), document_id, reason="user_request")
    assert error.value.code == "CAPABILITY_UNAVAILABLE"
    assert len(world.stores.jobs.list_for_document(document_id)) == jobs  # nothing was queued to fail later
    # a reprocess that asks for another reading is judged on the setting it asks for
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", page_ocr={"ocr": "auto"})


def test_an_unprocessed_range_reprocess_is_not_refused_for_a_default_it_will_not_read_under(world):
    world.parser.pages = {1: "a"}
    world.parser.figures = {128: "label"}
    data = with_image(pdf_bytes("a"), 1, box=(72, 400, 200, 100))
    document_id = _upload(world, data)
    world.parser.failed = set()
    world.run()
    world.parser.operator_page_ocr = lambda: PageOcr(ocr="force")  # became the default after the plan was made
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()
    from indexer.ingestion.errors import IngestionError as Refused
    try:
        world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    except Refused as error:  # nothing left to read is a refusal, but never one that names the page OCR
        assert "강제 OCR" not in error.error.message


# --- without the whole-document parser (the default): text from the source, images to the image parser -------------


def _by_default(w):
    w.whole_by_default = False  # nothing asked for: the product default


def test_by_default_no_page_is_sent_to_the_whole_document_parser_and_every_image_goes_to_the_image_parser(world):
    _by_default(world)
    world.parser.figures = {128: "chart label", 7: "scanned words"}
    data = with_image(pdf_bytes("typed text", ""), 1, box=(72, 400, 200, 100))  # a picture on a typed page
    data = with_image(data, 2, shade=7, box=(0, 0, 612, 792))  # page 2 is one picture: a scan
    document_id = _upload(world, data)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _pdf_requests(world) == []  # the document parser was not asked for a page
    assert sorted(world.parser.sent_images()) == [7, 128]
    assert {call.task_type for call in world.parser.calls} == {TaskType.OCR}
    texts = [element.text for element in world.stores.models.list_elements(document_id, 1).items if element.text]
    assert {"typed text", "chart label", "scanned words"} <= set(texts)
    plan = _state(world, document_id)
    from indexer.ingestion.routes.layout import LayoutUnit
    assert plan["units"] and all(LayoutUnit.from_json(unit).reader_kind == "ocr" for unit in plan["units"])
    assert plan["page_ocr"]["whole_document"] == {"value": False, "basis": "product_default"}


def test_by_default_an_image_file_is_read_once_by_the_image_parser(world):
    from io import BytesIO

    from PIL import Image
    _by_default(world)
    buffer = BytesIO()
    Image.new("RGB", (40, 40), (128, 0, 0)).save(buffer, format="PNG")
    world.parser.figures = {(128, 0, 0): "photo text"}
    document_id = world.upload(buffer.getvalue(), name="p.png").document_id
    world.run()
    assert [(c.task_type, r.format) for c, r in zip(world.parser.calls, world.parser.requests, strict=True)] == [
        (TaskType.OCR, "png")]
    assert "photo text" in [e.text for e in world.stores.models.list_elements(document_id, 1).items]


def test_asking_for_the_whole_document_parser_reads_every_page_with_it_and_a_declined_one_reads_none(world):
    _by_default(world)
    world.parser.pages = {1: "a", 2: "b"}
    asked = _upload(world, pdf_bytes("a", "b"), page_ocr={"whole_document": True})
    world.run()
    assert [r.format for r in world.parser.requests] == ["pdf"] and _state(world, asked)["page_ocr"][
        "whole_document"] == {"value": True, "basis": "document"}
    world.parser.requests.clear()
    declined = world.upload(pdf_bytes("c", "d"), name="d.pdf", page_ocr={"whole_document": False}).document_id
    world.run()
    assert world.parser.requests == [] and _state(world, declined)["page_ocr"]["whole_document"] == {
        "value": False, "basis": "document"}


def test_ocr_and_dpi_mean_nothing_until_the_whole_document_parser_is_asked_for_and_are_then_checked(world):
    _by_default(world)
    world.parser.page_ocr_support = lambda decision: PageOcrSupport()  # a parser that takes neither
    _upload(world, pdf_bytes("a"), page_ocr={"ocr": "force", "dpi": 300})  # not used: nothing to refuse
    with pytest.raises(IngestionError) as error:
        world.upload(pdf_bytes("b"), name="b.pdf", page_ocr={"whole_document": True, "ocr": "force"})
    assert error.value.code == "CAPABILITY_UNAVAILABLE"


def _form_scan(data: bytes, page_number: int) -> bytes:
    """`data` with a page that is one picture inside a form XObject: its picture cannot be taken out of the source."""
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    image = DecodedStreamObject()
    image.set_data(bytes([9]) * 16)
    image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                  NameObject("/Width"): NumberObject(4), NameObject("/Height"): NumberObject(4),
                  NameObject("/ColorSpace"): NameObject("/DeviceGray"), NameObject("/BitsPerComponent"): NumberObject(8)})
    form = DecodedStreamObject()
    form.set_data(b"q 612 0 0 792 0 0 cm /Im1 Do Q")
    form.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                 NameObject("/BBox"): __import__("pypdf").generic.ArrayObject(
                     [NumberObject(0), NumberObject(0), NumberObject(612), NumberObject(792)]),
                 NameObject("/Resources"): DictionaryObject({NameObject("/XObject"): DictionaryObject(
                     {NameObject("/Im1"): writer._add_object(image)})})})
    page = writer.pages[page_number - 1]
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject(
        {NameObject("/Fm1"): writer._add_object(form)})})
    contents = DecodedStreamObject()
    contents.set_data(b"/Fm1 Do")
    page[NameObject("/Contents")] = writer._add_object(contents)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_by_default_a_scan_page_whose_picture_cannot_be_taken_out_is_a_page_not_read_not_a_missing_one(world):
    _by_default(world)
    document_id = _upload(world, _form_scan(pdf_bytes("typed one", "x"), 2))
    world.run()
    elements = world.stores.models.list_elements(document_id, 1).items
    assert "typed one" in [element.text for element in elements]
    sources = world.stores.models.list_source_units(document_id, 1)
    page2 = next(unit for unit in sources if unit.ordinal == 2)
    assert page2.evidence_coverage and any(  # the page is told as not read (deferred), not silently empty
        "deferred" in {reason.value for reason in coverage.extracted.reasons} for coverage in page2.evidence_coverage)


def test_a_tiff_is_read_page_by_page_by_the_image_parser_never_by_the_whole_document_parser(world):
    from io import BytesIO

    from PIL import Image
    _by_default(world)
    first, second = Image.new("RGB", (30, 30), (10, 0, 0)), Image.new("RGB", (30, 30), (20, 0, 0))
    buffer = BytesIO()
    first.save(buffer, format="TIFF", save_all=True, append_images=[second])
    world.parser.figures = {(10, 0, 0): "first page", (20, 0, 0): "second page"}
    document_id = world.upload(buffer.getvalue(), name="t.tiff").document_id
    world.run()
    assert [call.task_type for call in world.parser.calls] == [TaskType.OCR, TaskType.OCR]
    assert sorted(world.parser.sent_images()) == [(10, 0, 0), (20, 0, 0)]
    with pytest.raises(IngestionError):  # a TIFF takes no whole-document choice
        world.upload(buffer.getvalue(), name="u.tiff", page_ocr={"whole_document": True}, allow_duplicate=True)
    assert document_id


def test_the_whole_document_parser_is_refused_for_a_document_that_forbids_external_transfer_in_every_ocr_mode(world):
    from indexer.contract.common import DataPolicy

    def refuse(call):
        from tests.test_ingestion_publication import _Unavailable
        raise _Unavailable("EXTERNAL_PROCESSING_DISABLED")

    world.parser.decide = refuse
    for page in ({"whole_document": True}, {"whole_document": True, "ocr": "auto"},
                 {"whole_document": True, "ocr": "force", "dpi": 200}):
        with pytest.raises(IngestionError) as error:
            _upload(world, pdf_bytes("a"), page_ocr=page, document_external_transfer="denied")
        assert error.value.code == "EXTERNAL_PROCESSING_DISABLED"
    _upload(world, pdf_bytes("b"), page_ocr={"whole_document": False}, document_external_transfer="denied")
    assert DataPolicy


def _invisible_text(data: bytes, page_number: int) -> bytes:
    """`data` with the text of a page drawn invisibly (text render mode 3), as an OCR layer over a scan is."""
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    page = writer.pages[page_number - 1]
    stream = DecodedStreamObject()
    stream.set_data(page.get_contents().get_data().replace(b"BT", b"BT 3 Tr", 1))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_by_default_a_layer_line_the_image_parser_read_is_not_indexed_twice(world):
    _by_default(world)
    world.parser.figures = {128: "report 2024"}
    data = with_image(_invisible_text(pdf_bytes("report 2024"), 1), 1, box=(0, 0, 612, 792))  # a scan with a layer
    document_id = _upload(world, data)
    world.run()
    texts = [element.text for element in world.stores.models.list_elements(document_id, 1).items if element.text]
    assert texts == ["report 2024"]


def test_by_default_the_invisible_layer_stays_when_the_picture_could_not_be_read(world):
    from tests.test_ingestion_publication import _Unavailable
    _by_default(world)

    def invoke(call, operation):
        raise _Unavailable("EXTERNAL_PROCESSING_DISABLED")  # no image parser can be used

    world.parser.invoke = invoke
    data = with_image(_invisible_text(pdf_bytes("kept layer"), 1), 1, box=(0, 0, 612, 792))
    document_id = _upload(world, data)
    world.run()
    texts = [element.text for element in world.stores.models.list_elements(document_id, 1).items if element.text]
    assert "kept layer" in texts  # nothing read the picture: what the file says about it is all there is


def test_the_operator_default_never_decides_whether_the_whole_document_parser_is_used(world):
    _by_default(world)
    world.parser.operator_page_ocr = lambda: PageOcr(whole_document=True, ocr="force", dpi=300)  # not what it may set
    world.parser.pages = {1: "a"}
    document_id = _upload(world, pdf_bytes("a"))
    world.run()
    assert _pdf_requests(world) == []
    assert _state(world, document_id)["page_ocr"]["whole_document"] == {"value": False, "basis": "product_default"}


def test_a_dpi_is_the_resolution_of_every_page_the_whole_document_parser_reads(world):
    world.parser.pages = {1: "a", 2: "b", 3: "c"}
    _upload(world, pdf_bytes("a", "b", "c"), page_ocr={"whole_document": True, "dpi": 300})
    world.run()
    assert {(r.ocr, r.dpi) for r in _pdf_requests(world)} == {("auto", 300)}


# --- what nothing reads stays visible; what one picture's reading does not cover is not removed -----------------------


def _unplaceable(data: bytes, kind: str) -> bytes:
    """`data` with a picture on page 1 that cannot be placed or taken out alone: inside a form XObject, or inline."""
    if kind == "inline":
        return _append_drawing(data, 1, b"q 100 0 0 100 300 300 cm BI /W 2 /H 2 /CS /G /BPC 8 ID abcd EI Q")

    def form(writer):
        image = DecodedStreamObject()
        image.set_data(bytes([9]) * 256)
        image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                      NameObject("/Width"): NumberObject(16), NameObject("/Height"): NumberObject(16),
                      NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                      NameObject("/BitsPerComponent"): NumberObject(8)})
        stream = DecodedStreamObject()
        stream.set_data(b"q 100 0 0 100 0 0 cm /Im9 Do Q")
        stream.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                       NameObject("/BBox"): ArrayObject([NumberObject(v) for v in (0, 0, 612, 792)]),
                       NameObject("/Resources"): DictionaryObject({NameObject("/XObject"): DictionaryObject(
                           {NameObject("/Im9"): writer._add_object(image)})})})
        return writer._add_object(stream)

    return _append_drawing(data, 1, b"/Fm1 Do", {"/Fm1": form})


def _rotated(data: bytes) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    writer.pages[0].rotate(90)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _deferred_pages(w, document_id) -> set[int]:
    return {unit.ordinal for unit in w.stores.models.list_source_units(document_id, 1)
            for coverage in unit.evidence_coverage
            if "deferred" in {reason.value for reason in coverage.extracted.reasons}}


@pytest.mark.parametrize("kind,text,placed,rotated", list(itertools.product(
    ("form", "inline"), (True, False), (True, False), (False, True))))
def test_a_picture_nothing_can_read_stays_visible_whatever_else_the_page_holds(world, kind, text, placed, rotated):
    _by_default(world)
    world.parser.figures = {128: "stamp"}
    data = pdf_bytes("typed words" if text else "")
    if placed:
        data = with_image(data, 1, box=(72, 400, 200, 100))
    data = _unplaceable(data, kind)
    data = _rotated(data) if rotated else data
    document_id = _upload(world, data)
    world.run()
    assert _deferred_pages(world, document_id) == {1}
    # mostly unread pages are held for review by the quality gate, which tells it too; a published one says it in status
    if world.phase(document_id) == "basic_published":
        assert world.ingestion.control.status(context(USER), document_id).reading.unplaced_pages == 1
    else:
        assert world.phase(document_id) == "held_for_review"


# A layer line is removed only when the same content was read again: nothing says where a layer line lies, so that
# is established for a scan that is one picture, line by whole line. Characters merely contained in a reading, or read
# from another picture, are not the same content.
def _layer_lines(world, layer: list[str], readings: dict[int, str | None], *, scan: bool) -> list[str]:
    """The lines indexed for a page with an invisible `layer` under one or two pictures (shade → what is read in it,
    None: it cannot be read)."""
    _by_default(world)
    world.parser.figures = {shade: text or "" for shade, text in readings.items()}
    original = world.parser._parse

    def parse(request):
        if readings[world.parser.held(request)[1]] is None:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "cannot be read", 422)
        return original(request)

    world.parser._parse = parse
    data = _invisible_text(pdf_bytes(") Tj 0 -14 Td (".join(layer)), 1)
    boxes = [(0, 0, 612, 792) if scan else (72, 500, 200, 100), (72, 100, 200, 100)]
    for number, (shade, box) in enumerate(zip(readings, boxes, strict=False), 1):
        data = with_image(data, 1, name=f"/I{number}", shade=shade, box=box)
    document_id = _upload(world, data)
    world.run()
    elements = world.stores.models.list_elements(document_id, 1).items
    return [line for element in elements for line in (element.text or "").split("\n") if line]


@pytest.mark.parametrize("layer,read,expected", [
    (["100"], "100", ["100"]),  # the same line: once
    (["100"], "1000", ["1000", "100"]),  # a number inside a longer number is another number
    (["100"], "2100", ["2100", "100"]),
    (["100"], "100.5", ["100.5", "100"]),
    (["100"], "-100", ["-100", "100"]),
    (["100"], "total 100", ["total 100", "100"]),  # part of a line is not the line
    (["1 000"], "1000", ["1000", "1 000"]),  # spacing tells two numbers from one
    (["100", "100"], "100", ["100", "100"]),  # one reading replaces one line
    (["100", "200"], "200", ["200", "100"]),
    (["100"], "", ["100"]),
])
def test_on_a_scan_a_layer_line_goes_only_when_a_whole_line_of_the_reading_is_it(world, layer, read, expected):
    assert sorted(_layer_lines(world, layer, {10: read}, scan=True)) == sorted(expected)


@pytest.mark.parametrize("readings,scan", [
    ({10: "100", 20: "other"}, True),  # which picture the layer line is of cannot be told
    ({10: "other", 20: "100"}, True),
    ({10: "100", 20: None}, True),
    ({10: "100"}, False),  # a picture on a typed page does not place the layer on it
    ({10: "100", 20: "other"}, False),
])
def test_the_layer_stays_when_the_reading_cannot_be_tied_to_it(world, readings, scan):
    lines = _layer_lines(world, ["100"], readings, scan=scan)
    assert lines.count("100") == 1 + sum(1 for text in readings.values() if text == "100")


def test_a_pdf_without_pictures_still_tells_how_it_was_read_and_why(world):
    _by_default(world)
    document_id = _upload(world, pdf_bytes("only typed text"))
    world.run()
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.reading.page_ocr["whole_document"] is False
    assert view.reading.page_ocr["basis"]["whole_document"] == "product_default"
    assert view.reading.units.units == 0 and view.reading.unprocessed == 0 and view.reading.unplaced_pages == 0
    assert view.reading.image_ocr is None


# What a removal rests on keeps every difference that can change the meaning: only two writings Unicode holds to be the
# same text (composition), soft hyphens and runs of spacing are told as one.
@pytest.mark.parametrize("layer,read,same", [
    ("10\u00b2", "102", False), ("x\u2082", "x2", False), ("\u2460 item", "1 item", False), ("\u00bd", "1\u20442", False),
    ("\uff11\uff10", "10", False), ("\u2163", "IV", False), ("\u212b", "\u00c5", True), ("\u33a1", "m2", False),
    ("e\u0301", "\u00e9", True), ("\u1112\u1161\u11ab", "\ud55c", True), ("co\u00adop", "coop", True),
    ("a  b\u00a0c", "a b c", True), ("Abc", "abc", False), ("1,000", "1000", False), ("\u2212 5", "- 5", False),
])
def test_a_line_is_the_same_only_when_nothing_that_can_change_its_meaning_differs(layer, read, same):
    from indexer.ingestion.routes.layout import _read_again_lines

    paragraph = {"category": "paragraph", "content": {"text": layer, "html": ""}, "_layer": 0}
    reading = {"category": "paragraph", "content": {"text": read, "html": ""}}
    left = _read_again_lines([paragraph], [reading])[0]
    assert (left is None) is same, (layer, read)
    if not same:
        assert left["content"]["text"] == layer  # what stays is as the file wrote it


def test_a_compatibility_character_of_the_layer_is_not_taken_for_the_letters_the_image_parser_read(world):
    # byte 0xAE of the test font is the `fi` ligature (U+FB01), which only the compatibility form tells as `fi`
    assert sorted(_layer_lines(world, ["\u00aele"], {10: "file"}, scan=True)) == sorted(["file", "\ufb01le"])
