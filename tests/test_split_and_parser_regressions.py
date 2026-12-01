"""Text and table-cell splitting offsets and parser adapter regressions."""
import itertools

import httpx
import pytest
from indexer.contracts import IndexerError
from indexer.embedding_input import embedding_text
from indexer.parsing.contracts import ParserConfig, ParseRequest
from indexer.parsing.normalization import clean
from indexer.parsing.paddle_vl_adapter import PaddleVLParser
from indexer.parsing.upstage_adapter import UpstageParser
from indexer.table_evidence import split_cell_source


def test_table_fragment_offsets_use_source_characters_through_unicode_normalization():
    raw = '  ' + '\u0344' * 37 + ' e\u0301\n  '
    parts = list(split_cell_source(raw, chars=13, max_bytes=17))
    assert len(parts) > 1 and ''.join(part['source_text'] for part in parts) == raw
    for part in parts:
        assert part['source_text'] == raw[part['source_start']:part['source_end']]
        assert embedding_text(clean(part['source_text'])) == part['text']
        assert len(part['text'].encode()) <= 17


def test_paddle_textless_image_is_reviewable(tmp_path):
    path = tmp_path / 'a.pdf'
    path.write_bytes(b'%PDF')
    raw = {'errorCode': 0, 'result': {'layoutParsingResults': [{'prunedResult': {'parsing_res_list': [
        {'block_label': 'image', 'block_content': ''}]}}]}}
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=raw))) as client:
        result = PaddleVLParser(ParserConfig('paddle_vl', 'http://example', ''), client).parse(ParseRequest(path, 'pdf', page_count=1))
    assert not result.incomplete and result.raw['warnings']


@pytest.mark.parametrize('connection', [False, True])
def test_upstage_sync_errors_have_specific_code(tmp_path, connection):
    path = tmp_path / 'a.pdf'
    path.write_bytes(b'%PDF')
    def reply(request):
        if connection:
            raise httpx.ConnectError('not connected', request=request)
        return httpx.Response(200, text='not json')
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        parser = UpstageParser(ParserConfig('upstage', 'https://example', 'key'), client)
        with pytest.raises(IndexerError) as error:
            parser.parse(ParseRequest(path, 'pdf', page_count=1))
    assert error.value.code == ('PARSER_CONNECTION_FAILED' if connection else 'PARSE_RESPONSE_INVALID')


def test_overlap_starts_at_word_boundaries_and_ranges_are_exact():
    from indexer.embedding_input import split_text_ranges

    text = ' '.join(['교육과정', '인증서', '프로그램', '학위'] * 100)
    ranges = list(split_text_ranges(text, chars=70, max_bytes=210, overlap=17))
    assert len(ranges) > 2
    for part, start, end in ranges:
        assert part == text[start:end]
        assert start == 0 or text[start - 1].isspace()
        assert end == len(text) or text[end].isspace()
    assert all(a[2] >= b[1] for a, b in itertools.pairwise(ranges))


def test_oversized_single_word_splits_only_when_necessary():
    from indexer.embedding_input import split_text_ranges

    text = '인증서' * 100
    ranges = list(split_text_ranges(text, chars=100, max_bytes=60, overlap=10))
    assert len(ranges) > 1
    assert all(part == text[start:end] and len(part.encode()) <= 60 for part, start, end in ranges)
    assert ''.join(part for part, _, _ in ranges) == text


