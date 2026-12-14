"""The character encoding of a text file (TXT, Markdown, CSV, TSV), detected from its bytes — never guessed.

The source file is never changed: the encoding is only how its bytes are read, and it is recorded with the
processing result (`TextEncoding.label`). Korean documents come as UTF-8 (with or without a byte order mark),
UTF-16 (with a mark; without one, as some Windows tools write it) and CP949, the Windows code page that holds all
of EUC-KR (what Notepad calls "ANSI" on Korean Windows). The rules, in order:

1. A byte order mark decides: UTF-8, UTF-16 LE or BE. (UTF-32 is not read.)
2. Bytes that are not text — NUL bytes in a file with no UTF-16 pattern — are refused.
3. Valid UTF-8 is UTF-8 (whatever characters it holds, as before this module): the multi-byte forms of the other encodings are almost never also valid UTF-8, and plain
   ASCII is the same in all of them.
4. Otherwise the candidates are CP949 and UTF-16 without a mark (either order of the bytes). A candidate stands
   only when its whole text decodes and reads as text of this language: the letters it holds that are not ASCII
   are mostly Hangul, the rest letters of other scripts, punctuation, symbols or digits, and there is no control
   character, replacement character or unassigned code point; a CP949 text is also almost all common syllables
   (KS X 1001), as Korean is and other double-byte encodings decoded as CP949 are not. When two candidates stand, or none, the encoding is
   not certain and the file is refused (`UndetectableEncoding`, with what to do): a text decoded under the wrong
   encoding would be stored as garbled letters, which is worse than no document.

A probe (the first bytes of a file, `complete=False`) may end inside a character; a decoding error in its last
few bytes is that cut, not an error of the file.
"""
import unicodedata
from dataclasses import dataclass

TEXT_CONTROLS = frozenset("\t\n\r\f")
MIN_HANGUL_SHARE = 0.6  # of the non-ASCII letters of a decoded text
MIN_COMMON_SYLLABLES = 0.95  # of the Hangul syllables of a CP949 text that are in KS X 1001


class UndetectableEncoding(ValueError):
    """The bytes are not text, or their encoding is not certain. `reason` is for the user, never file content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TextEncoding:
    codec: str   # the Python codec that reads the file
    label: str   # what is recorded with the processing result
    bom: int = 0  # bytes of the byte order mark the codec does not drop itself

    def decode(self, data: bytes) -> str:
        """The text of `data` (strict: bytes that do not decode are an error, never a replacement character)."""
        return data[self.bom:].decode(self.codec)


UTF8 = TextEncoding("utf-8", "UTF-8")
UTF8_BOM = TextEncoding("utf-8", "UTF-8 BOM", bom=3)
UTF16_LE = TextEncoding("utf-16-le", "UTF-16LE")
UTF16_BE = TextEncoding("utf-16-be", "UTF-16BE")
UTF16_LE_BOM = TextEncoding("utf-16-le", "UTF-16LE BOM", bom=2)
UTF16_BE_BOM = TextEncoding("utf-16-be", "UTF-16BE BOM", bom=2)
CP949 = TextEncoding("cp949", "CP949(EUC-KR)")

ACTION = "파일을 UTF-8로 저장해 다시 올려 주세요."


def _decode(data: bytes, codec: str, complete: bool, unit: int = 1) -> str | None:
    """The strict decoding of `data`, or None. A probe may end inside a character (`unit`: the bytes of the
    smallest one): a failure within its last bytes drops them."""
    try:
        return data.decode(codec)
    except UnicodeDecodeError as error:
        if complete or error.start < len(data) - max(3, 2 * unit):
            return None
        try:
            return data[:error.start].decode(codec)
        except UnicodeDecodeError:
            return None


def _is_text(text: str) -> bool:
    """No control characters (but the usual whitespace), no replacement character, no unassigned or private code
    point, no lone surrogate."""
    for char in text:
        category = unicodedata.category(char)
        if category in ("Cc", "Cs", "Co", "Cn") and char not in TEXT_CONTROLS:
            return False
        if char == "�":
            return False
    return True


def _hangul(char: str) -> bool:
    return "가" <= char <= "힣" or "ᄀ" <= char <= "ᇿ" or "㄰" <= char <= "㆏"


def _reads_as_korean_text(text: str) -> bool:
    """Whether a decoded text reads as text of this language: what is not ASCII is mostly Hangul among the letters,
    and every other character is a letter, a mark, a symbol, a punctuation or a digit of some script."""
    if not _is_text(text):
        return False
    letters = hangul = 0
    for char in text:
        if char.isascii():
            continue
        if _hangul(char):
            letters += 1
            hangul += 1
        elif unicodedata.category(char).startswith("L"):
            letters += 1
    return letters == 0 or hangul / letters >= MIN_HANGUL_SHARE


def _common_syllables(text: str) -> bool:
    """CP949 text of this language is almost all in the 2,350 syllables of KS X 1001 (EUC-KR); the rest of CP949
    holds rare syllables, which other double-byte encodings (Shift_JIS, GBK, Big5) decode into by accident."""
    syllables = [char for char in text if "\uac00" <= char <= "\ud7a3"]
    if not syllables:
        return True
    common = 0
    for char in syllables:
        encoded = char.encode("cp949")  # the 2,350 are the two bytes `B0A1`-`C8FE` (EUC-KR's own range)
        if len(encoded) == 2 and 0xB0 <= encoded[0] <= 0xC8:
            common += 1
    return common / len(syllables) >= MIN_COMMON_SYLLABLES


def _utf16_candidates(data: bytes, complete: bool) -> list[TextEncoding]:
    found = []
    for encoding in (UTF16_LE, UTF16_BE):
        text = _decode(data, encoding.codec, complete, unit=2)
        if text is not None and _reads_as_korean_text(text):
            found.append(encoding)
    return found


def detect_encoding(data: bytes, *, complete: bool = True) -> TextEncoding:
    """The encoding of `data`, or `UndetectableEncoding` (module doc). `complete`: `data` is the whole file."""
    if not data:
        raise UndetectableEncoding("빈 파일입니다.")
    if data.startswith(b"\xef\xbb\xbf"):
        return _checked(UTF8_BOM, data, complete)
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        raise UndetectableEncoding(f"UTF-32 텍스트는 읽지 않습니다. {ACTION}")
    if data.startswith(b"\xff\xfe"):
        return _checked(UTF16_LE_BOM, data, complete)
    if data.startswith(b"\xfe\xff"):
        return _checked(UTF16_BE_BOM, data, complete)
    if b"\x00" not in data:
        text = _decode(data, "utf-8", complete)
        if text is not None:  # valid UTF-8 is text as it always was: only the encodings guessed below need `_is_text`
            return UTF8
    candidates = _utf16_candidates(data, complete)
    if b"\x00" not in data:
        cp949 = _decode(data, "cp949", complete, unit=2)
        if cp949 is not None and _reads_as_korean_text(cp949) and _common_syllables(cp949):
            candidates.insert(0, CP949)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates and b"\x00" in data:
        raise UndetectableEncoding("텍스트 파일이 아닙니다.")
    reason = ("텍스트 인코딩을 확인할 수 없습니다." if not candidates
              else "텍스트 인코딩을 하나로 정할 수 없습니다.")
    raise UndetectableEncoding(f"{reason} {ACTION}")


def _checked(encoding: TextEncoding, data: bytes, complete: bool) -> TextEncoding:
    """A byte order mark names the encoding; the bytes under it must still decode under it."""
    text = _decode(data[encoding.bom:], encoding.codec, complete, unit=2 if "16" in encoding.codec else 1)
    if text is None:
        raise UndetectableEncoding(f"파일의 내용이 {encoding.label} 텍스트가 아닙니다. {ACTION}")
    return encoding


def read_text(data: bytes) -> tuple[str, TextEncoding]:
    """The text of a whole file and the encoding it was read with (`UndetectableEncoding` when it cannot be read
    whole: a part of the file that does not decode under the detected encoding is not replaced by anything)."""
    encoding = detect_encoding(data, complete=True)
    try:
        return encoding.decode(data), encoding
    except UnicodeDecodeError as error:
        raise UndetectableEncoding(f"파일의 일부를 {encoding.label} 텍스트로 읽을 수 없습니다. {ACTION}") from error
