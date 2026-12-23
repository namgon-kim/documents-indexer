import base64
import io
import json

import httpx
import pytest
from indexer.contracts import IndexerError
from indexer.parsing.contracts import ParserConfig, ParseRequest
from indexer.parsing.registry import build_registry
from PIL import Image


def image_bytes(size=(100, 60), mode='RGB', kind='PNG', color=0, **save):
    output = io.BytesIO()
    Image.new(mode, size, color).save(output, kind, **save)
    return output.getvalue()


def test_paddle_vl_rejects_unsupported_format_and_dpi(tmp_path):
    path = tmp_path / "document.pdf"
    path.write_bytes(b"%PDF-test")
    with httpx.Client() as client:
        parser = build_registry(client, remote_timeout=30, job_timeout=900).create(ParserConfig("paddle_vl", "http://proxy/ocr/vl", ""))
        for request, code in [(ParseRequest(path, "hwp"), "PARSER_FORMAT_UNSUPPORTED"),
                              (ParseRequest(path, "pdf", dpi=300), "DPI_UNSUPPORTED")]:
            with pytest.raises(IndexerError) as error:
                parser.parse(request)
            assert error.value.code == code


def test_paddle_vl_sends_embedded_image_as_image_type(tmp_path):
    path = tmp_path / 'figure.png'
    path.write_bytes(image_bytes())

    def respond(request):
        body = json.loads(request.content)
        assert body['fileType'] == 1
        assert body['useOcrForImageBlock'] is True and body['useChartRecognition'] is True
        return httpx.Response(200, json={'errorCode': 0, 'result': {'layoutParsingResults': [
            {'prunedResult': {'parsing_res_list': [{'block_label': 'text', 'block_content': '내용'}]}}]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = build_registry(client, remote_timeout=30, job_timeout=900).create(
            ParserConfig('paddle_vl', 'http://proxy', ''))
        result = parser.parse(ParseRequest(path, 'png', page_count=1))
        assert result.elements[0]['content']['text'] == '내용'


def test_paddle_vl_image_options_honor_explicit_settings(tmp_path):
    path = tmp_path / 'figure.png'
    path.write_bytes(image_bytes())
    def respond(request):
        body = json.loads(request.content)
        assert body['useOcrForImageBlock'] is False and body['useChartRecognition'] is False
        return httpx.Response(200, json={'errorCode': 0, 'result': {'layoutParsingResults': [
            {'prunedResult': {'parsing_res_list': []}}]}})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = build_registry(client, remote_timeout=30, job_timeout=900).create(
            ParserConfig('paddle_vl', 'http://proxy', '', options={'useOcrForImageBlock': 'false', 'useChartRecognition': 'false'}))
        parser.parse(ParseRequest(path, 'png', page_count=1))


@pytest.mark.parametrize('suffix, ocr, reads_pictures', [
    ('png', 'auto', True), ('png', 'force', True), ('jpg', 'auto', True), ('jpeg', 'auto', True),
    ('pdf', 'force', True), ('pdf', 'auto', False)])
@pytest.mark.parametrize('operator', [None, 'true', 'false'])
def test_paddle_vl_reads_pictures_only_when_no_one_else_does(tmp_path, suffix, ocr, reads_pictures, operator):
    path = tmp_path / f'unit.{suffix}'
    path.write_bytes(b'%PDF-test' if suffix == 'pdf' else image_bytes())
    keys = ('useOcrForImageBlock', 'useChartRecognition')
    sent = {}

    def respond(request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={'errorCode': 0, 'result': {'layoutParsingResults': [
            {'prunedResult': {'parsing_res_list': []}}]}})

    options = {key: operator for key in keys} if operator else {}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        build_registry(client, remote_timeout=30, job_timeout=900).create(
            ParserConfig('paddle_vl', 'http://proxy', '', options=options)).parse(
                ParseRequest(path, suffix, ocr=ocr, page_count=1))
    # the operator's value wins; without one the option is sent only where the pictures would go unread
    expected = json.loads(operator) if operator else (True if reads_pictures else None)
    assert [sent.get(key) for key in keys] == [expected, expected]


def read_block(tmp_path, data, suffix, page, box):
    """The one block the adapter returns when the provider answers `box` on a page of `page`, and what was sent."""
    path = tmp_path / f'image.{suffix}'
    path.write_bytes(data)
    sent = {}

    def respond(request):
        sent['file'] = base64.b64decode(json.loads(request.content)['file'])
        return httpx.Response(200, json={'errorCode': 0, 'result': {'layoutParsingResults': [{'prunedResult': {
            'width': page[0], 'height': page[1],
            'parsing_res_list': [{'block_label': 'image', 'block_content': '내용', 'block_bbox': box}]}}]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = build_registry(client, remote_timeout=30, job_timeout=900).create(
            ParserConfig('paddle_vl', 'http://proxy', '')).parse(ParseRequest(path, suffix, page_count=1))
    return result.elements[0], sent['file']


@pytest.mark.parametrize('mode, kind, color', [
    ('RGB', 'PNG', (10, 20, 30)), ('RGBA', 'PNG', (10, 20, 30, 0)), ('L', 'PNG', 40), ('LA', 'PNG', (40, 9)),
    ('P', 'PNG', 0), ('1', 'PNG', 0), ('I;16', 'PNG', 4000), ('RGB', 'JPEG', (10, 20, 30)), ('L', 'JPEG', 40),
    ('CMYK', 'JPEG', (0, 0, 0, 200))])
def test_paddle_vl_adds_a_white_margin_around_an_image_file(tmp_path, mode, kind, color):
    suffix = 'png' if kind == 'PNG' else 'jpg'
    _, sent = read_block(tmp_path, image_bytes((100, 60), mode, kind, color), suffix, (120, 72), [0, 0, 1, 1])
    with Image.open(io.BytesIO(sent)) as padded:
        assert padded.format == kind and padded.size == (120, 72)
        pixels = padded.convert('RGB')
    assert pixels.getpixel((2, 2)) == (255, 255, 255) and pixels.getpixel((117, 69)) == (255, 255, 255)
    assert pixels.getpixel((60, 36)) != (255, 255, 255)


@pytest.mark.parametrize('page, box, size, expected', [
    ((120, 72), [10, 6, 110, 66], (100, 60), [0, 0, 100, 60]),
    ((120, 72), [0, 0, 70, 36], (100, 60), [0, 0, 60, 30]),  # reaching into the margin: the image's edge
    ((120, 72), [0, 0, 8, 5], (100, 60), None),  # wholly in the margin
    ((72, 120), [6, 10, 36, 70], (60, 100), [0, 0, 30, 60]),  # turned by the file's orientation tag
    ((500, 300), [10, 6, 110, 66], (None, None), None)])  # a page that is not the image sent: place unknown
def test_paddle_vl_gives_boxes_of_the_original_image(tmp_path, page, box, size, expected):
    element, _ = read_block(tmp_path, image_bytes(), 'png', page, box)
    assert element['coordinates'] == expected
    assert (element['_page_width'], element['_page_height']) == size


def test_paddle_vl_keeps_the_orientation_tag(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6
    _, sent = read_block(tmp_path, image_bytes(kind='JPEG', exif=exif.tobytes()), 'jpg', (72, 120), [0, 0, 1, 1])
    with Image.open(io.BytesIO(sent)) as padded:
        assert padded.size == (120, 72) and padded.getexif()[0x0112] == 6


def test_paddle_vl_refuses_an_image_it_cannot_read(tmp_path):
    with pytest.raises(IndexerError) as error:
        read_block(tmp_path, b'not an image', 'png', (1, 1), [0, 0, 1, 1])
    assert error.value.code == 'PARSER_INPUT_UNSUPPORTED'


def test_paddle_vl_uses_configured_base_and_custom_path(tmp_path):
    path = tmp_path / "document.pdf"
    path.write_bytes(b"%PDF-test")

    def respond(request):
        assert str(request.url) == "http://proxy/custom/v1/infer"
        return httpx.Response(200, json={"errorCode": 0, "result": {"layoutParsingResults": [
            {"prunedResult": {"parsing_res_list": []}}]}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = build_registry(client, remote_timeout=30, job_timeout=900).create(
            ParserConfig("paddle_vl", "http://proxy/custom", "", options={"endpoint_path": "/v1/infer"}))
        assert parser.parse(ParseRequest(path, "pdf", page_count=1)).provider == "paddle_vl"


def test_image_timeout_is_shorter_than_pdf_timeout_and_never_sent_as_api_option(tmp_path):
    from indexer.parsing.paddle_vl_adapter import PaddleVLParser
    image = tmp_path / 'page.png'
    image.write_bytes(image_bytes())
    received = []
    def respond(request):
        received.append((request.extensions['timeout']['read'], json.loads(request.content)))
        return httpx.Response(200, json={'errorCode': 0, 'result': {'layoutParsingResults': [
            {'prunedResult': {'parsing_res_list': [{'block_label': 'text', 'block_content': '내용'}]}}]}})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = PaddleVLParser(ParserConfig('paddle_vl', 'http://proxy', '', sync_timeout=900,
                                options={'image_timeout_seconds': '12'}), client)
        parser.parse(ParseRequest(image, 'png', page_count=1, timeout_seconds=parser.image_timeout_seconds))
        parser.parse(ParseRequest(image, 'png', page_count=1))
    assert [item[0] for item in received] == [12, 900]
    assert all('image_timeout_seconds' not in body for _, body in received)
