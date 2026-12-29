"""The original picture of a region (#77; contract 1.5, 10.2): every source a parser or OCR reads shows what was read,
to whoever may read the content, and nothing else does."""
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from indexer.config import Config
from indexer.contract.documents import DocumentFormat
from indexer.contract.values import BoundingBox, QualityStatus
from indexer.ingestion import conversion, region_image
from indexer.ingestion.routes import layout, pdf_pages
from PIL import Image

from apps.api.main import create_app
from tests.support.agent import agent_world, ask, goal
from tests.support.api import Api, error_of, signed_in
from tests.support.ingestion import OTHER, pdf_bytes
from tests.test_agent_quality import SHADE, LayoutByFake, png
from tests.test_native_image_reading import _docx

TEXT = "scanned budget 1200"


@pytest.fixture
def world(request):
    world = agent_world(request)
    world.ingestion.runtime.gateway = LayoutByFake(world.ingestion.runtime.gateway, world.parser)
    return world


@pytest.fixture
def api(world, tmp_path):
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def upload(world, source):
    world.parser.pages = {1: TEXT}
    world.parser.figures = {SHADE: TEXT}
    if source == "image":
        return world.upload(png(), name="a.png").document_id
    if source == "parsed_pdf":
        return world.upload(pdf_bytes(TEXT), name="a.pdf", page_ocr={"whole_document": True}).document_id
    return world.upload(_docx(SHADE), name="a.docx").document_id


def elements(world, document_id):
    generation = world.stores.models.generation_state(document_id).active_generation
    return world.stores.models.list_elements(document_id, generation, limit=100).items


@pytest.mark.parametrize("source", ["image", "parsed_pdf", "office_picture"])
def test_what_a_reader_read_is_shown_as_the_original_picture(api, world, source):
    document_id = upload(world, source)
    world.run()
    read = next(item for item in elements(world, document_id)
                if item.quality_status == QualityStatus.DEGRADED and item.text == TEXT)
    view = api.get(f"/v1/documents/{document_id}/elements/{read.element_id}").json()
    assert view["region_image_available"] is True
    path = f"/v1/documents/{document_id}/regions/{read.region_ids[0]}/image"
    picture = api.get(f"{path}?generation={read.generation}")
    assert picture.status_code == 200, picture.text
    assert picture.headers["content-type"] == "image/png"
    drawn = Image.open(io.BytesIO(picture.content))
    assert drawn.width > 0 and drawn.height > 0
    if source != "parsed_pdf":  # the picture the fake OCR was given, not another one
        assert drawn.convert("L").getpixel((0, 0)) == SHADE
    error_of(api.get(path, OTHER), 404, "DOCUMENT_NOT_FOUND")


def test_text_read_from_the_source_offers_no_picture_and_an_unknown_region_has_none(api, world):
    document_id = world.upload(pdf_bytes(TEXT), name="a.pdf").document_id
    world.run()
    [read] = [item for item in elements(world, document_id) if item.text == TEXT]
    assert read.quality_status == QualityStatus.ACCEPTED
    assert api.get(f"/v1/documents/{document_id}/elements/{read.element_id}").json()["region_image_available"] is False
    error_of(api.get(f"/v1/documents/{document_id}/regions/rg_missing/image"), 404, "EVIDENCE_NOT_FOUND")


def test_a_citation_of_read_text_says_its_picture_can_be_shown(api, world):
    upload(world, "image")
    world.run()
    world.llm.analysis = {"goals": [goal("scanned budget", terms="budget")]}
    run = ask(world, "What is the scanned budget?")
    opened = api.get(f"/v1/citations/{run.run_id}/1")
    assert opened.status_code == 200, opened.text
    assert opened.json()["citation"]["region_image_available"] is True


def docx_with_pictures(*shades, same_paragraph):
    document = Document()
    paragraph = document.add_paragraph()
    for shade in shades:
        data = io.BytesIO()
        Image.new("L", (64, 64), shade).save(data, "PNG")
        data.seek(0)
        (paragraph if same_paragraph else document.add_paragraph()).add_run().add_picture(data)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.mark.parametrize("same_paragraph", [False, True])
def test_a_region_never_shows_another_regions_picture(api, world, same_paragraph):
    """Pictures at one place cannot be told apart from the source alone: then none is shown, never a neighbour."""
    shades = {60: "dark text", 180: "light text"}
    world.parser.figures = dict(shades)
    document_id = world.upload(docx_with_pictures(*shades, same_paragraph=same_paragraph), name="a.docx").document_id
    world.run()
    found = {item.text: item for item in elements(world, document_id) if item.text in shades.values()}
    assert set(found) == set(shades.values())
    for shade, text in shades.items():
        item = found[text]
        response = api.get(f"/v1/documents/{document_id}/regions/{item.region_ids[0]}/image")
        if same_paragraph:
            assert response.status_code == 404
        else:
            assert Image.open(io.BytesIO(response.content)).convert("L").getpixel((0, 0)) == shade


def test_a_transparent_picture_is_drawn_on_white_and_a_turned_photo_upright(tmp_path):
    ink = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    ink.putpixel((0, 0), (0, 0, 0, 255))
    drawn = Image.open(io.BytesIO(region_image._png(ink, None)))
    assert (drawn.getpixel((0, 0)), drawn.getpixel((3, 3))) == ((0, 0, 0), (255, 255, 255))
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.new("RGB", (40, 30)).save(tmp_path / "p.jpg", exif=exif)
    element = SimpleNamespace(source_locations=[SimpleNamespace(page_number=None, bbox=BoundingBox(
        x0=0, y0=0, x1=0.5, y1=0.5))])
    shown = region_image.render(tmp_path / "p.jpg", DocumentFormat.JPEG, element, "rg", [], 1)
    assert Image.open(io.BytesIO(shown)).size == (30, 40)


def test_pages_drawn_at_once_do_not_break_the_pdf_library(tmp_path):
    """pdfium is not thread-safe: an unlocked process crashes or refuses a page that exists."""
    (tmp_path / "a.pdf").write_bytes(pdf_bytes(*["page"] * 8))
    with ThreadPoolExecutor(8) as pool:
        drawn = list(pool.map(lambda number: region_image._page(tmp_path / "a.pdf", number % 8 + 1), range(64)))
    assert len(drawn) == 64


def test_a_16_bit_scan_keeps_its_gray_and_is_not_drawn_blank():
    scan = Image.new("I;16", (4, 4), 20000)
    assert Image.open(io.BytesIO(region_image._png(scan, None))).convert("L").getpixel((0, 0)) == 20000 // 256


def test_text_typed_next_to_a_picture_has_no_picture(api, world):
    """It was read from the source: the picture at its place is not where it came from."""
    world.parser.figures = {60: "picture text"}
    document = Document()
    paragraph = document.add_paragraph("typed caption ")
    data = io.BytesIO()
    Image.new("L", (64, 64), 60).save(data, "PNG")
    data.seek(0)
    paragraph.add_run().add_picture(data)
    output = io.BytesIO()
    document.save(output)
    document_id = world.upload(output.getvalue(), name="a.docx").document_id
    world.run()
    typed = next(item for item in elements(world, document_id) if item.text.strip() == "typed caption")
    assert typed.quality_status == QualityStatus.ACCEPTED
    error_of(api.get(f"/v1/documents/{document_id}/regions/{typed.region_ids[0]}/image"), 404, "EVIDENCE_NOT_FOUND")


@pytest.mark.parametrize("matrix,upright", [([100, 0, 0, 100, 50, 50], True), ([100, 0, 0, -100, 50, 150], False),
                                            ([0, 100, -100, 0, 150, 50], False), ([-100, 0, 0, 100, 150, 50], False)])
def test_a_place_inside_a_flipped_or_turned_image_is_the_whole_image(matrix, upright):
    assert pdf_pages._upright(matrix) == upright
    whole = [{"x": 0.0, "y": 0.0}, {"x": 0.5, "y": 0.0}, {"x": 0.5, "y": 0.5}, {"x": 0.0, "y": 0.5}]
    part = {"coordinates": [{"x": 0.0, "y": 0.0}, {"x": 0.5, "y": 0.5}]}
    placed = layout._placed({"page": 1, "coordinates": whole, **({} if upright else {"_turned": True})}, part)
    assert (placed.get("_box_of") == "image") == (not upright)


@pytest.mark.parametrize("suffix,document_format", [("jpg", DocumentFormat.JPEG), ("tif", DocumentFormat.TIFF)])
def test_an_oriented_file_is_turned_once(tmp_path, suffix, document_format):
    exif = Image.Exif()
    exif[0x0112] = 6
    options = {"exif": exif} if suffix == "jpg" else {"tiffinfo": {0x0112: 6}}
    Image.new("RGB", (40, 20)).save(tmp_path / f"o.{suffix}", **options)
    element = SimpleNamespace(source_locations=[SimpleNamespace(page_number=None, bbox=None)])
    shown = region_image.render(tmp_path / f"o.{suffix}", document_format, element, "rg", [], 1)
    assert Image.open(io.BytesIO(shown)).size == (20, 40)


def test_an_oriented_tiff_is_cut_to_its_region(tmp_path):
    """A TIFF page is read upright (`tiff_pages`), so its boxes are upright too: the crop applies."""
    Image.new("RGB", (40, 20)).save(tmp_path / "o.tif", tiffinfo={0x0112: 6})
    element = SimpleNamespace(source_locations=[SimpleNamespace(
        page_number=None, bbox=BoundingBox(x0=0, y0=0, x1=0.5, y1=0.5))])
    shown = region_image.render(tmp_path / "o.tif", DocumentFormat.TIFF, element, "rg", [], 1)
    assert Image.open(io.BytesIO(shown)).size == (10, 20)


def test_a_converter_upgrade_does_not_take_the_pictures_from_what_was_read_before_it(api, world, monkeypatch):
    world.ingestion.runtime.converter = lambda data, source, target: _docx(SHADE)
    world.parser.figures = {SHADE: TEXT}
    original = (Path(__file__).parent / "fixtures" / "legacy_office" / "sample.doc").read_bytes()
    document_id = world.upload(original, name="a.doc").document_id
    world.run()
    read = next(item for item in elements(world, document_id) if item.text == TEXT)
    monkeypatch.setattr("indexer.ingestion.conversion.CONVERSION_REVISION", conversion.CONVERSION_REVISION + 1)
    picture = api.get(f"/v1/documents/{document_id}/regions/{read.region_ids[0]}/image?generation={read.generation}")
    assert picture.status_code == 200, picture.text
    assert Image.open(io.BytesIO(picture.content)).convert("L").getpixel((0, 0)) == SHADE
