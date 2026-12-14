"""The character encoding of a text file (TXT, Markdown, CSV, TSV), told from the bytes of the whole file.

The supported encodings are UTF-8 (with or without a byte order mark), UTF-16 (LE and BE) and CP949, the Windows code
page that holds all of EUC-KR. The source file is never changed: the encoding is only how its bytes are read, and
it is recorded with the processing result together with what it was told by (`TextEncoding.basis`).

Facts and guesses are kept apart. Only facts about the bytes decide; no statistics about the language of the text:

| basis | the fact | certainty |
|---|---|---|
| `signature` | a byte order mark names the encoding, and the bytes decode under it | certain |
| `ascii` | every byte is ASCII: the same text in every supported encoding | certain (nothing to decide) |
| `valid_utf8` | non-ASCII bytes that form valid UTF-8 throughout | strong: other encodings' text almost never is |
| `nul_pattern` | NUL bytes at only even or only odd places (an ASCII character in UTF-16), decoding under it | strong: the other encodings have no NUL |
| `ks_x_1001` | not UTF-8; the whole file decodes as EUC-KR, every two-byte character in the KS X 1001 code area | the only supported encoding it can be |
| `cp949_extension` | not UTF-8; it decodes as CP949 only, using the extension area (syllables KS X 1001 lacks, such as 똠) | the only supported one, but other double-byte encodings (Shift_JIS, GBK) use the same bytes: **inferred** |

A file that decodes under none of them, or whose NUL bytes fit no pattern, is refused (`UndetectableEncoding`, with what
to do): a text decoded under the wrong encoding would be stored as garbled letters. BOM-less UTF-16 without any
ASCII character in it (no NUL byte) cannot be told from CP949 and is read as CP949 if it decodes as that, else refused.

The whole file is checked — as a stream, in chunks, so a large file is never held — because a file that starts as
ASCII can hold its first Hangul after any number of bytes: an encoding told from a probe is a guess about the rest.
"""
import codecs
from dataclasses import dataclass
from pathlib import Path

CHUNK_BYTES = 1024 * 1024
SIGNATURE, ASCII, VALID_UTF8, NUL_PATTERN, KS_X_1001, CP949_EXTENSION = (
    "signature", "ascii", "valid_utf8", "nul_pattern", "ks_x_1001", "cp949_extension")
INFERRED = frozenset({CP949_EXTENSION})  # the bytes do not exclude an encoding the system does not support


class UndetectableEncoding(ValueError):
    """The bytes are not text, or no supported encoding reads all of them. `reason` is for the user, never content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TextEncoding:
    codec: str   # the Python codec that reads the file
    label: str   # what is recorded with the processing result
    basis: str   # what told it (module doc)
    bom: int = 0  # bytes of the byte order mark the codec does not drop itself

    @property
    def inferred(self) -> bool:
        return self.basis in INFERRED

    def decode(self, data: bytes) -> str:
        """The text of `data` (strict: bytes that do not decode are an error, never a replacement character)."""
        return data[self.bom:].decode(self.codec)


ACTION = "파일을 UTF-8로 저장해 다시 올려 주세요."
_NOT_TEXT = "텍스트 파일이 아닙니다."
_DECODERS = ("utf-8", "cp949", "euc-kr", "utf-16-le", "utf-16-be")


class EncodingProbe:
    """The facts about the bytes of one file, collected as its chunks come: which supported encodings still decode
    all of it so far, whether it is ASCII, where its NUL bytes lie. `finish` decides from the facts alone."""

    def __init__(self):
        self._decoders = {name: codecs.getincrementaldecoder(name)("strict") for name in _DECODERS}
        self._alive = dict.fromkeys(_DECODERS, True)
        self._head = b""
        self._offset = 0
        self._ascii = True
        self._nul = [0, 0]  # NUL bytes at even and at odd offsets

    def feed(self, chunk: bytes) -> None:
        if len(self._head) < 4:
            self._head += chunk[:4 - len(self._head)]
        self._ascii = self._ascii and chunk.isascii()
        if b"\x00" in chunk:
            for parity in (0, 1):
                self._nul[parity] += chunk[(parity - self._offset) % 2::2].count(0)
        self._offset += len(chunk)
        for name, decoder in self._decoders.items():
            if self._alive[name]:
                try:
                    decoder.decode(chunk)
                except UnicodeDecodeError:
                    self._alive[name] = False

    def _close(self) -> None:
        for name, decoder in self._decoders.items():
            if self._alive[name]:
                try:
                    decoder.decode(b"", final=True)  # a character cut at the end of the file is an error
                except UnicodeDecodeError:
                    self._alive[name] = False

    def finish(self) -> TextEncoding:
        if self._offset == 0:
            raise UndetectableEncoding("빈 파일입니다.")
        self._close()
        alive, head = self._alive, self._head
        if head.startswith(b"\xef\xbb\xbf"):
            return self._named(alive["utf-8"], TextEncoding("utf-8", "UTF-8 BOM", SIGNATURE, bom=3), "UTF-8")
        if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            raise UndetectableEncoding(f"UTF-32 텍스트는 읽지 않습니다. {ACTION}")
        if head.startswith(b"\xff\xfe"):
            return self._named(alive["utf-16-le"], TextEncoding("utf-16-le", "UTF-16LE BOM", SIGNATURE, bom=2),
                               "UTF-16LE")
        if head.startswith(b"\xfe\xff"):
            return self._named(alive["utf-16-be"], TextEncoding("utf-16-be", "UTF-16BE BOM", SIGNATURE, bom=2),
                               "UTF-16BE")
        even, odd = self._nul
        if even or odd:
            if even and odd:
                raise UndetectableEncoding(_NOT_TEXT)  # NUL bytes at both places: no text encoding has them so
            little = bool(odd)  # an ASCII character is `a 00` in little-endian and `00 a` in big-endian
            name, label = ("utf-16-le", "UTF-16LE") if little else ("utf-16-be", "UTF-16BE")
            return self._named(alive[name], TextEncoding(name, label, NUL_PATTERN), label)
        if self._ascii:
            return TextEncoding("utf-8", "UTF-8", ASCII)
        if alive["utf-8"]:
            return TextEncoding("utf-8", "UTF-8", VALID_UTF8)
        if alive["cp949"]:
            return TextEncoding("cp949", "CP949(EUC-KR)", KS_X_1001 if alive["euc-kr"] else CP949_EXTENSION)
        raise UndetectableEncoding(f"UTF-8, UTF-16, CP949 어느 인코딩으로도 파일 전체를 읽을 수 없습니다. {ACTION}")

    @staticmethod
    def _named(decodes: bool, encoding: TextEncoding, name: str) -> TextEncoding:
        """An encoding the bytes name (a mark, a NUL pattern) must still decode all of the file."""
        if not decodes:
            raise UndetectableEncoding(f"파일의 내용이 {name} 텍스트가 아닙니다. {ACTION}")
        return encoding


def detect_bytes(data: bytes) -> TextEncoding:
    probe = EncodingProbe()
    probe.feed(data)
    return probe.finish()


def detect_file(path: Path) -> TextEncoding:
    """The encoding of a whole file, read as a stream."""
    probe = EncodingProbe()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            probe.feed(chunk)
    return probe.finish()


def read_text(data: bytes) -> tuple[str, TextEncoding]:
    """The text of a whole file and the encoding it was read with."""
    encoding = detect_bytes(data)
    return encoding.decode(data), encoding
