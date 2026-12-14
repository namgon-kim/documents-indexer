"""Text encoding detection (issue #56): what is a fact about the bytes, what a person declared, and what only a
detector found are kept apart. A text whose encoding is not decided is not read, and is never guessed."""
from pathlib import Path

import pytest
from indexer.parsing.text_encoding import (
    ASCII,
    DECLARED,
    DETECTED,
    SIGNATURE,
    VALID_UTF8,
    UndetectableEncoding,
    detect_bytes,
    detect_file,
    read_text,
)

PARAGRAPH = "2026년도 교육혁신 사업 계획서입니다. 설비비는 1,200원이며 일부는 변경될 수 있습니다. 담당자는 김민수입니다."
LONG = "\n".join([PARAGRAPH] * 3) + "\n"


@pytest.mark.parametrize("data,label,basis", [
    (LONG.encode("utf-8"), "UTF-8", VALID_UTF8),
    (b"\xef\xbb\xbf" + LONG.encode("utf-8"), "UTF-8", SIGNATURE),
    (b"\xff\xfe" + LONG.encode("utf-16-le"), "UTF-16LE", SIGNATURE),
    (b"\xfe\xff" + LONG.encode("utf-16-be"), "UTF-16BE", SIGNATURE),
    (b"plain ascii only\n", "UTF-8", ASCII),
])
def test_what_the_bytes_themselves_decide_is_a_fact(data, label, basis):
    text, encoding = read_text(data)
    assert (encoding.label, encoding.basis) == (label, basis) and not encoding.detected
    assert text.lstrip("﻿") == (LONG if b"ascii" not in data else "plain ascii only\n")


@pytest.mark.parametrize("data,label", [
    (LONG.encode("cp949"), "CP949(EUC-KR)"),
    (LONG.encode("utf-16-le"), "UTF-16LE"),
    (LONG.encode("utf-16-be"), "UTF-16BE"),
    ("김민수,서울,100\n이영희,부산,200\n".encode("cp949"), "CP949(EUC-KR)"),
])
def test_an_encoding_only_the_detector_found_is_read_and_is_said_to_be_a_detection(data, label):
    text, encoding = read_text(data)
    assert encoding.label == label and encoding.basis == DETECTED and encoding.detected
    assert text in (LONG, "김민수,서울,100\n이영희,부산,200\n")


@pytest.mark.parametrize("text,codec,label", [("가나다", "utf-16-le", "UTF-16LE"), ("가나다 라", "utf-16-le", "UTF-16LE"),
                                              ("가나다 라", "utf-16-be", "UTF-16BE")])
def test_utf16_without_a_mark_is_not_told_by_its_nul_bytes(text, codec, label):
    """가 is `00 AC` in little-endian: NUL bytes at either place say nothing about the byte order."""
    assert read_text(text.encode(codec))[0] == text
    assert detect_bytes(text.encode(codec)).label == label


@pytest.mark.parametrize("data", [
    "대한민국".encode("cp949"), "김민수".encode("cp949"), "똠양꿍".encode("cp949"), "안녕하세요".encode("cp949"),
    "中文测试".encode("gbk"), "こんにちは".encode("shift_jis"),
])
def test_short_text_that_several_encodings_read_equally_is_not_decided(data):
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(data)
    assert len(caught.value.candidates) > 1 and "UTF-8" in caught.value.reason


@pytest.mark.parametrize("text,codec,name", [("这是一个用于测试的中文文本文件，包含若干句子。" * 5, "gbk", "gb18030"),
                                             ("これは日本語のテスト文書です。いくつかの文があります。" * 5, "shift_jis", "cp932")])
def test_text_the_detector_reads_in_an_encoding_that_is_not_supported_is_not_read(text, codec, name):
    """It is not stored as the Korean letters the same bytes also make in CP949."""
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(text.encode(codec))
    assert name in caught.value.reason and "지원하지 않습니다" in caught.value.reason


def test_a_declared_encoding_decides_when_the_whole_file_decodes_under_it():
    for word, name in (("대한민국", "EUC-KR"), ("똠양꿍", "cp949"), ("김민수", "ms949")):
        text, encoding = read_text(word.encode("cp949"), declared=name)
        assert text == word and (encoding.label, encoding.basis) == ("CP949(EUC-KR)", DECLARED)
    assert read_text(b"\xef\xbb\xbf" + "가나다".encode(), declared="utf8")[0].lstrip("﻿") == "가나다"
    with pytest.raises(UndetectableEncoding, match="지정한 인코딩"):
        detect_bytes("대한민국".encode("cp949"), declared="utf-8")  # it does not decode as what was declared
    with pytest.raises(UndetectableEncoding, match="지원하지 않는 인코딩"):
        detect_bytes(b"abc", declared="shift_jis")


@pytest.mark.parametrize("data", [
    b"",
    b"\x00\x01\x02\x03binary\x00\x00",
    b"\xff\xfe\x00\x00abcd",  # UTF-32
    "caf\xe9 cr\xe8me br\xfbl\xe9e\n".encode("latin-1"),  # several single-byte encodings read it alike
    bytes(range(128, 256)) * 3,
])
def test_bytes_that_are_not_decided_or_not_text_are_refused_with_the_action(data):
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(data)
    assert caught.value.reason


def test_valid_utf8_is_text_whatever_characters_it_holds():
    for text in ("공문 기호 \x1b[0m 끝\n", "emoji \U0001FAE8 \U0001F600\n", "tab\tform\x0cfeed\n"):
        assert read_text(text.encode("utf-8"))[1].label == "UTF-8"


def test_the_whole_file_decides_not_its_first_megabyte(tmp_path: Path):
    """The text can start after any number of ASCII bytes: the detector is given the text from where it starts."""
    path = tmp_path / "late.txt"
    path.write_bytes(b"a,b\n" + b"1,2\n" * 400_000 + LONG.encode("cp949"))
    encoding = detect_file(path)
    assert encoding.label == "CP949(EUC-KR)" and encoding.basis == DETECTED
    path.write_bytes(b"a,b\n" + b"1,2\n" * 400_000 + LONG.encode("cp949") + b"\xff broken")
    with pytest.raises(UndetectableEncoding):
        detect_file(path)  # a late byte that the one clean encoding cannot decode refuses the file


def test_a_file_is_the_same_whether_it_is_read_whole_or_in_chunks(tmp_path: Path, monkeypatch):
    from indexer.parsing import text_encoding
    monkeypatch.setattr(text_encoding, "CHUNK_BYTES", 7)  # characters and NUL pairs are cut at chunk edges
    for name, data in (("cp949", LONG.encode("cp949")), ("utf8", LONG.encode("utf-8")),
                       ("utf16", LONG.encode("utf-16-le")), ("bom", b"\xff\xfe" + LONG.encode("utf-16-le"))):
        path = tmp_path / name
        path.write_bytes(data)
        assert detect_file(path) == detect_bytes(data)
