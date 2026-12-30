"""A paragraph the source states is one element with the text it states (contract 2.6: the source's structure).
Visual lines, character shapes and what is anchored inside a paragraph do not divide it, and a paragraph inside
another (a footnote, a text box) stays its own."""
from itertools import combinations
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from indexer.parsing.hwp_structure import HwpStructure
from indexer.parsing.native_documents import NativeExtractor

# A word, a number, a date and a hyphen that a division must not break, and spaces that must stay.
SENTENCE = "유효기간은 2026년 1월-12월 문서 파일이다"


def divisions(text):
    """Every way of dividing `text` into two pieces, and a few into many."""
    yield [text]
    for at in range(1, len(text)):
        yield [text[:at], text[at:]]
    for cuts in combinations(range(3, len(text), 5), 3):
        yield [text[a:b] for a, b in zip((0, *cuts), (*cuts, len(text)))]


def paragraphs(elements):
    return [item["content"]["text"] for item in elements
            if item["category"] in {"paragraph", "heading", "list_item"} and not item.get("_notice")]


# --- HWPX ------------------------------------------------------------------------------------------------------

ANCHORED = {
    "nothing": "",
    "table": "<tbl><tr><tc><subList><p><run><t>셀</t></run></p></subList></tc></tr></tbl>",
    "picture": "<pic/>",
    "object": "<ole/>",
}


def hwpx(tmp_path, body):
    path = tmp_path / "source.hwpx"
    with ZipFile(path, "w") as archive:
        archive.writestr("Contents/content.hpf", "<package/>")
        archive.writestr("Contents/section0.xml", f"<sec>{body}</sec>")
    return NativeExtractor().extract(path, "hwpx").elements


@pytest.mark.parametrize("anchored", ANCHORED)
def test_hwpx_runs_and_anchored_objects_do_not_divide_a_paragraph(tmp_path, anchored):
    for pieces in divisions(SENTENCE):
        runs = [f"<run><t>{piece}</t></run>" for piece in pieces]
        runs.insert(1, f"<run>{ANCHORED[anchored]}</run>")
        assert paragraphs(hwpx(tmp_path, f"<p>{''.join(runs)}</p>")) == [SENTENCE], pieces


@pytest.mark.parametrize(("markup", "character"), [
    ("<tab/>", "\t"), ("<lineBreak/>", "\n"), ("<hyphen/>", "-"), ("<nbSpace/>", " "), ("<fwSpace/>", " "),
    ("<markpenBegin/>", "")])
def test_hwpx_characters_written_as_elements_are_kept(tmp_path, markup, character):
    cell = f"<tbl><tr><tc><subList><p><run><t>앞{markup}뒤</t></run></p></subList></tc></tr></tbl>"
    body = f"<p><run><t>앞{markup}뒤</t></run></p><p><run>{cell}</run></p>"
    elements = hwpx(tmp_path, body)
    assert paragraphs(elements) == [f"앞{character}뒤"]
    assert f">앞{character}뒤</td>" in elements[-1]["content"]["html"]


def test_hwpx_paragraphs_inside_a_paragraph_stay_their_own(tmp_path):
    note = "<ctrl><footNote><subList><p><run><t>각주 내용</t></run></p></subList></footNote></ctrl>"
    body = f"<p><run><t>본문 앞</t>{note}</run><run><t> 본문 뒤</t></run></p><p><run><t>다음 문단</t></run></p>"
    assert paragraphs(hwpx(tmp_path, body)) == ["본문 앞 본문 뒤", "각주 내용", "다음 문단"]


def test_hwpx_cell_keeps_its_paragraphs_apart_and_its_runs_together(tmp_path):
    cell = ("<tbl><tr><tc><subList><p><run><t>202</t></run><run><t>6년</t></run></p>"
            "<p><run><t>둘째</t></run></p></subList></tc></tr></tbl>")
    [table] = hwpx(tmp_path, f"<p><run>{cell}</run></p>")
    assert ">2026년\n둘째</td>" in table["content"]["html"]


# --- HWP -------------------------------------------------------------------------------------------------------


def hwp(body):
    extractor = NativeExtractor()
    root = ElementTree.fromstring(
        '<HwpDoc><DocInfo><IdMappings><ParaShape head-shape="none"/></IdMappings></DocInfo>'
        f'<BodyText><SectionDef section-id="0"><ColumnSet>{body}</ColumnSet></SectionDef></BodyText></HwpDoc>')
    HwpStructure(extractor, root, {}).extract()
    return extractor.elements


def lines(*contents):
    return ('<Paragraph parashape-id="0">' + "".join(f"<LineSeg>{content}</LineSeg>" for content in contents)
            + "</Paragraph>")


HWP_TABLE = ('<TableControl><TableBody><TableRow><TableCell>' + lines("<Text>셀</Text>")
             + "</TableCell></TableRow></TableBody></TableControl>")


@pytest.mark.parametrize("anchored", ["", HWP_TABLE, "<GShapeObjectControl/>"])
def test_hwp_line_segments_and_anchored_objects_do_not_divide_a_paragraph(anchored):
    for pieces in divisions(SENTENCE):
        contents = [f"<Text>{piece}</Text>" for piece in pieces]
        contents[0] += anchored
        assert paragraphs(hwp(lines(*contents))) == [SENTENCE], pieces


@pytest.mark.parametrize(("name", "character"), [
    ("TAB", "\t"), ("LINE_BREAK", "\n"), ("HYPHEN", "-"), ("NONBREAK_SPACE", " "), ("FIXWIDTH_SPACE", " "),
    ("PARAGRAPH_BREAK", "")])
def test_hwp_characters_written_as_controls_are_kept(name, character):
    assert paragraphs(hwp(lines(f'<Text>앞</Text><ControlChar name="{name}"/><Text>뒤</Text>'))) == [f"앞{character}뒤"]


def test_hwp_footnote_is_its_own_paragraph():
    note = f"<FootNote><ListHeader>{lines('<Text>각주 내용</Text>')}</ListHeader></FootNote>"
    elements = hwp(lines(f"<Text>본문 앞</Text>{note}", "<Text> 본문 뒤</Text>"))
    assert paragraphs(elements) == ["본문 앞 본문 뒤", "각주 내용"]


def test_hwp_cell_keeps_a_footnote_and_its_lines():
    note = f"<FootNote><ListHeader>{lines('<Text>각주</Text>')}</ListHeader></FootNote>"
    cell = lines(f"<Text>202</Text>{note}", "<Text>6년</Text>") + lines("<Text>둘째</Text>")
    [table] = hwp(lines("<TableControl><TableBody><TableRow><TableCell>" + cell
                        + "</TableCell></TableRow></TableBody></TableControl>"))
    assert ">2026년\n각주\n둘째</td>" in table["content"]["html"]


def test_hwpx_empty_run_does_not_place_the_paragraph(tmp_path):
    table = "<tbl><tr><tc><subList><p><run><t>셀</t></run></p></subList></tc></tr></tbl>"
    elements = hwpx(tmp_path, f"<p><run><t/></run><run>{table}<t> </t></run><run><t>표 뒤</t></run></p>")
    assert [item["category"] for item in elements] == ["table", "paragraph"]


@pytest.mark.parametrize("holder", ["ctrl><footNote", "ctrl><header", "rect><drawText"])
def test_hwpx_paragraph_inside_another_is_not_guessed_to_be_a_heading(tmp_path, holder):
    closing = "".join(f"</{name}>" for name in reversed(holder.split("><")))
    inner = f"<{holder}><subList><p><run><t>1. 참고</t></run></p></subList>{closing}"
    elements = hwpx(tmp_path, f"<p><run><t>1. 개요</t>{inner}</run></p>")
    assert [(item["category"], item["content"]["text"]) for item in elements
            if not item.get("_notice")] == [("heading", "1. 개요"), ("paragraph", "1. 참고")]
