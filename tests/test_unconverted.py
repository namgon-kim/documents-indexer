"""What an Office or HWP source holds and the reading does not give is recorded in the content, with what it is, and
said in the document's quality warnings, whatever kept it from being read (contract 3.6)."""
import io
import re
import struct
from zipfile import ZipFile

import pytest
from docx import Document
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.documents import DocumentFormat
from indexer.contract.jobs import JobKind
from indexer.contract.source_units import EvidenceKind
from indexer.contract.values import CoverageGapReason, ElementPurpose
from indexer.ingestion.routes.local import read_local
from indexer.tools.common import element_evidence
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.drawing.image import Image as XlsxImage
from pptx import Presentation
from pptx.chart.data import CategoryChartData

from tests.support.contract_suite import implementations
from tests.support.ingestion import memory_world, postgres_world
from tests.test_native_image_reading import SOURCES, _big_xlsx, _png

world = implementations(memory=memory_world, postgres=postgres_world)

_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_METAFILES = {
    "emf": (struct.pack("<II4i4iIIIIHHIII2i2i", 1, 88, 0, 0, 99, 99, 0, 0, 2600, 2600, 0x464D4520, 0x10000, 108, 2, 1,
                        0, 0, 0, 0, 1920, 1080, 508, 286) + struct.pack("<IIIII", 14, 20, 0, 16, 20), "image/x-emf"),
    "wmf": (struct.pack("<IHhhhhHI", 0x9AC6CDD7, 0, 0, 0, 100, 100, 1440, 0) + bytes(20), "image/x-wmf"),
}


def _rewrite(data: bytes, edit) -> bytes:
    with ZipFile(io.BytesIO(data)) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    edit(parts)
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return buffer.getvalue()


def _with_metafile(kind: str, suffix: str) -> bytes:
    payload, content_type = _METAFILES[suffix]

    def edit(parts):
        media = next(name for name in parts if "/media/" in name or "BinData/" in name)
        renamed = media.rsplit(".", 1)[0] + "." + suffix
        del parts[media]
        parts[renamed] = payload
        old, new = media.rsplit("/", 1)[-1].encode(), renamed.rsplit("/", 1)[-1].encode()
        for name in [name for name in parts if name.endswith((".rels", ".hpf"))]:
            parts[name] = parts[name].replace(old, new)
        if "[Content_Types].xml" in parts:
            parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
                b"</Types>", f'<Default Extension="{suffix}" ContentType="{content_type}"/></Types>'.encode())

    return _rewrite(SOURCES[kind](90), edit)


def _docx_with(run: str) -> bytes:
    def edit(parts):
        parts["word/document.xml"] = parts["word/document.xml"].replace(
            b"<w:sectPr", f"<w:p><w:r>{run}</w:r></w:p><w:sectPr".encode(), 1)

    document = Document()
    document.add_paragraph("본문")
    buffer = io.BytesIO()
    document.save(buffer)
    return _rewrite(buffer.getvalue(), edit)


def _linked(kind: str, part: str) -> bytes:
    def edit(parts):
        parts[part] = parts[part].replace(b"r:embed=", b"r:link=")

    return _rewrite(SOURCES[kind](90), edit)


def _deck(add) -> bytes:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, 100000, 100000).text_frame.text = "본문"
    add(slide)
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def _chart(slide) -> None:
    data = CategoryChartData()
    data.categories = ["a", "b"]
    data.add_series("s", (1, 2))
    slide.shapes.add_chart(51, 0, 0, 1000000, 1000000, data)


def _alternate(data: bytes) -> bytes:
    def edit(parts):
        parts["ppt/slides/slide1.xml"] = parts["ppt/slides/slide1.xml"].replace(
            b"</p:spTree>", b'<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/'
            b'2006"><mc:Choice Requires="a14"><p:sp/></mc:Choice></mc:AlternateContent></p:spTree>')

    return _rewrite(data, edit)


def _chartsheet() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.append(["a", 1])
    sheet.append(["b", 2])
    chart = BarChart()
    chart.title = "매출"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=2))
    book.create_chartsheet("Chart").add_chart(chart)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _xlsx_picture_sheet() -> bytes:
    book = Workbook()
    book.active["A1"] = "항목"
    book.active.add_image(XlsxImage(io.BytesIO(_png(90))), "C3")
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _hwpx_objects() -> bytes:
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("Contents/content.hpf", "<package/>")
        archive.writestr("Contents/section0.xml", "<section><p><run><t>본문</t><chart/><ole/></run></p></section>")
    return buffer.getvalue()


def _xlsx_smartart() -> bytes:
    def edit(parts):
        drawing = parts["xl/drawings/drawing1.xml"]
        parts["xl/drawings/drawing1.xml"] = drawing.replace(
            b"</wsDr>", b'<absoluteAnchor><pos x="0" y="0"/><ext cx="1" cy="1"/><graphicFrame><d:relIds '
            b'xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram"/></graphicFrame><clientData/>'
            b"</absoluteAnchor></wsDr>")

    return _rewrite(_xlsx_picture_sheet(), edit)


def _xlsx_ole(data: bytes) -> bytes:
    def edit(parts):
        name = "xl/worksheets/_rels/sheet1.xml.rels"
        relation = f'<Relationship Id="rIdOle" Type="{_R}/oleObject" Target="../embeddings/oleObject1.bin"/>'.encode()
        parts[name] = parts[name].replace(b"</Relationships>", relation + b"</Relationships>")
        parts["xl/embeddings/oleObject1.bin"] = b"x"

    return _rewrite(data, edit)


# (format, source, what must be said of it: `_unconverted` kinds of the lines added)
_NOT_READ = {
    "docx-ole": ("docx", _docx_with('<w:object><o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" '
                                    'ProgID="Excel.Sheet.12"/></w:object>'), ["object"]),
    "docx-smartart": ("docx", _docx_with('<w:drawing><d:relIds xmlns:d="http://schemas.openxmlformats.org/drawingml/'
                                         '2006/diagram"/></w:drawing>'), ["object"]),
    "docx-chart": ("docx", _docx_with('<w:drawing><c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/'
                                      f'chart" xmlns:r="{_R}" r:id="rIdNone"/></w:drawing>'), ["chart"]),
    "pptx-chart": ("pptx", _deck(_chart), ["chart"]),
    "pptx-ole": ("pptx", _deck(lambda slide: slide.shapes.add_ole_object(io.BytesIO(b"x"), "Excel.Sheet.12", 0, 0)),
                 ["object"]),
    "pptx-alternate": ("pptx", _alternate(_deck(lambda slide: None)), ["object"]),
    "xlsx-chartsheet": ("xlsx", _chartsheet(), ["chart"]),
    "xlsx-smartart": ("xlsx", _xlsx_smartart(), ["object"]),
    "xlsx-ole": ("xlsx", _xlsx_ole(_xlsx_picture_sheet()), ["object"]),
    "hwpx-chart-ole": ("hwpx", _hwpx_objects(), ["chart", "object"]),
}

# sources whose picture is there and cannot be read
_UNREADABLE = {
    **{f"{kind}-{suffix}": (kind, _with_metafile(kind, suffix))
       for kind in ("docx", "pptx", "xlsx", "hwpx") for suffix in _METAFILES},
    "docx-linked": ("docx", _linked("docx", "word/document.xml")),
    "pptx-linked": ("pptx", _linked("pptx", "ppt/slides/slide2.xml")),
    "xlsx-linked": ("xlsx", _rewrite(_xlsx_picture_sheet(), lambda parts: parts.__setitem__(
        "xl/drawings/drawing1.xml", parts["xl/drawings/drawing1.xml"].replace(b"r:embed=", b"r:link=")))),
}


def _read(tmp_path, kind, data):
    path = tmp_path / f"source.{kind}"
    path.write_bytes(data)
    return read_local(path, DocumentFormat(kind)).elements


@pytest.mark.parametrize("case", _NOT_READ)
def test_an_object_the_reading_does_not_give_is_recorded(tmp_path, case):
    kind, data, expected = _NOT_READ[case]
    said = [element for element in _read(tmp_path, kind, data) if element.get("_unconverted")]
    assert [element["_unconverted"] for element in said] == expected
    assert all(element["content"]["text"].startswith("[미변환 ") for element in said)


def test_a_vml_picture_is_a_picture_of_the_source_and_its_fallback_copy_is_not_a_second_one(tmp_path):
    def vml(parts):
        body = parts["word/document.xml"].decode()
        rel = re.search(r'r:embed="(\w+)"', body).group(1)
        shape = (f'<w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:imagedata r:id="{rel}"/></v:shape>'
                 "</w:pict>")
        drawing = re.search(r"<w:drawing>.*?</w:drawing>", body, re.DOTALL).group(0)
        twice = ('<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
                 f'<mc:Choice Requires="wps">{drawing}</mc:Choice><mc:Fallback>{shape}</mc:Fallback>'
                 "</mc:AlternateContent>")
        parts["word/document.xml"] = body.replace(drawing, twice + shape).encode()

    elements = _read(tmp_path, "docx", _rewrite(SOURCES["docx"](90), vml))
    assert [element["category"] for element in elements].count("image") == 2  # the alternative once, and the plain one


def test_a_picture_that_fills_a_shape_is_a_picture_of_the_slide(tmp_path):
    def fill(parts):
        slide = parts["ppt/slides/slide2.xml"].decode()
        picture = re.search(r"<p:pic>.*?</p:pic>", slide, re.DOTALL).group(0)
        rel = re.search(r'r:embed="(\w+)"', picture).group(1)
        slide = slide.replace(picture, "")
        parts["ppt/slides/slide2.xml"] = slide.replace("</p:spTree>", (
            '<p:sp><p:nvSpPr><p:cNvPr id="9" name="s"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr>'
            f'<a:prstGeom prst="rect"/><a:blipFill><a:blip r:embed="{rel}"/></a:blipFill></p:spPr></p:sp></p:spTree>')).encode()

    elements = _read(tmp_path, "pptx", _rewrite(SOURCES["pptx"](90), fill))
    assert [element["category"] for element in elements].count("image") == 1


def test_a_streamed_sheet_says_what_it_does_not_give(tmp_path):
    said = [element for element in _read(tmp_path, "xlsx", _xlsx_ole(_big_xlsx(90))) if element.get("_unconverted")]
    assert [element["_unconverted"] for element in said] == ["object"]


def _said(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    texts = [element.text for element in w.stores.models.list_elements(document_id, generation, limit=1000).items]
    warnings = next(job for job in w.stores.jobs.list_for_document(document_id)
                    if job.job.job_kind == JobKind.EXTRACT).result["quality_warnings"]
    return [text for text in texts if text and text.startswith("[미변환 ")], warnings


@pytest.mark.parametrize("case", _UNREADABLE)
def test_a_picture_that_cannot_be_read_is_said_in_the_content_and_the_warnings(world, case):
    kind, data = _UNREADABLE[case]
    document_id = world.upload(data, name=f"p.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    said, warnings = _said(world, document_id)
    assert len(said) == 1 and said[0].startswith("[미변환 그림]")
    assert "그림 1개는 읽지 못했습니다." in warnings


@pytest.mark.parametrize("case", _NOT_READ)
def test_an_object_not_read_is_said_in_the_documents_warnings(world, case):
    kind, data, expected = _NOT_READ[case]
    document_id = world.upload(data, name=f"p.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    said, warnings = _said(world, document_id)
    # an embedded object's icon is a picture of its own, said as one when it cannot be read
    assert len([text for text in said if not text.startswith("[미변환 그림]")]) == len(expected)
    for item, word in (("chart", "차트"), ("object", "개체")):
        assert any(text.startswith(f"{word} ") for text in warnings) == (item in expected)


def _published(w, document_id):
    state = w.stores.publication.generation_state(document_id)
    generation = state.active_generation
    elements = w.stores.models.list_elements(document_id, generation, limit=1000).items
    representations = w.stores.publication.representations_of_kinds(
        state.active_publication_id, list(RepresentationKind))
    coverage = {(item.evidence_kind, item.extracted.state, tuple(item.extracted.reasons))
                for unit in w.stores.models.list_source_units(document_id, generation)
                for item in unit.evidence_coverage}
    return elements, representations, coverage


@pytest.mark.parametrize("case", [*_UNREADABLE, *_NOT_READ])
def test_the_systems_words_are_shown_and_are_never_evidence(world, case):
    kind, data = {**_UNREADABLE, **{name: value[:2] for name, value in _NOT_READ.items()}}[case]
    document_id = world.upload(data, name=f"p.{kind}").document_id
    world.run()
    elements, representations, _ = _published(world, document_id)
    notes = [element for element in elements if element.text.startswith("[미변환 ")]
    assert notes and all(element.purpose == ElementPurpose.NOTICE for element in notes)  # still there to be read
    system = {element.element_id for element in elements if element.purpose == ElementPurpose.NOTICE}
    assert not [item for item in representations if system & set(item.element_ids)]
    assert all(element_evidence(element, "snapshot", None) is None for element in notes)


def test_a_document_of_marks_alone_has_no_content_and_waits_for_review(world):
    deck = Presentation()
    _chart(deck.slides.add_slide(deck.slide_layouts[6]))
    buffer = io.BytesIO()
    deck.save(buffer)
    document_id = world.upload(buffer.getvalue(), name="c.pptx").document_id
    world.run()
    assert world.phase(document_id) == "held_for_review"  # the marks are no content of the document
    elements = world.stores.models.list_elements(document_id, 1, limit=10).items
    assert elements and all(element.purpose == ElementPurpose.NOTICE for element in elements)
    coverage = {(item.evidence_kind, item.extracted.state, tuple(item.extracted.reasons))
                for unit in world.stores.models.list_source_units(document_id, 1) for item in unit.evidence_coverage}
    assert (EvidenceKind.CHART_VALUE, "unknown", (CoverageGapReason.DEFERRED,)) in coverage


def test_a_charts_title_is_the_sources_and_its_mark_is_not(world):
    document_id = world.upload(_chartsheet(), name="c.xlsx").document_id
    world.run()
    elements, representations, _ = _published(world, document_id)
    title = next(element for element in elements if element.text == "매출")
    assert title.purpose == ElementPurpose.CONTENT
    assert any(title.element_id in item.element_ids for item in representations)
    assert not any("미변환" in item.text for item in representations)


@pytest.mark.parametrize("case", _NOT_READ)
def test_a_chart_or_object_nothing_reads_does_not_fail_the_document(world, case):
    kind, data, _ = _NOT_READ[case]
    document_id = world.upload(data, name=f"p.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"


# the evidence kind in which each of these stays unread
_UNREAD_AS = {"docx-ole": {"attachment_content"}, "docx-smartart": {"diagram_connection"},
              "docx-chart": {"chart_value"}, "pptx-chart": {"chart_value"}, "pptx-ole": {"attachment_content"},
              "pptx-alternate": {"formula"}, "xlsx-chartsheet": {"chart_value"},
              "xlsx-smartart": {"diagram_connection"}, "xlsx-ole": {"attachment_content"},
              "hwpx-chart-ole": {"chart_value", "attachment_content"},
              **{name: {"image_text"} for name in _UNREADABLE}}


@pytest.mark.parametrize("case", _UNREAD_AS)
def test_what_was_not_read_stays_unread_in_the_coverage(world, case):
    kind, data = {**_UNREADABLE, **{name: value[:2] for name, value in _NOT_READ.items()}}[case]
    document_id = world.upload(data, name=f"p.{kind}").document_id
    world.run()
    _, _, coverage = _published(world, document_id)
    unread = {str(evidence) for evidence, state, _ in coverage if state != "complete"}
    assert _UNREAD_AS[case] <= unread


def test_a_picture_that_was_read_adds_no_line(world):
    world.parser.figures = {90: "logo"}
    document_id = world.upload(SOURCES["docx"](90), name="p.docx").document_id
    world.run()
    said, warnings = _said(world, document_id)
    assert said == [] and not any(text.startswith("그림 ") for text in warnings)
