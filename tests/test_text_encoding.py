"""Text encoding detection (issue #56): Korean text in UTF-8, UTF-8 BOM, UTF-16 and CP949/EUC-KR is read without
garbled letters; bytes whose encoding is not certain are refused with what to do."""
import pytest
from indexer.ingestion.text_encoding import UndetectableEncoding, detect_encoding, read_text

TEXT = "2026년도 교육혁신 사업 계획\n\n설비비는 1,200원이며 ※ 일부는 변경될 수 있다.\n"


@pytest.mark.parametrize("data,label", [
    (TEXT.encode("utf-8"), "UTF-8"),
    (b"\xef\xbb\xbf" + TEXT.encode("utf-8"), "UTF-8 BOM"),
    (TEXT.encode("cp949"), "CP949(EUC-KR)"),
    (b"\xff\xfe" + TEXT.encode("utf-16-le"), "UTF-16LE BOM"),
    (b"\xfe\xff" + TEXT.encode("utf-16-be"), "UTF-16BE BOM"),
    (TEXT.encode("utf-16-le"), "UTF-16LE"),
    (TEXT.encode("utf-16-be"), "UTF-16BE"),
])
def test_the_encoding_is_detected_and_the_text_is_not_garbled(data, label):
    text, encoding = read_text(data)
    assert encoding.label == label
    assert text.lstrip("﻿") == TEXT


def test_plain_ascii_is_utf8():
    assert read_text(b"plain ascii only\n")[1].label == "UTF-8"


@pytest.mark.parametrize("data", [
    b"",
    b"\x00\x01\x02\x03binary\x00\x00",
    b"\xff\xfe\x00\x00abcd",  # UTF-32
    "caf\xe9 cr\xe8me br\xfbl\xe9e\n".encode("latin-1"),  # Latin-1: not Korean, not UTF-8
    bytes(range(128, 256)) * 3,
    "テキスト\n".encode("shift_jis"),
])
def test_bytes_that_are_not_certainly_text_are_refused_with_the_action(data):
    with pytest.raises(UndetectableEncoding) as caught:
        detect_encoding(data)
    assert caught.value.reason


def test_a_probe_cut_inside_a_character_is_not_an_error():
    for data, label in ((TEXT.encode("utf-8"), "UTF-8"), (TEXT.encode("cp949"), "CP949(EUC-KR)"),
                        (b"\xff\xfe" + TEXT.encode("utf-16-le"), "UTF-16LE BOM")):
        for cut in range(len(data) - 3, len(data)):
            assert detect_encoding(data[:cut], complete=False).label == label


def test_a_file_that_does_not_decode_whole_is_refused_not_replaced():
    with pytest.raises(UndetectableEncoding):
        read_text(TEXT.encode("utf-8") + b"\xff\xfe broken tail")
