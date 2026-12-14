"""Text encoding detection (issue #56): the encoding is told from facts about the bytes of the whole file, never from
statistics about the language of the text; what is a fact and what is a guess is recorded as such."""
from pathlib import Path

import pytest
from indexer.parsing.text_encoding import (
    ASCII,
    CP949_EXTENSION,
    KS_X_1001,
    NUL_PATTERN,
    SIGNATURE,
    VALID_UTF8,
    UndetectableEncoding,
    detect_bytes,
    detect_file,
    read_text,
)

TEXT = "2026년도 교육혁신 사업 계획\n\n설비비는 1,200원이며 ※ 일부는 변경될 수 있다.\n"


@pytest.mark.parametrize("data,label,basis", [
    (TEXT.encode("utf-8"), "UTF-8", VALID_UTF8),
    (b"\xef\xbb\xbf" + TEXT.encode("utf-8"), "UTF-8 BOM", SIGNATURE),
    (TEXT.encode("cp949"), "CP949(EUC-KR)", KS_X_1001),
    (b"\xff\xfe" + TEXT.encode("utf-16-le"), "UTF-16LE BOM", SIGNATURE),
    (b"\xfe\xff" + TEXT.encode("utf-16-be"), "UTF-16BE BOM", SIGNATURE),
    (TEXT.encode("utf-16-le"), "UTF-16LE", NUL_PATTERN),
    (TEXT.encode("utf-16-be"), "UTF-16BE", NUL_PATTERN),
    (b"plain ascii only\n", "UTF-8", ASCII),
])
def test_the_encoding_is_told_with_its_basis_and_the_text_is_not_garbled(data, label, basis):
    text, encoding = read_text(data)
    assert (encoding.label, encoding.basis) == (label, basis) and not encoding.inferred
    assert text.lstrip("﻿") == (TEXT if b"ascii" not in data else "plain ascii only\n")


@pytest.mark.parametrize("word", ["대한민국", "안녕하세요", "김민수", "서울특별시 강남구", "가", "한글 abc 123"])
def test_short_cp949_text_is_read_as_cp949_whatever_its_length_or_letters(word):
    """The earlier rule asked for a share of Hangul or of common syllables: short names and greetings failed it."""
    text, encoding = read_text(word.encode("cp949"))
    assert text == word and encoding.label == "CP949(EUC-KR)" and encoding.basis == KS_X_1001


def test_text_with_cp949_extension_syllables_is_read_as_cp949_and_said_to_be_inferred():
    """똠 is outside KS X 1001: the bytes decode as CP949 only, which Shift_JIS or GBK text can also do."""
    for word in ("똠양꿍", "쀍쀍 text"):
        text, encoding = read_text(word.encode("cp949"))
        assert text == word and encoding.label == "CP949(EUC-KR)"
        assert encoding.basis == CP949_EXTENSION and encoding.inferred


def test_utf16_without_a_mark_is_told_by_its_nul_pattern_not_by_its_letters():
    for codec, label in (("utf-16-le", "UTF-16LE"), ("utf-16-be", "UTF-16BE")):
        text, encoding = read_text("안녕하세요\n두 번째 줄".encode(codec))
        assert encoding.label == label and text == "안녕하세요\n두 번째 줄"
    # NUL bytes at both places: no text encoding looks like that
    with pytest.raises(UndetectableEncoding):
        detect_bytes(b"a\x00b\x00\x00c")


@pytest.mark.parametrize("data", [
    b"",
    b"\x00\x01\x02\x03binary\x00\x00",
    b"\xff\xfe\x00\x00abcd",  # UTF-32
    "caf\xe9 cr\xe8me br\xfbl\xe9e\n".encode("latin-1"),  # decodes under none of the supported encodings
    bytes(range(128, 256)) * 3,
    b"\xff\xfe" + "a".encode("utf-16-le")[:1],  # a mark, but not a whole UTF-16 character after it
])
def test_bytes_that_no_supported_encoding_reads_are_refused_with_the_action(data):
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(data)
    assert caught.value.reason


def test_valid_utf8_is_text_whatever_characters_it_holds():
    for text in ("공문 기호 \x1b[0m 끝\n", "emoji \U0001FAE8 \U0001F600\n", "tab\tform\x0cfeed\n"):
        assert read_text(text.encode("utf-8"))[1].label == "UTF-8"


def test_the_whole_file_decides_not_its_first_megabyte(tmp_path: Path):
    """A file that starts as ASCII can hold its first Hangul anywhere: the encoding is a fact about all the bytes."""
    path = tmp_path / "late.txt"
    path.write_bytes(b"a,b\n" + b"1,2\n" * 400_000 + "가,나\n".encode("cp949"))
    assert detect_file(path).label == "CP949(EUC-KR)"
    path.write_bytes(b"a,b\n" + b"1,2\n" * 400_000 + "가,나\n".encode() + b"\xff broken")
    with pytest.raises(UndetectableEncoding):
        detect_file(path)  # a late byte that decodes under no supported encoding refuses the file
    path.write_bytes(b"a\n" * 600_000 + "ß".encode()[:1])  # a character cut at the very end
    with pytest.raises(UndetectableEncoding):
        detect_file(path)


def test_a_file_is_the_same_whether_it_is_read_whole_or_in_chunks(tmp_path: Path, monkeypatch):
    from indexer.parsing import text_encoding
    monkeypatch.setattr(text_encoding, "CHUNK_BYTES", 7)  # characters and NUL pairs are cut at chunk edges
    for name, data in (("cp949", TEXT.encode("cp949")), ("utf8", TEXT.encode("utf-8")),
                       ("utf16", TEXT.encode("utf-16-le")), ("bom", b"\xff\xfe" + TEXT.encode("utf-16-le"))):
        path = tmp_path / name
        path.write_bytes(data)
        assert detect_file(path) == detect_bytes(data)
