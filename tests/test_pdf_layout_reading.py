"""A real PDF read through the layout model (contract 3.6, PDF 텍스트층의 읽기). These run the model."""
import io
import unicodedata

import pypdfium2 as pdfium
import pytest
from indexer.contract.enums import ElementType
from indexer.contract.values import Origin
from indexer.ingestion.model_build import BuildOptions, build_model
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.routes import pdf_text
from indexer.ingestion.routes.layout import _source_lines
from indexer.ingestion.routes.pdf_pages import read_pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject, NumberObject

from tests.support.ingestion import pdf_bytes

pytestmark = pytest.mark.layout_model


def test_every_character_of_the_file_is_kept_with_its_line_breaks(tmp_path):
    (tmp_path / "p.pdf").write_bytes(pdf_bytes(
        "a full line of the body text goes here) Tj 0 -20 Td (It was quiet.", "next words follow"))
    first, second = read_pdf(tmp_path / "p.pdf")[0]
    assert first["content"]["text"] == "a full line of the body text goes here\nIt was quiet."
    assert second["content"]["text"] == "next words follow"
    assert not any(key in element for element in (first, second) for key in ("_lines", "_box"))


def test_hidden_text_is_kept_apart(tmp_path):
    (tmp_path / "p.pdf").write_bytes(pdf_bytes("shown words) Tj 3 Tr 0 -200 Td (hidden words"))
    elements = read_pdf(tmp_path / "p.pdf")[0]
    assert [(e["content"]["text"], e.get("_ocr_layer", False)) for e in elements] == [
        ("shown words", False), ("hidden words", True)]
    assert all(element["_no_flow"] for element in elements)


def test_a_page_the_model_cannot_process_keeps_its_text_out_of_the_flow(tmp_path):
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes("good page words", "broken page words"))))
    writer.pages[1][NameObject("/MediaBox")] = ArrayObject([NumberObject(0)] * 4)
    with (tmp_path / "p.pdf").open("wb") as stream:
        writer.write(stream)
    elements, notes = read_pdf(tmp_path / "p.pdf")
    assert [(element["content"]["text"], element.get("_no_flow", False)) for element in elements] == [
        ("good page words", False), ("broken page words", True)]
    assert [page["page"] for page in notes["pdf_pages"]] == [1, 2]


def _ruled_table(*rows):
    """A 3-column table with ruling lines, drawn after a sentence."""
    out = ["The amounts of the quarter are listed below."]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            out.append(f") Tj 1 0 0 1 {80 + 150 * c} {330 - 24 * r} Tm ({value}")
    lines = "".join(f"70 {346 - 24 * r} m 520 {346 - 24 * r} l S " for r in range(len(rows) + 1))
    lines += "".join(f"{x} 346 m {x} {346 - 24 * len(rows)} l S " for x in (70, 220, 370, 520))
    return "".join(out) + f") Tj ET {lines} BT /F1 12 Tf 72 100 Td (Closing words."


def test_a_table_is_read_as_a_table_with_the_file_s_words_in_its_cells(tmp_path):
    (tmp_path / "p.pdf").write_bytes(pdf_bytes(_ruled_table(
        ("Region", "First quarter", "Second quarter"), ("Seoul", "1,200", "1,350"), ("Busan", "800", "920"))))
    elements = read_pdf(tmp_path / "p.pdf")[0]
    (table,) = [element for element in elements if element["category"] == "table"]
    html = table["content"]["html"]
    assert all(value in html for value in ("Region", "Seoul", "1,200", "1,350", "Busan", "800", "920"))
    assert html.count("<tr>") == 3 and table["_inferred_structure"]
    built = build_model(ParserOutput(document_id="doc_1", format="pdf", provider="pdf_text_layer",
                                     elements=elements, page_count=1), BuildOptions(generation=1, attempt_id="att_1"))
    (element,) = [e for e in built.elements if e.element_type == ElementType.TABLE]
    assert element.provenance.origin == Origin.INFERRED
    assert [cell["value"]["raw"] for cell in element.extension.data["cells"]][:3] == ["Region", "First quarter", "Second quarter"]


def test_part_of_a_table_is_kept_as_text_without_the_table_s_markup():
    table = {"category": "table", "content": {"text": "Seoul\n800", "html": "<table></table>"},
             "_inferred_structure": True}
    (kept,), _, _ = _source_lines([table], [{"category": "paragraph", "content": {"text": "Seoul", "html": ""}}])
    assert (kept["category"], kept["content"]) == ("table_text", {"text": "800", "html": ""})


def test_a_table_leaves_the_coverage_of_the_local_reading_as_it_was():
    paragraph = {"category": "paragraph", "content": {"text": "body", "html": ""}, "_origin": "pdf_text_layer"}
    table = {"page": 1, "category": "table", "_origin": "pdf_text_layer", "_inferred_structure": True,
             "content": {"text": "a", "html": "<table><tr><td>a</td></tr></table>"}}
    def second_page(elements):
        built = build_model(ParserOutput(document_id="doc_1", format="pdf", provider="pdf_text_layer",
                                         elements=elements, page_count=2),
                            BuildOptions(generation=1, attempt_id="att_1"))
        second = [unit.source_unit_id for unit in built.source_units if unit.ordinal == 2]
        return [(c.evidence_kind, c.extracted, c.validated) for c in built.evidence_coverage[second[0]]]
    text = [paragraph | {"page": 1}, paragraph | {"page": 2}]
    assert second_page([table, *text]) == second_page(text)


@pytest.mark.parametrize("code", range(0xFB00, 0xFB07))
def test_every_latin_ligature_is_read_as_its_letters(tmp_path, monkeypatch, code):
    (tmp_path / "p.pdf").write_bytes(pdf_bytes("x"))
    monkeypatch.setattr(pdf_text.pdfium_c, "FPDFText_GetUnicode", lambda *_: code)
    [char] = pdf_text.page_chars(pdfium.PdfDocument(tmp_path / "p.pdf")[0])
    assert len(char.text) > 1 and char.text == unicodedata.normalize("NFKC", chr(code))
