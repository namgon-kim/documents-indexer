"""Text encoding detection (issue #56): what is a fact about the bytes, what a person declared, and what only a
detector found are kept apart. A detector's score is evidence, not proof: it is accepted only where the bytes
corroborate it. A text whose encoding is not decided is not read, and is never guessed."""
from pathlib import Path

import pytest
from indexer.parsing.text_encoding import (
    ASCII,
    DECLARED,
    KS_X_1001,
    SIGNATURE,
    VALID_UTF8,
    UndetectableEncoding,
    detect_bytes,
    detect_file,
    read_text,
)

PARAGRAPH = "2026년도 교육혁신 사업 계획서입니다. 설비비는 1,200원이며 일부는 변경될 수 있습니다. 담당자는 김민수입니다."
LONG = "\n".join([PARAGRAPH] * 3) + "\n"
JAPANESE = "これは日本語のテスト文書です。いくつかの文があります。業務報告書を確認してください。" * 5
CHINESE = "这是一个用于测试的中文文本文件，包含若干句子。业务报告书。" * 5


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


@pytest.mark.parametrize("data", [LONG.encode("cp949"), "김민수,서울,100\n이영희,부산,200\n".encode("cp949")])
def test_cp949_the_detector_finds_is_read_when_the_bytes_corroborate_it(data):
    """Exactly one clean reading, and the whole file stays inside the KS X 1001 code area."""
    text, encoding = read_text(data)
    assert encoding.label == "CP949(EUC-KR)" and encoding.basis == KS_X_1001 and encoding.detected
    assert text == data.decode("cp949")


@pytest.mark.parametrize("data", [(LONG + "똠양꿍 쀍\n").encode("cp949"), JAPANESE.encode("shift_jis"),
                                  "業務報告書".encode("shift_jis"), "業務報告書の確認\n".encode("shift_jis")])
def test_a_detection_the_bytes_do_not_corroborate_is_not_read_as_cp949(data):
    """Shift_JIS text decodes as CP949 too (`業務報告書` → `떾뼮뺪뜍룕`): a clean score does not make it Korean. CP949's
    extension area is where the encodings overlap."""
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(data)
    assert caught.value.reason


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_utf16_without_a_mark_is_never_decided_by_the_detector_or_by_its_nul_bytes(codec):
    """가 is `00 AC`: NUL bytes at either place say nothing about the byte order."""
    for text in ("가나다", "가나다 라", LONG):
        with pytest.raises(UndetectableEncoding) as caught:
            detect_bytes(text.encode(codec))
        assert "BOM" in caught.value.reason or "후보" in caught.value.reason
        decoded, encoding = read_text(text.encode(codec), declared=codec)
        assert decoded == text and encoding.basis == DECLARED


@pytest.mark.parametrize("data", [
    "대한민국".encode("cp949"), "김민수".encode("cp949"), "똠양꿍".encode("cp949"), "안녕하세요".encode("cp949"),
    "中文测试".encode("gbk"), "こんにちは".encode("shift_jis"),
])
def test_short_text_that_several_encodings_read_equally_is_not_decided(data):
    with pytest.raises(UndetectableEncoding) as caught:
        detect_bytes(data)
    assert len(caught.value.candidates) > 1 and "UTF-8" in caught.value.reason


@pytest.mark.parametrize("text,codec,name", [(CHINESE, "gbk", "gb18030"), (JAPANESE, "shift_jis", "cp932")])
def test_text_the_detector_reads_in_an_encoding_that_is_not_supported_is_not_read(text, codec, name):
    with pytest.raises(UndetectableEncoding):
        detect_bytes(text.encode(codec))


def test_a_declared_encoding_is_applied_as_the_persons_statement_when_the_whole_file_decodes():
    for word, name in (("대한민국", "EUC-KR"), ("똠양꿍", "cp949"), ("김민수", "ms949"), ("業務報告書", "cp949")):
        text, encoding = read_text(word.encode("cp949"), declared=name)
        assert text == word and (encoding.label, encoding.basis) == ("CP949(EUC-KR)", DECLARED)
        assert not encoding.detected  # a declaration, not a finding about the bytes
    assert read_text(b"\xef\xbb\xbf" + "가나다".encode(), declared="utf8")[0].lstrip("﻿") == "가나다"
    # it wins over the detector's reading, which here would be another one: the person says it is CP949
    assert read_text("業務報告書".encode("shift_jis"), declared="cp949")[1].basis == DECLARED


def test_a_declaration_the_file_contradicts_is_an_error_not_a_fallback():
    with pytest.raises(UndetectableEncoding, match="지정한 인코딩"):
        detect_bytes("대한민국".encode("cp949"), declared="utf-8")  # it does not decode as what was declared
    with pytest.raises(UndetectableEncoding, match="BOM"):
        detect_bytes(b"\xff\xfe" + LONG.encode("utf-16-le"), declared="utf-8")  # another encoding's mark
    with pytest.raises(UndetectableEncoding, match="BOM"):
        detect_bytes(b"\xef\xbb\xbf" + LONG.encode("utf-8"), declared="utf-16-le")
    with pytest.raises(UndetectableEncoding, match="지원하지 않는 인코딩"):
        detect_bytes(b"abc", declared="shift_jis")
    assert read_text(b"\xff\xfe" + LONG.encode("utf-16-le"), declared="utf-16-le")[1].basis == DECLARED  # agrees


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
    assert encoding.label == "CP949(EUC-KR)" and encoding.basis == KS_X_1001
    path.write_bytes(b"a,b\n" + b"1,2\n" * 400_000 + LONG.encode("cp949") + b"\xff broken")
    with pytest.raises(UndetectableEncoding):
        detect_file(path)  # a late byte the one clean encoding cannot decode refuses the file


def test_a_file_is_the_same_whether_it_is_read_whole_or_in_chunks(tmp_path: Path, monkeypatch):
    from indexer.parsing import text_encoding
    monkeypatch.setattr(text_encoding, "CHUNK_BYTES", 7)  # characters and NUL pairs are cut at chunk edges
    for name, data in (("cp949", LONG.encode("cp949")), ("utf8", LONG.encode("utf-8")),
                       ("bom", b"\xff\xfe" + LONG.encode("utf-16-le"))):
        path = tmp_path / name
        path.write_bytes(data)
        assert detect_file(path) == detect_bytes(data)
