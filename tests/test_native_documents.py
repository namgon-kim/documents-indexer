import hashlib
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from indexer.parsing.contracts import ParseResult
from indexer.parsing.native_documents import NativeExtractor
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from PIL import Image


def png():
    data = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(data, format='PNG')
    return data.getvalue()


def workbook(path, image_cell='B5'):
    book = Workbook()
    sheet = book.active
    sheet.title = '예산'
    sheet.append(['항목', '금액'])
    sheet.append(['개발', 42])
    sheet.merge_cells('A3:B3')
    sheet['A3'] = '합계'
    sheet.add_image(XLImage(io.BytesIO(png())), image_cell)
    book.save(path)


class ImageParser:
    config = SimpleNamespace(provider='paddle_vl')

    def __init__(self):
        self.calls = 0

    def parse(self, request):
        self.calls += 1
        assert request.format == 'png' and request.path.read_bytes().startswith(b'\x89PNG')
        return ParseResult('paddle_vl', [{'category': 'paragraph', 'content': {'text': '이미지 글자'}}], {})


def test_excel_fast_mode_marks_skipped_images_as_partial(tmp_path):
    path = tmp_path / 'example.xlsx'
    workbook(path)
    result = NativeExtractor(None, 'native_text').extract(path, 'xlsx')
    assert result.incomplete and result.raw['visual_count'] == 1
    assert any('이미지' in item for item in result.raw['warnings'])


def test_excel_text_extraction_does_not_decode_original_image(tmp_path):
    import struct
    import zlib

    path = tmp_path / 'large-image.xlsx'
    workbook(path)
    with ZipFile(path) as source:
        members = [(info, source.read(info)) for info in source.infolist()]
    with ZipFile(path, 'w') as output:
        for info, data in members:
            if info.filename.startswith('xl/media/'):
                data = data[:16] + struct.pack('>II', 14000, 14000) + data[24:]
                data = data[:29] + struct.pack('>I', zlib.crc32(data[12:29])) + data[33:]
            output.writestr(info, data)
    result = NativeExtractor(None, 'native_text').extract(path, 'xlsx')
    assert result.raw['visual_count'] == 1
    assert any('개발' in element['content']['text'] for element in result.elements)
    assert any(element['category'] == 'image' for element in result.elements)


def test_office_text_package_streams_large_unread_image_parts(tmp_path, monkeypatch):
    from zipfile import ZIP_DEFLATED

    from docx import Document

    path = tmp_path / 'large-media.docx'
    document = Document()
    document.add_paragraph('본문')
    document.add_paragraph().add_run().add_picture(io.BytesIO(png()))
    document.save(path)
    payload = b'x' * (21 * 1024 * 1024)
    with ZipFile(path, 'a', compression=ZIP_DEFLATED) as archive:
        for number in range(5):
            archive.writestr(f'word/media/unused-{number}.png', payload)
    read = ZipFile.read

    def bounded_read(archive, name, *args, **kwargs):
        assert not (str(archive.filename) == str(path) and str(name).startswith('word/media/'))
        return read(archive, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, 'read', bounded_read)
    result = NativeExtractor(None, 'native_text').extract(path, 'docx')
    assert result.raw['visual_count'] == 1
    assert any(element['content']['text'] == '본문' for element in result.elements)


@pytest.mark.parametrize('kind', ['docx', 'pptx'])
def test_office_referenced_large_image_keeps_text_and_table(tmp_path, kind):
    from zipfile import ZIP_DEFLATED

    from docx import Document
    from pptx import Presentation
    from pptx.util import Inches

    path = tmp_path / f'large.{kind}'
    if kind == 'docx':
        document = Document()
        document.add_paragraph('본문')
        document.add_table(rows=1, cols=1).cell(0, 0).text = '표 값'
        document.add_paragraph().add_run().add_picture(io.BytesIO(png()))
        document.save(path)
    else:
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(3), Inches(1)).text_frame.text = '본문'
        slide.shapes.add_table(1, 1, 0, 0, Inches(1), Inches(1)).table.cell(0, 0).text = '표 값'
        slide.shapes.add_picture(io.BytesIO(png()), 0, 0)
        deck.save(path)
    with ZipFile(path) as archive:
        members = [(item, archive.read(item)) for item in archive.infolist()]
    with ZipFile(path, 'w', compression=ZIP_DEFLATED) as archive:
        for item, data in members:
            if '/media/' in item.filename:
                data += b'\0' * (21 * 1024 * 1024)
                item.compress_type = ZIP_DEFLATED
            archive.writestr(item, data)
    result = NativeExtractor(None, 'native_text').extract(path, kind)
    assert result.raw['visual_count'] == 1
    assert any('본문' in item['content']['text'] for item in result.elements)
    assert any('표 값' in item['content']['html'] for item in result.elements)


@pytest.mark.parametrize('count', [100, 101])
def test_docx_skipped_images_do_not_block_text_and_table(tmp_path, count):
    from docx import Document
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local

    path = tmp_path / 'images.docx'
    document = Document()
    document.add_paragraph('본문')
    document.add_table(rows=1, cols=1).cell(0, 0).text = '표 값'
    for _ in range(count):
        document.add_paragraph().add_run().add_picture(io.BytesIO(png()))
    document.save(path)
    result = read_local(path, DocumentFormat.DOCX)
    assert any(item['content']['text'] == '본문' for item in result.elements)
    assert any('표 값' in item['content']['html'] for item in result.elements)
    assert sum(item['category'] == 'image' for item in result.elements) == count
    assert f'이미지 {count}개는 분석하지 않았습니다.' in result.notes['warnings']
    assert not {'image_content', 'image_text'} & set(result.notes['absent_kinds'])


def test_native_text_does_not_read_or_save_image_bytes():
    def fail():
        raise AssertionError('image bytes must not be read')

    extractor = NativeExtractor(None, 'native_text', save_image=lambda *_: fail())
    for _ in range(101):
        extractor.image(fail, 'png', None)
    assert extractor.visual_count == 101 and extractor.visuals == []


def test_hwp_picture_with_unknown_extension_is_an_unread_image():
    from xml.etree import ElementTree as ET

    from indexer.parsing.hwp_structure import HwpStructure

    root = ET.fromstring('''<HwpDoc><DocInfo><IdMappings><BinData>
        <BinDataEmbedding storage-id="BIN0001" ext="bin"/>
        </BinData></IdMappings></DocInfo></HwpDoc>''')
    picture = ET.fromstring('<ShapePicture><PictureInfo bindata-id="1"/></ShapePicture>')
    extractor = NativeExtractor(None, 'native_text')
    structure = HwpStructure(extractor, root, {'bin0001.bin': (None, 'bin')})
    structure.image(picture, {'kind': 'hwp_paragraph', 'section': 0, 'paragraph': 0}, 'p0')
    assert extractor.visual_count == 1
    assert extractor.elements[0]['_native_image_index'] == 0


@pytest.mark.parametrize(('count', 'size'), [(101, 1), (1, 21 * 1024 * 1024), (6, 21 * 1024 * 1024)])
def test_hwp_native_text_skips_images_and_non_image_attachments(tmp_path, monkeypatch, count, size):
    from pathlib import Path

    import olefile

    original = olefile.OleFileIO
    size_checks = []
    stream_reads = []
    payload = tmp_path / 'image-stream'
    with payload.open('wb') as stream:
        stream.truncate(size)
    assert payload.stat().st_size * count == size * count
    path = Path(__file__).parent / 'fixtures/hwp/document-with-tables-images.hwp'
    baseline = NativeExtractor(None, 'native_text').extract(path, 'hwp').raw['visual_count']

    class FakeOle:
        def __init__(self, path):
            self.inner = original(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.inner.close()

        def listdir(self):
            return [*self.inner.listdir(), *[['BinData', f'FAKE{i:04d}.png'] for i in range(count)],
                    ['BinData', 'FAKE.OLE']]

        def get_size(self, name):
            size_checks.append(name)
            return payload.stat().st_size

        def openstream(self, name):
            stream_reads.append(name)
            return payload.open('rb')

    monkeypatch.setattr(olefile, 'OleFileIO', FakeOle)
    result = NativeExtractor(None, 'native_text').extract(path, 'hwp')
    assert result.raw['visual_count'] == baseline + count
    assert result.raw['unlocated_attachments'] is True
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local

    assert read_local(path, DocumentFormat.HWP).notes['unlocated_attachments'] is True
    assert not size_checks and not stream_reads
    assert any(element['category'] == 'table' for element in result.elements)
    assert not any(element.get('_image_format') == 'ole' for element in result.elements)
    assert '형식을 확인할 수 없는 HWP 첨부 요소는 분석하지 않았습니다.' in result.raw['warnings']


def test_office_temporary_disk_error_is_not_reported_as_corruption(tmp_path, monkeypatch):
    import errno

    from docx import Document
    from indexer.contract.documents import DocumentFormat
    from indexer.ingestion.routes.local import read_local
    from indexer.parsing import office_text_package

    path = tmp_path / 'document.docx'
    Document().save(path)
    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, 'disk full')

    monkeypatch.setattr(office_text_package.shutil, 'copyfileobj', fail)
    with pytest.raises(OSError) as error:
        read_local(path, DocumentFormat.DOCX)
    assert error.value.errno == errno.ENOSPC


def test_office_package_limits_and_invalid_structure(tmp_path, monkeypatch):
    from indexer.contracts import IndexerError
    from indexer.parsing import office_text_package

    path = tmp_path / 'bad.docx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('../invalid', 'x')
    with pytest.raises(IndexerError) as error:
        NativeExtractor(None, 'native_text').extract(path, 'docx')
    assert error.value.code == 'NATIVE_EXTRACTION_FAILED'
    monkeypatch.setattr(office_text_package, 'MAX_ENTRIES', 0)
    with pytest.raises(IndexerError) as error:
        NativeExtractor(None, 'native_text').extract(path, 'docx')
    assert error.value.code == 'ARCHIVE_LIMIT'


def test_visual_mode_keeps_image_limit():
    from indexer.contracts import IndexerError

    extractor = NativeExtractor(ImageParser(), 'native_visual')
    for _ in range(100):
        extractor.image(png(), 'png', None)
    with pytest.raises(IndexerError) as error:
        extractor.image(png(), 'png', None)
    assert error.value.code == 'NATIVE_IMAGE_LIMIT'


def test_bitmap_is_converted_for_analysis_without_changing_original(tmp_path):
    from indexer.parsing.native_documents import image_for_analysis

    data = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(data, format='BMP')
    original = data.getvalue()
    sent, suffix = image_for_analysis(original, 'bmp')
    assert suffix == 'png' and sent.startswith(b'\x89PNG')
    assert original.startswith(b'BM')
    frames = io.BytesIO()
    first = Image.new('RGB', (3, 3), 'white')
    first.save(frames, format='GIF', save_all=True, append_images=[Image.new('RGB', (3, 3), 'black')])
    assert image_for_analysis(frames.getvalue(), 'gif') is None


def test_hwpx_text_table_and_embedded_image(tmp_path):
    path = tmp_path / 'example.hwpx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('Contents/content.hpf', '<package><item id="img1" href="BinData/image1.png"/></package>')
        archive.writestr('Contents/section0.xml', '''<section><p><run><t>제목</t></run></p>
          <p><run><tbl><tr><tc><cellSpan rowSpan="1" colSpan="1"/><subList><p><run><t>표 값</t></run></p></subList></tc></tr></tbl>
          <pic><img binaryItemIDRef="img1"/></pic></run></p></section>''')
        archive.writestr('BinData/image1.png', png())
    parser = ImageParser()
    result = NativeExtractor(parser, 'native_visual').extract(path, 'hwpx')
    assert parser.calls == 1
    assert [item['category'] for item in result.elements] == ['paragraph', 'table', 'image', 'paragraph']
    assert '표 값' in result.elements[1]['content']['html']
    assert result.elements[2]['source_location']['section'] == 'Contents/section0.xml'


def test_hwpx_skips_image_payloads_without_reading_them(tmp_path, monkeypatch):
    path = tmp_path / 'images.hwpx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('Contents/content.hpf', '<package><item id="img" href="BinData/image.png"/></package>')
        pictures = '<pic><img binaryItemIDRef="img"/></pic>' * 101
        archive.writestr('Contents/section0.xml', '<section><p><t>본문</t>' + pictures + '</p></section>')
        archive.writestr('BinData/image.png', b'x' * (20 * 1024 * 1024 + 1))
    read = ZipFile.read

    def read_without_image(archive, name, *args, **kwargs):
        assert str(name) != 'BinData/image.png'
        return read(archive, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, 'read', read_without_image)
    result = NativeExtractor(None, 'native_text').extract(path, 'hwpx')
    assert result.raw['visual_count'] == 101
    assert any(item['content']['text'] == '본문' for item in result.elements)
    assert result.incomplete


def test_settings_are_json_serializable(tmp_path):
    path = tmp_path / 'example.xlsx'
    workbook(path)
    result = NativeExtractor(None, 'native_text').extract(path, 'xlsx')
    json.dumps(result.elements, ensure_ascii=False)


def test_pptx_text_table_and_image_are_kept_in_slide(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    path = tmp_path / 'example.pptx'
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1)).text_frame.text = '슬라이드 내용'
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    table.cell(0, 0).text = '항목'
    table.cell(1, 0).text = '개발'
    table.cell(1, 1).text = '42'
    slide.shapes.add_picture(io.BytesIO(png()), Inches(1), Inches(3))
    deck.save(path)
    parser = ImageParser()
    result = NativeExtractor(parser, 'native_visual').extract(path, 'pptx')
    assert parser.calls == 1 and not result.incomplete and result.raw['limitations']
    assert any(item['content']['text'] == '슬라이드 내용' for item in result.elements)
    assert any('개발' in item['content']['html'] and '42' in item['content']['html'] for item in result.elements)
    assert result.elements[-1]['source_location'] == {'kind': 'pptx_slide', 'slide': 1}


def test_pptx_many_images_keep_text_and_table(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches

    path = tmp_path / 'images.pptx'
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(3), Inches(1)).text_frame.text = '본문'
    slide.shapes.add_table(1, 1, 0, 0, Inches(1), Inches(1)).table.cell(0, 0).text = '표 값'
    for _ in range(101):
        slide.shapes.add_picture(io.BytesIO(png()), 0, 0)
    deck.save(path)
    def reject_image_open(*args, **kwargs):
        raise AssertionError('unread images must not be decoded')

    monkeypatch.setattr(Image, 'open', reject_image_open)
    result = NativeExtractor(None, 'native_text').extract(path, 'pptx')
    assert result.raw['visual_count'] == 101
    assert any(item['content']['text'] == '본문' for item in result.elements)
    assert any('표 값' in item['content']['html'] for item in result.elements)






@pytest.mark.parametrize('text', ['10 명', '3 억원', '12 월 31 일까지 제출'])
def test_native_heading_inference_rejects_numbers_without_decimal_marker(text):
    assert NativeExtractor._numbered_heading_level(text) is None




@pytest.mark.parametrize('text', ['1.5 배 증가', '2.3 % 상승', '3.5억원', '2.3 million', '1.2 사업 계획'])
def test_ambiguous_decimal_lines_remain_body_without_explicit_heading_style(text):
    assert NativeExtractor._numbered_heading_level(text) is None


def test_explicit_period_numbered_headings_can_be_inferred():
    assert NativeExtractor._numbered_heading_level('1. 사업 개요') == 1
    assert NativeExtractor._numbered_heading_level('1.2. 세부 계획') == 2


def test_consecutive_numbered_text_lines_are_not_inferred_as_headings():
    assert NativeExtractor._consecutive_numbered_items(['1. 대상', '2. 내용', '일반 문장', '3. 절 제목', '절 내용']) == {0, 1}




def test_unknown_checkpoint_prevents_all_new_visual_requests_even_with_gaps(tmp_path):
    path = tmp_path / 'two-images.xlsx'
    book = Workbook()
    book.active['A1'] = '본문'
    book.active.add_image(XLImage(io.BytesIO(png())), 'B2')
    book.active.add_image(XLImage(io.BytesIO(png())), 'C2')
    book.save(path)
    parser = ImageParser()
    checkpoint = {'visuals': [{'index': 1, 'sha256': hashlib.sha256(png()).hexdigest(), 'status': 'started'}]}
    result = NativeExtractor(parser, 'native_visual', checkpoint=checkpoint).extract(path, 'xlsx')
    assert parser.calls == 0 and result.incomplete
    assert len([item for item in result.elements if item.get('_origin') == 'native_image']) == 2



def test_hwpx_table_caption_belongs_to_the_table(tmp_path):
    from indexer.tables.grid import grid_from_html

    path = tmp_path / 'caption.hwpx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('Contents/content.hpf', '<package></package>')
        archive.writestr('Contents/section0.xml', '''<section><p><run><tbl>
          <caption side="TOP"><subList><p><run><t>표 3. 학과별 인원</t></run></p></subList></caption>
          <tr><tc header="1"><cellSpan rowSpan="1" colSpan="1"/><subList><p><run><t>학과</t></run></p></subList></tc></tr>
          <tr><tc><cellSpan rowSpan="1" colSpan="1"/><subList><p><run><t>토목</t></run></p></subList></tc></tr>
          </tbl></run></p></section>''')
    result = NativeExtractor(None, 'native_text').extract(path, 'hwpx')
    [table] = [item for item in result.elements if item['category'] == 'table']
    grid = grid_from_html(table['content']['html'], origin='source')
    assert grid.caption == '표 3. 학과별 인원' and [cell.text for cell in grid.cells] == ['학과', '토목']
