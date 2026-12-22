"""What a PDF page draws, not what its resources hold (contract 2.4): a picture the page draws where the image parser
cannot be given it is `unplaced`; a picture only listed in the resources is not one; a picture drawn inside a form is
never taken for one the page draws itself, however it is named."""
import io

import pytest
from indexer.ingestion.routes.pdf_pages import read_pdf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from tests.support.ingestion import pdf_bytes


def _stream(writer, data: bytes, **entries):
    stream = DecodedStreamObject()
    stream.set_data(data)
    stream.update({NameObject(f"/{key}"): value for key, value in entries.items()})
    return writer._add_object(stream)


def _image(writer):
    return _stream(writer, bytes([9]) * 1024, Type=NameObject("/XObject"), Subtype=NameObject("/Image"),
                   Width=NumberObject(32), Height=NumberObject(32), ColorSpace=NameObject("/DeviceGray"),
                   BitsPerComponent=NumberObject(8))


def _resources(**groups):
    return DictionaryObject({NameObject(f"/{group}"): DictionaryObject(
        {NameObject(f"/{name}"): value for name, value in entries.items()}) for group, entries in groups.items()})


def _form(writer, data: bytes, resources=None):
    entries = {"Type": NameObject("/XObject"), "Subtype": NameObject("/Form"),
               "BBox": ArrayObject([NumberObject(v) for v in (0, 0, 612, 792)])}
    if resources is not None:
        entries["Resources"] = resources
    return _stream(writer, data, **entries)


INLINE = b"q 100 0 0 100 0 0 cm BI /W 2 /H 2 /CS /G /BPC 8 ID abcd EI Q"
DRAW = b"q 100 0 0 100 0 0 cm /Im1 Do Q"


def _page(case: str, tmp_path):
    """One page of text built as `case` says."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes("words"))))
    page = writer.pages[0]
    holding = lambda data=DRAW: _form(writer, data, _resources(XObject={"Im1": _image(writer)}))
    xobjects, patterns, content = {}, {}, b""
    if case == "unused_form":
        xobjects = {"Fm1": holding()}
    elif case == "unused_image":
        xobjects = {"Im1": _image(writer)}
    elif case == "drawn_form":
        xobjects, content = {"Fm1": holding()}, b"/Fm1 Do"
    elif case == "drawn_nested_form":
        outer = _form(writer, b"/Fm2 Do", _resources(XObject={"Fm2": holding()}))
        xobjects, content = {"Fm1": outer}, b"/Fm1 Do"
    elif case == "drawn_form_using_page_resources":
        xobjects, content = {"Fm1": _form(writer, DRAW), "Im1": _image(writer)}, b"/Fm1 Do"
    elif case == "drawn_form_with_inline_picture":
        xobjects, content = {"Fm1": _form(writer, INLINE)}, b"/Fm1 Do"
    elif case == "drawn_form_without_picture":
        xobjects, content = {"Fm1": _form(writer, b"0 0 10 10 re f"), "Fm2": holding()}, b"/Fm1 Do"
    elif case == "drawn_form_holding_but_not_drawing":
        xobjects, content = {"Fm1": holding(b"0 0 10 10 re f")}, b"/Fm1 Do"
    elif case == "inline":
        content = INLINE
    elif case == "pattern":
        patterns = {"P1": _stream(writer, DRAW, Type=NameObject("/Pattern"), PatternType=NumberObject(1),
                                  PaintType=NumberObject(1), TilingType=NumberObject(1),
                                  BBox=ArrayObject([NumberObject(v) for v in (0, 0, 10, 10)]),
                                  XStep=NumberObject(10), YStep=NumberObject(10),
                                  Resources=_resources(XObject={"Im1": _image(writer)}))}
        content = b"/Pattern cs /P1 scn 0 0 100 100 re f"
    elif case in {"annotation", "hidden_annotation"}:
        annotation = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Stamp"),
            NameObject("/Rect"): ArrayObject([NumberObject(v) for v in (0, 0, 100, 100)]),
            NameObject("/F"): NumberObject(2 if case == "hidden_annotation" else 4),
            NameObject("/AP"): DictionaryObject({NameObject("/N"): holding()})})
        page[NameObject("/Annots")] = ArrayObject([writer._add_object(annotation)])
    elif case == "form_draws_a_name_the_page_also_has":
        # the form's `/Im1` is its own picture; the page's `/Im1` is another one that it does not draw
        xobjects, content = {"Fm1": holding(), "Im1": _image(writer)}, b"/Fm1 Do"
    resources = page["/Resources"].get_object() if "/Resources" in page else DictionaryObject()
    merged = DictionaryObject(resources)
    for group, entries in (("XObject", xobjects), ("Pattern", patterns)):
        if entries:
            merged[NameObject(f"/{group}")] = DictionaryObject(
                {NameObject(f"/{name}"): value for name, value in entries.items()})
    page[NameObject("/Resources")] = merged
    if content:
        page[NameObject("/Contents")] = _stream(writer, page.get_contents().get_data() + b"\n" + content)
    path = tmp_path / "p.pdf"
    with path.open("wb") as stream:
        writer.write(stream)
    return path


@pytest.mark.parametrize("case,unplaced", [
    ("unused_form", False), ("unused_image", False), ("drawn_form", True), ("drawn_nested_form", True),
    ("drawn_form_using_page_resources", True), ("drawn_form_with_inline_picture", True),
    ("drawn_form_without_picture", False), ("drawn_form_holding_but_not_drawing", False), ("inline", True),
    ("pattern", True), ("annotation", True), ("hidden_annotation", False),
    ("form_draws_a_name_the_page_also_has", True),
])
def test_a_page_has_an_unplaced_picture_only_when_it_draws_one_that_cannot_be_given_out(tmp_path, case, unplaced):
    elements, notes = read_pdf(_page(case, tmp_path))
    assert notes["pdf_pages"][0]["unplaced"] is unplaced, case
    assert [e for e in elements if e["category"] == "image"] == []  # nothing here is a picture the page draws itself
