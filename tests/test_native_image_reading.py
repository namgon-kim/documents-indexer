"""The text of the pictures in an Office or HWP document (issue #55): the structure is read from the source as before
and each picture alone is sent for OCR (`routes.layout`, `routes.native_images`) — the rules of the pictures a PDF
draws: one reading per distinct picture, results kept per attempt, a failed picture is a gap and not a failed
document, and nothing leaves a document whose policy denies external transfer."""
import io
from pathlib import Path
from zipfile import ZipFile

import pytest
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.model_refs import TaskType
from indexer.contract.values import CoverageGapReason
from indexer.contracts import IndexerError
from indexer.ingestion.routes.layout import LayoutUnit, assemble_native
from indexer.ingestion.routes.local import LocalContent
from indexer.ingestion.routes.native_images import NativeImage, NativeImages
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XlsxImage
from PIL import Image
from pptx import Presentation

from tests.support.contract_suite import implementations
from tests.support.ingestion import (
    ADMIN,
    memory_world,
    postgres_world,
    registry_worlds,
)
from tests.support.models import model, provider

world = implementations(memory=memory_world, postgres=postgres_world)
BAD = IndexerError("PARSE_RESPONSE_INVALID", "bad result", 502)  # the parser answered, with an error
LOGO, INVOICE = 90, 200  # the gray shade of a picture: what the fake parser tells pictures apart by


def _external_parser_only(models):
    models.service.put_provider(provider("up", provider_kind="upstage", base_url="https://parser.example/v1"),
                                credential="sk-test")
    models.service.put_model(model("parser-1", "up", model_type="document_parser"))
    models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, None)


external_parser = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_external_parser_only),
                                             strict=True)))


# --- sources with pictures ----------------------------------------------------------------------------------


def _png(shade: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("L", (32, 32), shade).save(buffer, format="PNG")
    return buffer.getvalue()


def _docx(*shades: int) -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph("본문")
    for shade in shades:
        document.add_picture(io.BytesIO(_png(shade)))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pptx(*shades: int, text: bool = True) -> bytes:
    deck = Presentation()
    first = deck.slides.add_slide(deck.slide_layouts[6])  # a slide without a picture
    if text:
        first.shapes.add_textbox(0, 0, 100000, 100000).text_frame.text = "본문"
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    for shade in shades:
        slide.shapes.add_picture(io.BytesIO(_png(shade)), 0, 0)
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def _xlsx(*shades: int) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Scan"
    sheet["A1"] = "항목"
    for row, shade in enumerate(shades, 3):
        sheet.add_image(XlsxImage(io.BytesIO(_png(shade))), f"C{row}")
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _hwpx(*shades: int) -> bytes:
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        items = "".join(f'<item id="img{index}" href="BinData/image{index}.png"/>' for index, _ in enumerate(shades))
        archive.writestr("Contents/content.hpf", f"<package>{items}</package>")
        pictures = "".join(f'<pic><img binaryItemIDRef="img{index}"/></pic>' for index, _ in enumerate(shades))
        archive.writestr("Contents/section0.xml", f"<section><p><run><t>본문</t>{pictures}</run></p></section>")
        for index, shade in enumerate(shades):
            archive.writestr(f"BinData/image{index}.png", _png(shade))
    return buffer.getvalue()


SOURCES = {"docx": _docx, "pptx": _pptx, "xlsx": _xlsx, "hwpx": _hwpx}
# where the source places the picture: what the text read in it must be placed at
PLACE = {"docx": lambda location: location.source_unit_id is not None,
         "pptx": lambda location: location.slide_number == 2,
         "xlsx": lambda location: location.sheet_name == "Scan",
         "hwpx": lambda location: location.source_unit_id is not None}


def _elements(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    return w.stores.models.list_elements(document_id, generation, limit=1000).items


def _sent(w) -> list[int]:
    return [held for kind, held in w.parser.sent if kind == "png"]


def _extract(w, document_id):
    return next(job for job in w.stores.jobs.list_for_document(document_id) if job.job.job_kind == JobKind.EXTRACT)


def _gap_reasons(w, document_id) -> set:
    units = w.stores.models.list_source_units(document_id, 1)
    return {reason for unit in units for coverage in unit.evidence_coverage for reason in coverage.extracted.reasons}


# --- every format: found, placed where the source places the picture ----------------------------------------------


@pytest.mark.parametrize("kind", SOURCES)
def test_text_in_a_picture_is_read_and_placed_where_the_source_places_the_picture(world, kind):
    world.parser.figures = {INVOICE: "invoice total 4,200"}
    document_id = world.upload(SOURCES[kind](INVOICE), name=f"p.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [INVOICE]
    found = [element for element in _elements(world, document_id) if element.text == "invoice total 4,200"]
    assert len(found) == 1 and PLACE[kind](found[0].source_locations[0])
    assert found[0].provenance.origin.value != "source"  # a reading by a model, not the source's own text


@pytest.mark.parametrize("kind", SOURCES)
def test_a_picture_used_twice_is_read_once_and_a_second_picture_is_read_too(world, kind):
    world.parser.figures = {LOGO: "company logo", INVOICE: "invoice total"}
    document_id = world.upload(SOURCES[kind](LOGO, INVOICE, LOGO), name=f"p.{kind}").document_id
    world.run()
    assert _sent(world) == [LOGO, INVOICE]  # one call for each distinct picture
    texts = [element.text for element in _elements(world, document_id) if element.text in
             ("company logo", "invoice total")]
    assert sorted(texts) == ["company logo", "company logo", "invoice total"]  # placed at every use


@pytest.mark.parametrize("kind", SOURCES)
def test_a_document_without_a_picture_is_read_as_before_and_calls_no_parser(world, kind):
    document_id = world.upload(SOURCES[kind](), name=f"p.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert world.parser.calls == [] and world.parser.sent == []
    assert "parser_unavailable_text_and_tables_only" not in world.stores.documents.get_processing_state(
        document_id).quality_warnings


# --- recovery and partial failure ---------------------------------------------------------------------------------


def test_a_failed_picture_is_read_again_without_reading_the_pictures_already_read(world):
    world.parser.figures = {LOGO: "company logo", INVOICE: "invoice total"}
    calls = []
    original = world.parser.invoke

    def invoke(call, operation):
        calls.append(call)
        if len(calls) == 2:
            raise BAD
        return original(call, operation)

    world.parser.invoke = invoke
    document_id = world.upload(_docx(LOGO, INVOICE), name="p.docx").document_id
    world.run()
    assert _extract(world, document_id).status == JobStatus.RETRY_WAIT
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [LOGO, INVOICE]  # the logo was not sent again by the second attempt
    assert {"company logo", "invoice total"} <= {element.text for element in _elements(world, document_id)}


def test_a_picture_that_keeps_failing_is_a_gap_and_the_others_are_published(world):
    from dataclasses import replace

    world.ingestion.runtime.settings = replace(world.ingestion.runtime.settings, layout_unit_attempts=1)
    world.parser.figures = {LOGO: "company logo", INVOICE: "invoice total"}
    original = world.parser._parse

    def parse(request):
        if world.parser.held(request)[1] == INVOICE:
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(_docx(LOGO, INVOICE), name="p.docx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    texts = {element.text for element in _elements(world, document_id)}
    assert "company logo" in texts and "invoice total" not in texts and "본문" in texts
    assert CoverageGapReason.FAILED in _gap_reasons(world, document_id)  # the picture left unread is told


def test_a_picture_over_the_size_limit_is_a_gap_not_a_failed_document(world, monkeypatch):
    monkeypatch.setattr("indexer.parsing.native_documents.MAX_IMAGE_BYTES", 10)
    world.parser.figures = {LOGO: "company logo"}
    document_id = world.upload(_docx(LOGO), name="p.docx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert world.parser.sent == []  # nothing over the limit is sent
    assert "본문" in {element.text for element in _elements(world, document_id)}
    assert CoverageGapReason.FAILED in _gap_reasons(world, document_id)


# --- the document's policy -----------------------------------------------------------------------------------------


def test_a_document_that_denies_external_transfer_sends_no_picture(external_parser):
    w = external_parser
    document_id = w.upload(_docx(INVOICE), name="p.docx", document_external_transfer="denied").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert w.models.http.requests == []  # nothing was sent to the external parser
    assert "parser_unavailable_text_and_tables_only" in w.stores.documents.get_processing_state(
        document_id).quality_warnings
    assert CoverageGapReason.DEFERRED in _gap_reasons(w, document_id)


# --- placement of what is read -------------------------------------------------------------------------------------


def _reading(unit: str, text: str, category: str = "paragraph") -> dict:
    return {"unit": {"unit_id": unit}, "provider": "paddle_vl", "model": {}, "confirmed_pages": [],
            "elements": [{"page": 1, "category": category, "content": {"text": text, "html": f"<h1>{text}</h1>"
                          if category == "heading" else f"<p>{text}</p>"}}]}


def test_the_readings_of_a_picture_follow_it_at_its_place_and_its_title_is_a_paragraph():
    location = {"kind": "pptx_slide", "slide": 3}
    picture = {"id": "image-0", "page": None, "category": "image", "content": {"text": "", "html": ""},
               "source_location": location, "_origin": "native_image", "_asset_id": None, "_visual_id": "image-0",
               "_source_ref": "sha256:" + "d" * 64, "_container": "shape-4", "_layout": {"space": "pptx_emu"}}
    body = {"id": 0, "page": None, "category": "paragraph", "content": {"text": "본문", "html": ""},
            "source_location": location, "_origin": "native_extraction"}
    content = LocalContent("native_pptx", [body, picture], True)
    images = NativeImages([NativeImage("sha256:" + "d" * 64, "d" * 64, "png", 10)])
    unit = LayoutUnit("image-dddddddddddddddd", (), "d" * 64)
    done = {unit.unit_id: _reading(unit.unit_id, "Quarterly results", "heading")}
    result = assemble_native(content, [unit], done, [], images)
    assert [item["category"] for item in result.elements] == ["paragraph", "image", "paragraph"]
    assert result.elements[0] is body  # the source's own elements are unchanged
    reading = result.elements[2]
    assert reading["content"]["text"] == "Quarterly results" and not reading["content"]["html"]  # not a section title
    assert reading["source_location"] == location and reading["page"] is None
    assert reading["_asset_id"] == "d" * 64 and reading["_visual_id"] == "image-0"
    assert result.provider == "paddle_vl"


def test_a_picture_not_identified_in_the_source_is_never_given_another_pictures_reading():
    picture = {"id": "image-0", "page": None, "category": "image", "content": {"text": "", "html": ""},
               "source_location": None, "_origin": "native_image", "_asset_id": None, "_visual_id": "image-0"}
    content = LocalContent("native_docx", [picture], True)
    unit = LayoutUnit("image-dddddddddddddddd", (), "d" * 64)
    result = assemble_native(content, [unit], {unit.unit_id: _reading(unit.unit_id, "someone else's")}, [],
                             NativeImages([]))
    assert [item.get("_failed") for item in result.elements] == ["image"]


def test_a_table_read_in_a_picture_is_a_reading_never_the_sources_own_table():
    from indexer.contract.common import AttemptId, DocumentId, Generation
    from indexer.contract.documents import DocumentFormat
    from indexer.contract.values import Origin
    from indexer.ingestion.model_build import BuildOptions, build_model
    from indexer.ingestion.parser_output import ParserOutput
    from indexer.ingestion.table_sources import table_sources

    table = "<table><tr><th>품목</th><th>금액</th></tr><tr><td>복사지</td><td>4200</td></tr></table>"
    source_table = {"page": None, "category": "table", "content": {"text": "", "html": table},
                    "source_location": {"kind": "docx_block", "block": 1}, "_origin": "native_extraction"}
    read_table = {"page": None, "category": "table", "content": {"text": "", "html": table},
                  "source_location": {"kind": "docx_block", "block": 2}, "_origin": "visual_analysis",
                  "_asset_id": "d" * 64, "_visual_id": "image-0", "_reader": "upstage"}
    output = ParserOutput(DocumentId("d1"), DocumentFormat.DOCX, "native_docx", [source_table, read_table],
                          parser_provider="paddle_vl")
    build = build_model(output, BuildOptions(generation=Generation(0), attempt_id=AttemptId("a1")))
    sources = table_sources(output, build)
    by_origin = {element.provenance.origin: sources[element.element_id]().origin
                 for element in build.elements if element.element_id in sources}
    assert by_origin == {Origin.SOURCE: "source", Origin.MODEL_GENERATED: "parser"}
    provider = {element.provenance.origin: sources[element.element_id]().provider
                for element in build.elements if element.element_id in sources}
    assert provider == {Origin.SOURCE: "native_docx", Origin.MODEL_GENERATED: "upstage"}  # the table's own reader


# --- HWP (binary): a real document with tables and pictures -----------------------------------------------------


HWP = "tests/fixtures/hwp/document-with-tables-images.hwp"


def test_every_picture_of_a_real_hwp_is_identified_and_its_bytes_are_fetched_apart():
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local
    from indexer.ingestion.routes.native_images import fetch, identify, local_images

    path = Path(HWP)
    content = read_local(path, DocumentFormat.HWP)
    images = identify(path, DocumentFormat.HWP, content)
    assert local_images(content), "the fixture holds pictures"
    assert [image.ref for image in images] == list(dict.fromkeys(element["_source_ref"]
                                                                 for element in local_images(content)))
    digests = {image.digest for image in images}
    data, oversize = fetch(path, DocumentFormat.HWP, digests)
    assert set(data) == digests and not oversize  # identified first, bytes obtained for the ones asked for
    assert not fetch(path, DocumentFormat.HWP, set())[0]


def test_a_real_hwp_is_read_by_its_pictures_alone(world):
    document_id = world.upload(Path(HWP).read_bytes(), name="p.hwp").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert world.parser.requests and all(request.format in ("png", "jpg") for request in world.parser.requests)
    assert not [request for request in world.parser.requests if request.format == "hwp"]  # never the document


# --- XLSX read in parts: the identifying read sees what the local reading saw ----------------------------------


def _big_xlsx(shade: int) -> bytes:
    """A sheet with a picture, and a data sheet beyond the direct-extraction limits (read as a stream)."""
    book = Workbook()
    pictured = book.active
    pictured.title = "Pic"
    pictured["A1"] = "항목"
    pictured.add_image(XlsxImage(io.BytesIO(_png(shade))), "C3")
    big = book.create_sheet("Big")
    big.append(["id", "value", "label"])
    for row in range(1, 6001):
        big.append([row, row * 2, f"r{row}"])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_a_workbook_with_a_streamed_sheet_still_reads_its_pictures(world):
    world.parser.figures = {INVOICE: "invoice total"}
    document_id = world.upload(_big_xlsx(INVOICE), name="p.xlsx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert _sent(world) == [INVOICE]
    assert "invoice total" in {element.text for element in _elements(world, document_id)}


def test_chart_previews_drawn_by_the_system_take_no_picture_slot_and_are_not_rendered_again(monkeypatch):
    from indexer.parsing.native_documents import NativeExtractor

    extractor = NativeExtractor(None, "native_text", keep_images=True)
    extractor.image(lambda: _png(LOGO), "png", None, preview=True)
    extractor.image(lambda: _png(INVOICE), "png", None)
    assert len(extractor.assets) == 1  # the preview is not a picture of the source


# --- the status tells how many pictures were read and how many were not -----------------------------------------


def test_the_status_tells_how_many_pictures_were_read_failed_or_left_unread(world):
    from dataclasses import replace

    from tests.support.ingestion import USER, context

    world.ingestion.runtime.settings = replace(world.ingestion.runtime.settings, layout_unit_attempts=1)
    world.parser.figures = {LOGO: "company logo"}
    original = world.parser._parse

    def parse(request):
        if world.parser.held(request)[1] == INVOICE:
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(_docx(LOGO, INVOICE, LOGO), name="p.docx").document_id
    world.run()
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert (reading.images.units, reading.images.done, reading.images.failed, reading.images.waiting) == (2, 1, 1, 0)
    assert reading.units == reading.images  # a document of this format has pictures as its only calls


def test_a_document_without_a_parser_call_has_no_reading_summary(world):
    from tests.support.ingestion import USER, context

    document_id = world.upload(_docx(), name="p.docx").document_id
    world.run()
    assert world.ingestion.control.status(context(USER), document_id).reading is None


# --- security: what is read in a picture is assessed before it is provided --------------------------------------


@pytest.mark.parametrize("kind", SOURCES)
def test_a_marking_read_in_a_picture_holds_the_document_for_approval(world, kind):
    from tests.support.ingestion import USER, context

    world.parser.figures = {INVOICE: "기밀 사항 4,200"}
    document_id = world.upload(SOURCES[kind](INVOICE), name=f"p.{kind}").document_id
    world.run()
    view = world.ingestion.control.status(context(USER), document_id)
    assert view.approval_state == "pending" and not view.searchable  # the text of the picture was judged too


# --- the quality gate: a picture's reading is a supplement, not a share of the body's failures ---------------------


def _hold_policy(world):
    from dataclasses import replace

    from indexer.ingestion.quality import QualityPolicy

    world.ingestion.runtime.settings = replace(
        world.ingestion.runtime.settings, layout_unit_attempts=1,
        quality=QualityPolicy(0.5, 0.5, "hold_for_review"))


def _failing_parser(world):
    def parse(request):
        raise BAD

    world.parser._parse = parse


def _pictures_only_docx(*shades: int) -> bytes:
    from docx import Document

    document = Document()
    for shade in shades:
        document.add_picture(io.BytesIO(_png(shade)))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("pictures", [(LOGO,), (LOGO, INVOICE), (LOGO, INVOICE, 10, 20, 30)])
def test_failed_pictures_never_hold_a_document_whose_body_was_read(world, pictures):
    _hold_policy(world)
    _failing_parser(world)
    document_id = world.upload(_docx(*pictures), name="p.docx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"  # however many pictures failed
    assert CoverageGapReason.FAILED in _gap_reasons(world, document_id)  # the gaps stay in the coverage


def test_a_document_of_pictures_alone_keeps_the_whole_gate(world):
    _hold_policy(world)
    _failing_parser(world)
    document_id = world.upload(_pictures_only_docx(LOGO, INVOICE), name="p.docx").document_id
    world.run()
    assert world.phase(document_id) == "held_for_review"  # nothing valid was extracted


def test_a_picture_the_source_could_not_identify_is_counted_as_one_left_unread():
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.layout import plan_units

    picture = {"id": "image-3", "page": None, "category": "image", "content": {"text": "", "html": ""},
               "source_location": None, "_origin": "native_image", "_asset_id": None, "_visual_id": "image-3"}
    units = plan_units(DocumentFormat.HWP, [], LocalContent("native_hwp", [picture], True), 10, NativeImages([]))
    assert [(unit.unit_id, unit.image) for unit in units] == [("image-x0", "unidentified-0")]


def test_the_provider_label_of_a_document_read_by_two_parsers_names_both():
    from indexer.ingestion.routes.layout import reader_of

    assert reader_of({"a": {"provider": "upstage"}, "b": {"provider": "paddle_vl"}, "c": {"provider": "upstage"}}) \
        == "paddle_vl+upstage"
    assert reader_of({}) is None


def test_a_scanned_pages_own_image_is_the_page_not_a_picture_for_the_quality_gate():
    from indexer.contract.common import AttemptId, DocumentId, Generation
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.model_build import BuildOptions, build_model
    from indexer.ingestion.parser_output import ParserOutput
    from indexer.ingestion.quality import QualityPolicy, evaluate

    def page(number, **mark):
        return {"page": number, "category": "image", "content": {"text": "", "html": ""},
                "coordinates": [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}, {"x": 0, "y": 1}],
                "_origin": "native_image", "_asset_id": f"{number:064d}", **mark}

    def text(number):
        return {"page": number, "category": "paragraph", "content": {"text": f"본문 {number}", "html": ""}}

    # pages 1-2: their own scan images whose read failed (not sent alone); pages 3-4: text
    elements = [page(1, _failed="image"), page(2, _failed="image"), text(3), text(4)]
    build = build_model(ParserOutput(DocumentId("d1"), DocumentFormat.PDF, "pdf", elements, page_count=4),
                        BuildOptions(generation=Generation(0), attempt_id=AttemptId("a1")))
    report = evaluate(build, QualityPolicy(0.6, 0.3, "hold_for_review"))
    assert report.failed_region_ratio == 0.5 and report.held  # the pages' failures keep the whole gate
    # the same regions as individual pictures sent alone are a supplement, left out of the ratio
    elements = [page(1, _failed="image", _picture=True), page(2, _failed="image", _picture=True), text(3), text(4)]
    build = build_model(ParserOutput(DocumentId("d1"), DocumentFormat.PDF, "pdf", elements, page_count=4),
                        BuildOptions(generation=Generation(0), attempt_id=AttemptId("a1")))
    assert evaluate(build, QualityPolicy(0.6, 0.3, "hold_for_review")).failed_region_ratio == 0.0


# --- identity by what the source says, the limits on what is read now, and the gate's content ----------------


def _xlsx_two_pictures_at_one_anchor_first_undecodable() -> bytes:
    from zipfile import ZIP_DEFLATED

    book = Workbook()
    sheet = book.active
    sheet.title = "Scan"
    sheet["A1"] = "항목"
    for shade in (LOGO, INVOICE):
        sheet.add_image(XlsxImage(io.BytesIO(_png(shade))), "C3")  # the same anchor, one after the other
    buffer = io.BytesIO()
    book.save(buffer)
    out = io.BytesIO()
    with ZipFile(io.BytesIO(buffer.getvalue())) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info)
            target.writestr(info, b"not a picture at all" if info.filename.endswith("image1.png") else data)
    return out.getvalue()


def test_a_picture_the_spreadsheet_reader_drops_never_lends_its_place_to_another(world):
    world.parser.figures = {LOGO: "company logo", INVOICE: "invoice total"}
    document_id = world.upload(_xlsx_two_pictures_at_one_anchor_first_undecodable(), name="p.xlsx").document_id
    world.run()
    texts = [element.text for element in _elements(world, document_id)]
    assert _sent(world) == [INVOICE] and texts.count("invoice total") == 1 and "company logo" not in texts
    assert CoverageGapReason.FAILED in _gap_reasons(world, document_id)  # the first stays an unread picture


def test_the_limits_choose_among_the_pictures_still_to_read_so_a_reprocess_reaches_the_101st(world):
    from tests.support.ingestion import USER, context

    shades = list(range(1, 102))  # 101 distinct pictures: the first extraction reads 100
    world.parser.figures = {shade: f"text {shade}" for shade in shades}
    document_id = world.upload(_docx(*shades), name="p.docx").document_id
    world.run()
    assert len(_sent(world)) == 100 and "text 101" not in {element.text for element in _elements(world, document_id)}
    sent = len(world.parser.sent)
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    world.run()
    assert [held for kind, held in world.parser.sent[sent:] if kind == "png"] == [101]
    assert "text 101" in {element.text for element in _elements(world, document_id)}


def test_a_stored_plan_without_its_list_of_lost_pages_is_read_from_its_answers():
    import json
    from contextlib import contextmanager

    from indexer.ingestion.workers.layout_run import lost_pages, unread_ranges

    answers = {"a": {"confirmed_pages": [1, 3], "failed_pages": [2, 4]}, "b": {"confirmed_pages": [4]}}

    class Objects:
        @contextmanager
        def get(self, key):
            yield io.BytesIO(json.dumps(answers[key]).encode())

    state = {"units": [{"unit_id": "pages-1-4", "pages": [1, 2, 3, 4], "image": None},
                       {"unit_id": "pages-5-9", "pages": [5, 6, 7, 8, 9], "image": None},
                       {"unit_id": "image-x0", "pages": [], "image": "unidentified-0"},
                       {"unit_id": "image-ab", "pages": [], "image": "ab"}],
             "results": {"pages-1-4": "a", "pages-9-9": "b"}, "unreadable": {"image-x0": "unidentified"}}
    assert lost_pages(state, Objects()) == [2]  # page 4 failed in one answer and was confirmed by another
    unread, readable = unread_ranges(state, Objects())
    assert (unread, readable) == (5 + 1 + 1 + 1, 5 + 1 + 1)  # pages 5-9, two pictures, page 2; not the one recorded unreadable


def test_a_deck_of_pictures_alone_is_not_made_content_by_the_slide_labels_the_system_writes(world):
    _hold_policy(world)
    _failing_parser(world)
    document_id = world.upload(_pptx(LOGO, text=False), name="p.pptx").document_id
    world.run()
    assert world.phase(document_id) == "held_for_review"  # "슬라이드 1" is a label, not something the source holds


# --- plan kept without a parser call, PDF page and picture states, BMP identity, HWP choice, readable pictures ----


class _NoModel(Exception):
    error = type("E", (), {"code": "MODEL_UNAVAILABLE", "message": "no parser", "retryable": False})()


def test_the_plan_is_kept_when_no_parser_is_ever_called(world):
    from tests.support.ingestion import USER, context

    def refuse(*args, **kwargs):
        raise _NoModel()

    world.parser.decide = world.parser.invoke = refuse
    document_id = world.upload(_docx(LOGO, INVOICE), name="p.docx").document_id
    world.run()
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert reading is not None and reading.unprocessed == 2 and reading.images.waiting == 2


def test_pictures_the_source_cannot_give_are_unread_and_not_reprocessable_and_the_plan_says_so(world, monkeypatch):
    from tests.support.ingestion import USER, context

    monkeypatch.setattr("indexer.parsing.native_documents.MAX_IMAGE_BYTES", 10)  # no attachment can be told apart
    document_id = world.upload(Path(HWP).read_bytes(), name="p.hwp").document_id
    world.run()
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert reading.unprocessed > 0 and reading.reprocessable == 0 and "꺼낼 수 없는" in reading.reprocess_unavailable


def test_the_identification_of_hwp_pictures_does_not_depend_on_what_is_fetched(monkeypatch):
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local
    from indexer.ingestion.routes.native_images import fetch, identify

    path = Path(HWP)
    content = read_local(path, DocumentFormat.HWP)
    everything = identify(path, DocumentFormat.HWP, content)
    one = everything[0].digest
    assert set(fetch(path, DocumentFormat.HWP, {one})[0]) == {one}
    monkeypatch.setattr("indexer.parsing.native_documents.MAX_IMAGES_BYTES", 1)  # a total limit is for what is held
    assert identify(path, DocumentFormat.HWP, content) == everything
    assert not fetch(path, DocumentFormat.HWP, {one})[0]


def test_a_source_that_cannot_be_read_now_is_not_a_picture_that_cannot_be_read(monkeypatch):
    from indexer.contract.documents import DocumentFormat
    from indexer.contracts import IndexerError
    from indexer.ingestion.routes.local import read_local
    from indexer.ingestion.routes.native_images import PicturesUnavailable, fetch, identify

    path = Path(HWP)
    content = read_local(path, DocumentFormat.HWP)

    def timeout(self, source, kind):
        raise IndexerError("NATIVE_EXTRACTION_FAILED", "timed out", 422)

    monkeypatch.setattr("indexer.parsing.native_documents.NativeExtractor.extract", timeout)
    with pytest.raises(PicturesUnavailable):
        identify(path, DocumentFormat.HWP, content)  # not "no pictures identified"
    with pytest.raises(PicturesUnavailable):
        fetch(path, DocumentFormat.HWP, {"x"})


def test_a_failed_page_is_read_again_even_when_a_picture_drawn_on_it_is_still_unread(world):
    from dataclasses import replace

    from indexer.ingestion.quality import QualityPolicy

    from tests.support.ingestion import pdf_bytes, with_image

    world.ingestion.runtime.settings = replace(world.ingestion.runtime.settings, layout_unit_attempts=1,
                                               quality=QualityPolicy(1.0, 1.0, "publish_with_warnings"))
    world.parser.pages = {1: "one"}
    world.parser.failed = {1}
    world.parser.figures = {128: "logo text"}
    original = world.parser._parse

    def parse(request):
        if request.format != "pdf":
            raise BAD
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(with_image(pdf_bytes("one"), 1), name="p.pdf").document_id
    world.run()
    world.parser.failed = set()
    world.parser._parse = original
    sent = len(world.parser.sent)
    from tests.support.ingestion import USER, context
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    world.run()
    assert ("pdf", (1,)) in world.parser.sent[sent:] and ("png", 128) in world.parser.sent[sent:]
    assert world.ingestion.control.status(context(USER), document_id).reading.unprocessed == 0


def test_a_bmp_in_a_workbook_is_identified_by_its_own_bytes_and_converted_only_for_the_ocr(world):
    from zipfile import ZIP_DEFLATED

    book = Workbook()
    sheet = book.active
    sheet.title = "Scan"
    sheet["A1"] = "항목"
    sheet.add_image(XlsxImage(io.BytesIO(_png(INVOICE))), "C3")
    buffer = io.BytesIO()
    book.save(buffer)
    bmp = io.BytesIO()
    Image.new("L", (32, 32), INVOICE).save(bmp, format="BMP")
    out = io.BytesIO()
    with ZipFile(io.BytesIO(buffer.getvalue())) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for info in source.infolist():
            target.writestr(info, bmp.getvalue() if info.filename.endswith("image1.png") else source.read(info))
    world.parser.figures = {(INVOICE, INVOICE, INVOICE): "invoice total"}  # converted for the OCR to RGB
    document_id = world.upload(out.getvalue(), name="p.xlsx").document_id
    world.run()
    assert "invoice total" in {element.text for element in _elements(world, document_id)}


def test_what_the_plan_recorded_unreadable_is_unread_and_not_reprocessable():
    from indexer.ingestion.workers.layout_run import unread_ranges

    def unit(name, digest):
        return {"unit_id": name, "pages": [], "image": digest}

    state = {"units": [unit("image-a", "a"), unit("image-b", "b"), unit("image-c", "c")], "results": {},
             "unreadable": {"image-b": "형식", "image-c": "손상"}}
    assert unread_ranges(state) == (3, 1)  # all three unread, only the first is something a reprocess can read


# --- readable is what the common preparation says, the limit applies to what can be read, streamed sheets draw too ---


def _docx_with(*pictures: bytes) -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph("본문")
    for data in pictures:
        document.add_picture(io.BytesIO(data))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _animated_gif(shade: int) -> bytes:
    buffer = io.BytesIO()
    first, second = Image.new("L", (8, 8), shade), Image.new("L", (8, 8), 255 - shade)
    first.save(buffer, format="GIF", save_all=True, append_images=[second])
    return buffer.getvalue()


def test_pictures_the_ocr_cannot_be_given_take_no_place_in_the_count_of_calls(world):
    from tests.support.ingestion import USER, context

    world.parser.figures = {INVOICE: "invoice total"}
    # 100 many-frame pictures (the preparation refuses them) before the one that can be read
    pictures = [_animated_gif(shade) for shade in range(1, 101)] + [_png(INVOICE)]
    document_id = world.upload(_docx_with(*pictures), name="p.docx").document_id
    world.run()
    assert _sent(world) == [INVOICE] and "invoice total" in {element.text for element in _elements(world, document_id)}
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert reading.unprocessed == 100 and reading.reprocessable == 0  # identified, not readable, not read


def test_a_streamed_sheet_draws_pictures_that_are_read_like_any_others(world):
    book = Workbook()
    big = book.active
    big.title = "Big"
    big.append(["id", "value", "label"])
    for row in range(1, 6001):
        big.append([row, row * 2, f"r{row}"])
    big.add_image(XlsxImage(io.BytesIO(_png(INVOICE))), "E2")
    buffer = io.BytesIO()
    book.save(buffer)
    world.parser.figures = {INVOICE: "invoice total"}
    document_id = world.upload(buffer.getvalue(), name="p.xlsx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published" and _sent(world) == [INVOICE]
    found = [element for element in _elements(world, document_id) if element.text == "invoice total"]
    assert len(found) == 1 and found[0].source_locations[0].sheet_name == "Big"


def test_a_workbook_of_pictures_alone_is_not_made_content_by_its_sheet_names(world):
    _hold_policy(world)
    _failing_parser(world)
    book = Workbook()
    book.active.title = "Scan"
    book.active.add_image(XlsxImage(io.BytesIO(_png(LOGO))), "C3")
    buffer = io.BytesIO()
    book.save(buffer)
    document_id = world.upload(buffer.getvalue(), name="p.xlsx").document_id
    world.run()
    assert world.phase(document_id) == "held_for_review"  # a sheet's name says where, not what


# --- one flow: identify -> select -> obtain -> prepare -> read; each step decides only its own -------------------


def _two_sheets(big_first: bool) -> bytes:
    """A streamed (large) sheet with two pictures and a normal sheet with two pictures, in the given order."""
    book = Workbook()
    normal = book.active
    normal.title = "Small"
    normal["A1"] = "항목"
    big = book.create_sheet("Big", 0 if big_first else None)
    big.append(["id", "value", "label"])
    for row in range(1, 6001):
        big.append([row, row * 2, f"r{row}"])
    for sheet, shades in ((big, (10, 20)), (normal, (30, 40))):
        for offset, shade in enumerate(shades):
            sheet.add_image(XlsxImage(io.BytesIO(_png(shade))), f"E{2 + offset * 20}")
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_the_pictures_obtained_are_the_ones_the_plan_reads_whatever_sheet_draws_them(world, monkeypatch):
    for module in ("indexer.ingestion.workers.layout_run", "indexer.parsing.native_documents"):
        monkeypatch.setattr(f"{module}.MAX_IMAGES", 2)  # two calls an extraction
    world.parser.figures = {10: "a", 20: "b", 30: "c", 40: "d"}
    document_id = world.upload(_two_sheets(big_first=True), name="p.xlsx").document_id
    world.run()
    assert _sent(world) == [10, 20]  # the plan's first two, the streamed sheet's: obtained for the reading itself
    assert {"a", "b"} <= {element.text for element in _elements(world, document_id)}


def test_a_picture_placed_by_position_alone_keeps_its_sheet(world):
    from zipfile import ZIP_DEFLATED

    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local
    from indexer.ingestion.routes.native_images import local_images

    for big in (False, True):
        data = _two_sheets(big_first=big)
        out = io.BytesIO()
        with ZipFile(io.BytesIO(data)) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
            for info in source.infolist():
                raw = source.read(info)
                if info.filename.startswith("xl/drawings/drawing"):
                    import re

                    text = raw.decode()
                    text = re.sub(r"<xdr:from>.*?</xdr:from>", '<xdr:pos x="0" y="0"/>', text, flags=re.DOTALL)
                    text = text.replace("oneCellAnchor", "absoluteAnchor").replace("twoCellAnchor", "absoluteAnchor")
                    raw = text.encode()
                target.writestr(info, raw)
        path = Path(f"/tmp/absolute-{big}.xlsx")
        path.write_bytes(out.getvalue())
        sheets = {element["source_location"]["sheet"] for element in local_images(read_local(path, DocumentFormat.XLSX))}
        assert sheets == {"Big", "Small"}  # what is known of the place is kept, whatever is not


def _corrupt_png() -> bytes:
    return _png(LOGO)[:40] + b"damaged"  # a PNG by its signature, no picture by its content


def test_a_damaged_picture_is_unreadable_on_its_bytes_and_takes_no_place_among_the_calls(world, monkeypatch):
    from tests.support.ingestion import USER, context

    for module in ("indexer.ingestion.workers.layout_run", "indexer.parsing.native_documents"):
        monkeypatch.setattr(f"{module}.MAX_IMAGES", 1)
    world.parser.figures = {INVOICE: "invoice total"}
    from zipfile import ZIP_DEFLATED

    good = _docx_with(_png(LOGO), _png(INVOICE))  # the first picture's payload is damaged in the package
    out = io.BytesIO()
    with ZipFile(io.BytesIO(good)) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info)
            target.writestr(info, _corrupt_png() if data == _png(LOGO) else data)
    document_id = world.upload(out.getvalue(), name="p.docx").document_id
    world.run()
    assert _sent(world) == [INVOICE]  # the damaged one did not use the one place there is
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert reading.unprocessed == 1 and reading.reprocessable == 0


def test_a_source_that_cannot_be_read_just_now_is_tried_again_and_never_recorded_unreadable(world, monkeypatch):
    from indexer.ingestion.routes import native_images
    from indexer.ingestion.workers import layout_run

    from tests.support.ingestion import USER, context

    real, calls = native_images.fetch, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise native_images.PicturesUnavailable("TimeoutError")
        return real(*args, **kwargs)

    monkeypatch.setattr(layout_run, "fetch", flaky)
    world.parser.figures = {INVOICE: "invoice total"}
    document_id = world.upload(_docx(INVOICE), name="p.docx").document_id
    world.run()
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published" and "invoice total" in {
        element.text for element in _elements(world, document_id)}
    reading = world.ingestion.control.status(context(USER), document_id).reading
    assert reading.unprocessed == 0 and len(calls) == 2


def test_a_source_that_cannot_be_identified_just_now_is_not_a_document_without_pictures(world, monkeypatch):
    from indexer.ingestion.routes import native_images
    from indexer.ingestion.workers import layout_run

    real, calls = native_images.identify, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise native_images.PicturesUnavailable("TimeoutError")
        return real(*args, **kwargs)

    monkeypatch.setattr(layout_run, "identify", flaky)
    document_id = world.upload(Path(HWP).read_bytes(), name="p.hwp").document_id
    world.run()
    assert world.phase(document_id) != "basic_published"  # not planned as having no pictures: the job waits
    world.clock.advance(minutes=1)
    world.run()
    assert world.phase(document_id) == "basic_published" and world.parser.requests


# --- links by what the source gives, not by a reading's numbering; new facts; one reservation; the plan's order ---


def _content_of(*refs: str, first_index: int = 0) -> LocalContent:
    pictures = [{"id": f"image-{first_index + n}", "page": None, "category": "image",
                 "content": {"text": "", "html": ""}, "source_location": {"kind": "pptx_slide", "slide": 1},
                 "_origin": "native_image", "_asset_id": None, "_visual_id": f"image-{first_index + n}",
                 "_source_ref": ref} for n, ref in enumerate(refs)]
    return LocalContent("native_pptx", pictures, True)


def test_a_reading_is_linked_to_the_picture_by_its_reference_whatever_number_a_reading_gave_it():
    refs = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]
    images = NativeImages([NativeImage(refs[0], "a" * 64, "png", 10), NativeImage(refs[1], "b" * 64, "png", 10)])
    units = [LayoutUnit("image-" + "a" * 16, (), "a" * 64), LayoutUnit("image-" + "b" * 16, (), "b" * 64)]
    done = {units[0].unit_id: _reading(units[0].unit_id, "text of A"),
            units[1].unit_id: _reading(units[1].unit_id, "text of B")}
    for first in (0, 1):  # a chart preview that renders in one reading and not in the other shifts every number
        elements = assemble_native(_content_of(*refs, first_index=first), units, done, [], images).elements
        texts = [item["content"]["text"] for item in elements if item.get("_origin") == "visual_analysis"]
        assert texts == ["text of A", "text of B"]


def _docx_of(*pictures: bytes) -> bytes:
    return _docx_with(*pictures)


def test_what_a_reprocess_found_unreadable_is_known_to_the_next_even_though_it_published_nothing(world, monkeypatch):
    from zipfile import ZIP_DEFLATED

    from indexer.ingestion.errors import IngestionError

    from tests.support.ingestion import USER, context

    for module in ("indexer.ingestion.workers.layout_run", "indexer.parsing.native_documents"):
        monkeypatch.setattr(f"{module}.MAX_IMAGES", 1)
    good = _docx_of(_png(LOGO), _png(INVOICE))
    out = io.BytesIO()
    with ZipFile(io.BytesIO(good)) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info)
            target.writestr(info, _corrupt_png() if data == _png(INVOICE) else data)
    world.parser.figures = {LOGO: "company logo"}
    document_id = world.upload(out.getvalue(), name="p.docx").document_id
    world.run()  # one picture read, the other left by the limit
    status = lambda: world.ingestion.control.status(context(USER), document_id).reading
    assert status().unprocessed == 1 and status().reprocessable == 1 and status().reprocess_unavailable is None
    world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    world.run()  # it finds the picture damaged: nothing new to publish, but something new is known
    assert _extract_job(world, document_id).result["unchanged"] is True
    assert status().unprocessed == 1 and status().reprocessable == 0 and status().reprocess_unavailable
    with pytest.raises(IngestionError):
        world.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")


def _extract_job(world, document_id):
    return [job for job in world.stores.jobs.list_for_document(document_id) if job.job.job_kind.value == "extract"][-1]


def test_a_request_that_never_reached_the_parser_gives_back_the_whole_reservation(world, monkeypatch):
    from indexer.contracts import IndexerError

    for module in ("indexer.ingestion.workers.layout_run", "indexer.parsing.native_documents"):
        monkeypatch.setattr(f"{module}.MAX_IMAGES", 1)
    world.parser.figures = {INVOICE: "invoice total"}
    original, calls = world.parser._parse, []

    def parse(request):
        calls.append(1)
        if len(calls) == 1:
            raise IndexerError("PARSER_CONNECTION_FAILED", "unreachable", 503, retryable=True)
        return original(request)

    world.parser._parse = parse
    document_id = world.upload(_docx(INVOICE), name="p.docx").document_id
    world.run()
    world.clock.advance(minutes=1)
    world.run()
    assert "invoice total" in {element.text for element in _elements(world, document_id)}  # the one place was kept


def test_the_bytes_of_pictures_are_obtained_in_the_order_asked_so_the_first_is_never_left_out(monkeypatch):
    import hashlib

    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.native_images import fetch

    from tests.support.ingestion import USER  # noqa: F401
    path = Path("/tmp/order.docx")
    first, second = _png(LOGO), _png(INVOICE)
    path.write_bytes(_docx_of(first, second))  # the package holds them in this order
    digest = {data: hashlib.sha256(data).hexdigest() for data in (first, second)}
    monkeypatch.setattr("indexer.parsing.native_documents.MAX_IMAGES_BYTES", len(second) + 1)  # room for one
    kept, _ = fetch(path, DocumentFormat.DOCX, [digest[second], digest[first]])
    assert list(kept) == [digest[second]]  # the one asked for first, not the one the package holds first
