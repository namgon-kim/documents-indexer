"""The metadata of the source file and of its structure (issue #58): what the upload and the inspection state about
a file is kept as it is — name, format, media type, size, hash, source units — and what the extraction found in it
(tables, figures, images) is never read as absence when it was not confirmed."""
import hashlib
import io

import pytest
from PIL import Image
from pptx import Presentation

from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import docx_bytes, memory_world, pdf_bytes


@pytest.fixture
def world(request):
    return memory_world(request)


def pptx_bytes() -> bytes:
    deck = Presentation()
    for title in ("첫째", "둘째"):
        deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = title
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def tiff_bytes(pages: int) -> bytes:
    images = [Image.new("L", (16, 16), 40 * (index + 1)) for index in range(pages)]
    buffer = io.BytesIO()
    images[0].save(buffer, format="TIFF", save_all=True, append_images=images[1:])
    return buffer.getvalue()


SAMPLES = [
    ("a.docx", lambda: docx_bytes("본문입니다."), "docx", {"whole_file": 1}),
    ("a.pdf", lambda: pdf_bytes("first", "second"), "pdf", {"page": 2}),
    ("a.pptx", pptx_bytes, "pptx", {"slide": 2}),
    ("a.xlsx", budget_xlsx, "xlsx", None),
    ("a.txt", lambda: "텍스트 문서입니다. 두 번째 문장입니다.".encode(), "txt", {"whole_file": 1}),
    ("a.md", lambda: "# 제목\n\n본문 문단입니다.".encode(), "markdown", {"whole_file": 1}),
    ("a.csv", lambda: b"a,b\r\n1,2\r\n", "csv", {"whole_file": 1}),
    ("a.tsv", lambda: b"a\tb\r\n1\t2\r\n", "tsv", {"whole_file": 1}),
    ("a.tiff", lambda: tiff_bytes(3), "tiff", {"page": 3}),
]


@pytest.mark.parametrize("name,make,fmt,units", SAMPLES, ids=[sample[0] for sample in SAMPLES])
def test_the_source_facts_and_units_are_kept_as_the_upload_and_the_inspection_found_them(world, name, make, fmt, units):
    data = make()
    document_id = world.upload(data, name=name).document_id
    world.run()
    document = world.stores.documents.get_document(document_id).document
    assert document.file.file_name == name and document.format.value == fmt
    assert document.file.size_bytes == len(data) and document.file.sha256 == hashlib.sha256(data).hexdigest()
    assert document.file.media_type  # the one the format check settled
    found = world.stores.documents.list_source_units(document_id)
    counts: dict[str, int] = {}
    for unit in found:
        counts[unit.unit_kind.value] = counts.get(unit.unit_kind.value, 0) + 1
    if units is not None:
        assert counts == units
    # the capabilities state the same units, never another count made up from the content
    capabilities = world.stores.models.get_overview(document_id, 1).capabilities
    assert {item.unit_kind.value: item.count for item in capabilities.source_units} == counts


def contained(world, document_id, kind):
    """`may_contain` of an evidence kind in each source unit of the document."""
    return [item.may_contain for unit in world.stores.models.list_source_units(document_id, 1)
            for item in unit.evidence_coverage if item.evidence_kind.value == kind]


def test_a_table_the_extraction_found_is_contained_and_one_it_did_not_find_is_not_a_no(world):
    with_table = world.upload(docx_bytes("본문", table=[["a", "b"], ["1", "2"]]), name="t.docx").document_id
    without = world.upload(docx_bytes("본문 하나"), name="n.docx").document_id
    world.run()
    counts = world.stores.models.get_overview(without, 1).capabilities.element_counts
    assert "table" not in {element_type.value for element_type in counts}
    assert contained(world, with_table, "table_value") == ["yes"]
    # no table was found, which does not say there is none: it stays unconfirmed
    assert contained(world, without, "table_value") == ["unknown"]
    assert contained(world, without, "table_structure") == ["unknown"]


def test_a_page_the_parser_could_not_read_is_unconfirmed_for_every_kind_not_free_of_them(world):
    world.parser.pages, world.parser.failed = {1: "first"}, {2}
    document_id = world.upload(pdf_bytes("first", ""), name="p.pdf").document_id
    world.run()
    failed = [unit for unit in world.stores.models.list_source_units(document_id, 1) if unit.ordinal == 2]
    assert failed and all(item.may_contain == "unknown" for item in failed[0].evidence_coverage)
    for kind in ("table_value", "image_content", "image_text"):
        assert "no" not in contained(world, document_id, kind)


def test_a_kind_the_format_cannot_hold_is_no_only_because_the_source_structure_says_so(world):
    document_id = world.upload("텍스트 문서입니다. 두 번째 문장입니다.".encode(), name="a.txt").document_id
    world.run()
    assert contained(world, document_id, "image_content") == ["no"]  # a text file has no part that holds an image
    pdf_id = world.upload(pdf_bytes("first"), name="b.pdf").document_id
    world.run()
    assert "no" not in contained(world, pdf_id, "image_content")  # a PDF might: unless confirmed, not a no
