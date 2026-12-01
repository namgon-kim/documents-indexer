import hashlib
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from indexer.contracts import IndexerError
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


def test_image_warnings_clear_only_after_every_image_is_resolved(tmp_path):
    from indexer.parsing.image_actions import apply_image_actions

    asset = hashlib.sha256(png()).hexdigest()
    (tmp_path / asset).write_bytes(png())
    anchors = [{'_origin': 'native_image', '_visual_id': f'image-{i}', '_asset_id': asset,
                '_image_format': 'png', 'content': {'text': '', 'html': ''}} for i in range(2)]
    base = {'provider': 'native_xlsx', 'elements': anchors, 'raw': {'warnings': [
        '텍스트를 확인할 수 없는 이미지가 있습니다.', '결과를 확인할 수 없는 이미지가 있습니다.',
        '차트는 직접 추출하지 않았습니다.']}}
    first = apply_image_actions(base, {'image-0': 'exclude'}, None, lambda key: tmp_path / key, {}, None, None)
    assert first.incomplete and '텍스트를 확인할 수 없는 이미지가 있습니다.' in first.raw['warnings']
    second = apply_image_actions({'provider': first.provider, 'elements': first.elements, 'raw': first.raw},
                                 {'image-1': 'describe'}, None, lambda key: tmp_path / key, {}, None, None,
                                 {'image-1': '조감도'})
    assert second.incomplete and second.raw['warnings'] == ['차트는 직접 추출하지 않았습니다.']


def test_image_warning_is_removed_when_last_image_resolved(tmp_path):
    from indexer.parsing.image_actions import apply_image_actions
    asset = hashlib.sha256(png()).hexdigest()
    (tmp_path / asset).write_bytes(png())
    anchor = {'_origin': 'native_image', '_visual_id': 'image-0', '_asset_id': asset,
              '_image_format': 'png', 'content': {'text': '', 'html': ''}}
    base = {'provider': 'native_xlsx', 'elements': [anchor], 'raw': {'warnings': [
        '텍스트를 확인할 수 없는 이미지가 있습니다.', '결과를 확인할 수 없는 이미지가 있습니다.']}}
    result = apply_image_actions(base, {'image-0': 'describe'}, None, lambda key: tmp_path / key,
                                 {}, None, None, {'image-0': '도식 설명'})
    assert not result.incomplete and result.raw['warnings'] == []


@pytest.mark.parametrize('text', ['10 명', '3 억원', '12 월 31 일까지 제출'])
def test_native_heading_inference_rejects_numbers_without_decimal_marker(text):
    assert NativeExtractor._numbered_heading_level(text) is None


def test_paddle_visual_response_keeps_text_and_completed_checkpoint(tmp_path):
    import httpx
    from indexer.parsing.contracts import ParserConfig
    from indexer.parsing.image_actions import apply_image_actions
    from indexer.parsing.paddle_vl_adapter import PaddleVLParser
    path = tmp_path / 'report.xlsx'
    workbook(path)
    payload = {'errorCode': 0, 'result': {'layoutParsingResults': [{'prunedResult': {'parsing_res_list': [
        {'block_label': 'image', 'block_content': ''},
        {'block_label': 'text', 'block_content': '2024 매출 120억'}]}}]}}
    events = []
    assets = {}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))) as client:
        parser = PaddleVLParser(ParserConfig('paddle_vl', 'http://example', ''), client)
        first = NativeExtractor(parser, 'native_visual', persist=lambda event, data: events.append(data),
                                save_image=lambda key, data: assets.setdefault(key, data)).extract(path, 'xlsx')
        assert any(item.get('content', {}).get('text') == '2024 매출 120억' for item in first.elements)
        assert events[-1]['status'] == 'completed' and not first.incomplete
        assert not any(item.get('status') == 'started' for item in events[-1:])
        anchor = next(item for item in first.elements if item.get('_origin') == 'native_image')
        image_path = tmp_path / anchor['_asset_id']
        image_path.write_bytes(assets[anchor['_asset_id']])
        action_events = []
        edited = apply_image_actions({'provider': first.provider, 'elements': first.elements, 'raw': first.raw},
            {anchor['_visual_id']: 'both'}, parser, lambda _: image_path, {},
            lambda event, data: action_events.append(data), None)
        assert any(item.get('content', {}).get('text') == '2024 매출 120억' for item in edited.elements)
        assert action_events[-1]['status'] == 'completed' and not edited.incomplete


@pytest.mark.parametrize('text', ['1.5 배 증가', '2.3 % 상승', '3.5억원', '2.3 million', '1.2 사업 계획'])
def test_ambiguous_decimal_lines_remain_body_without_explicit_heading_style(text):
    assert NativeExtractor._numbered_heading_level(text) is None


def test_explicit_period_numbered_headings_can_be_inferred():
    assert NativeExtractor._numbered_heading_level('1. 사업 개요') == 1
    assert NativeExtractor._numbered_heading_level('1.2. 세부 계획') == 2


def test_consecutive_numbered_text_lines_are_not_inferred_as_headings():
    assert NativeExtractor._consecutive_numbered_items(['1. 대상', '2. 내용', '일반 문장', '3. 절 제목', '절 내용']) == {0, 1}


def test_visual_timeout_preserves_text_and_stops_later_image_requests(tmp_path):
    path = tmp_path / 'two-images.xlsx'
    book = Workbook()
    book.active['A1'] = '보존할 본문'
    book.active.add_image(XLImage(io.BytesIO(png())), 'B2')
    book.active.add_image(XLImage(io.BytesIO(png())), 'C2')
    book.save(path)
    class TimeoutParser(ImageParser):
        def parse(self, request):
            self.calls += 1
            raise IndexerError('PARSER_SYNC_TIMEOUT', '시간 초과', 503)
    parser, events, progress = TimeoutParser(), [], []
    result = NativeExtractor(parser, 'native_visual', persist=lambda event, data: events.append(data),
                             progress=lambda completed, total: progress.append((completed, total))).extract(path, 'xlsx')
    assert parser.calls == 1 and events[0]['status'] == 'started'
    assert progress[0] == (0, 2)
    assert result.incomplete and any('응답을 확인하지 못해' in warning for warning in result.raw['warnings'])
    assert any('보존할 본문' in item['content'].get('html', '') for item in result.elements)
    assert len([item for item in result.elements if item.get('_origin') == 'native_image']) == 2
    from indexer.parsing.image_actions import apply_image_actions
    actions = {item['_visual_id']: 'exclude' for item in result.elements if item.get('_origin') == 'native_image'}
    reviewed = apply_image_actions({'provider': result.provider, 'elements': result.elements, 'raw': result.raw},
                                   actions, parser, lambda _: path, {}, None, None)
    assert not reviewed.incomplete and not reviewed.raw['warnings'] and parser.calls == 1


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

