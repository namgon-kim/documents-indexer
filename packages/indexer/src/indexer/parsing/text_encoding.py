"""The character encoding of a text file (TXT, Markdown, CSV, TSV), told from the whole file — and kept apart from
how sure that is.

Two different questions are answered by two different layers:

**Facts about the bytes** (`EncodingProbe`, a stream over the whole file, nothing held but a sample): whether the
file starts with a byte order mark, whether every byte is ASCII, whether it holds NUL bytes, and which supported
encodings decode *all* of it (strictly, so a character cut at the end counts). A file that starts as ASCII can hold
its first Hangul after any number of bytes: an encoding told from a probe of the start is a guess about the rest.

**Detection** (a verified library, `charset-normalizer`, run on a sample taken where the text stops being ASCII):
which encodings the text could be and how clean each reading is. A detection is evidence, never a fact. It is used
only when it is unambiguous, and the facts must agree with it.

What decides, and how sure:

| basis | what decided | certainty |
|---|---|---|
| `declared` | the encoding was named by the uploader or the operator, and the whole file decodes under it | the person's statement, applied as it is: not a finding about the bytes |
| `signature` | a byte order mark names it, and the whole file decodes under it | certain |
| `ascii` | every byte is ASCII and there is no NUL: the same text in every supported encoding | certain (nothing to decide) |
| `valid_utf8` | non-ASCII bytes that form valid UTF-8 throughout (other encodings' text almost never is) | strong fact |
| `ks_x_1001` | not UTF-8; the detector finds exactly one clean reading, CP949, **and** the whole file decodes as EUC-KR: every two-byte character in the KS X 1001 code area, which Shift_JIS, GBK and Big5 text does not stay inside | **detection**, corroborated by the bytes: recorded as such |

A declaration and a byte order mark that name different encodings, or a declared encoding the file does not decode
under, are errors: the file contradicts the person, and it is not read as something else.

Everything else is not decided, and is not guessed: several encodings read the text equally cleanly (short Korean text
in CP949 is also clean Big5, GBK, CP949...), the one that reads it is not supported here (GBK, Shift_JIS), the
detector's one reading is a CP949 that needs the extension area (Shift_JIS text also decodes there: `業務報告書` reads as
`떾뼮뺪뜍룕`) or a UTF-16 without a mark (its byte order is not a fact of the bytes), or the supported one does not
decode all of the file. A detector's score (`chaos == 0`, one candidate) is evidence, not proof: it is accepted only
where the bytes themselves corroborate it. The text is then *not read* (`UndetectableEncoding`, naming the candidates
and the action): a text decoded under the wrong encoding would be stored as garbled letters, which is worse than no
document. BOM-less UTF-16 is never accepted on a detection (a Hangul syllable such as 가 is `00 AC`: NUL bytes do not
tell the byte order, and the detector can be wrong): it needs a declaration.

Accuracy of the detection and the handling of its uncertainty are different problems: a better detector narrows
the cases that are not decided, and only a declaration (or a conversion of the file) decides the rest.
"""
import codecs
from dataclasses import dataclass
from pathlib import Path

from charset_normalizer import from_bytes

CHUNK_BYTES = 1024 * 1024
SAMPLE_BYTES = 1024 * 1024  # of the text, from where it stops being ASCII, given to the detector
DECLARED, SIGNATURE, ASCII, VALID_UTF8, KS_X_1001 = "declared", "signature", "ascii", "valid_utf8", "ks_x_1001"

# the encodings read here: Python codec → what is recorded
SUPPORTED = {"utf-8": "UTF-8", "cp949": "CP949(EUC-KR)", "utf-16-le": "UTF-16LE", "utf-16-be": "UTF-16BE"}
_ALIASES = {"utf8": "utf-8", "utf-8": "utf-8", "utf-8-sig": "utf-8", "cp949": "cp949", "euc-kr": "cp949",
            "euckr": "cp949", "ms949": "cp949", "uhc": "cp949", "utf-16le": "utf-16-le", "utf-16-le": "utf-16-le",
            "utf-16be": "utf-16-be", "utf-16-be": "utf-16-be"}
_LIBRARY = {"utf_8": "utf-8", "cp949": "cp949", "euc_kr": "cp949", "utf_16_le": "utf-16-le",
            "utf_16_be": "utf-16-be"}  # the library's names of what is supported here


class UndetectableEncoding(ValueError):
    """The encoding is not decided, or no supported one reads all of the bytes. `reason` is for the user, never
    content; `candidates` are the encodings that could be it (the library's names)."""

    def __init__(self, reason: str, candidates: tuple[str, ...] = ()):
        super().__init__(reason)
        self.reason, self.candidates = reason, candidates


@dataclass(frozen=True)
class TextEncoding:
    codec: str   # the Python codec that reads the file
    label: str   # what is recorded with the processing result
    basis: str   # what decided it (module doc)
    bom: int = 0  # bytes of the byte order mark the codec does not drop itself

    @property
    def detected(self) -> bool:
        """A finding of the detector, corroborated by the bytes: not a plain fact and not a declaration."""
        return self.basis == KS_X_1001

    def decode(self, data: bytes) -> str:
        """The text of `data` (strict: bytes that do not decode are an error, never a replacement character)."""
        return data[self.bom:].decode(self.codec)


ACTION = "파일을 UTF-8로 저장해 다시 올려 주세요."
_BOMS = {"utf-8": b"\xef\xbb\xbf", "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}


def normalize_name(name: str) -> str:
    """The Python codec of a supported encoding named by a person (`EUC-KR`, `utf8`, `UTF-16LE`...)."""
    codec = _ALIASES.get(name.strip().lower().replace("_", "-").replace(" ", ""))
    if codec is None:
        raise UndetectableEncoding(f"지원하지 않는 인코딩입니다: {name!r}. UTF-8, UTF-16, CP949(EUC-KR) 중에서 고르세요.")
    return codec


class EncodingProbe:
    """The facts about the bytes of one file, collected as its chunks come (module doc)."""

    def __init__(self):
        names = (*SUPPORTED, "euc-kr")  # EUC-KR: CP949 within the KS X 1001 code area, a corroboration of it
        self._decoders = {name: codecs.getincrementaldecoder(name)("strict") for name in names}
        self._alive = dict.fromkeys(names, True)
        self._head = b""
        self._offset = 0
        self._ascii = True
        self._nul = False
        self._sample = bytearray()
        self._sampling = False

    def feed(self, chunk: bytes) -> None:
        if len(self._head) < 4:
            self._head += chunk[:4 - len(self._head)]
        plain = chunk.isascii()
        has_nul = b"\x00" in chunk
        self._ascii = self._ascii and plain
        self._nul = self._nul or has_nul
        if not self._sampling and (not plain or has_nul):
            self._sampling = True
            first = next(index for index, byte in enumerate(chunk) if byte > 127 or byte == 0)
            start = chunk.rfind(b"\n", 0, first) + 1
            if has_nul:  # UTF-16 units start at an even place of the file
                start = max(0, first - (self._offset + first) % 2)
            self._sample += chunk[start:start + SAMPLE_BYTES]
        elif self._sampling and len(self._sample) < SAMPLE_BYTES:
            self._sample += chunk[:SAMPLE_BYTES - len(self._sample)]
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

    def finish(self, declared: str | None = None) -> TextEncoding:
        """The encoding, with what decided it; `declared`: an encoding named by a person."""
        if self._offset == 0:
            raise UndetectableEncoding("빈 파일입니다.")
        self._close()
        if declared is not None:
            return self._declared(normalize_name(declared))
        head = self._head
        if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            raise UndetectableEncoding(f"UTF-32 텍스트는 읽지 않습니다. {ACTION}")
        for codec, mark in _BOMS.items():
            if head.startswith(mark):
                return self._named(codec, SIGNATURE, "파일의 내용이 표시된 인코딩의 텍스트가 아닙니다.", len(mark))
        if not self._nul:
            if self._ascii:
                return TextEncoding("utf-8", SUPPORTED["utf-8"], ASCII)
            if self._alive["utf-8"]:
                return TextEncoding("utf-8", SUPPORTED["utf-8"], VALID_UTF8)
        return self._detected()

    @property
    def _euc_kr(self) -> bool:
        return self._alive["euc-kr"]

    def _named(self, codec: str, basis: str, why: str, bom: int = 0) -> TextEncoding:
        if not self._alive[codec]:
            raise UndetectableEncoding(f"{why} {ACTION}")
        return TextEncoding(codec, SUPPORTED[codec], basis, bom)

    def _declared(self, codec: str) -> TextEncoding:
        """The person's statement is applied as it is — unless the file contradicts it."""
        head = self._head
        if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            raise UndetectableEncoding("파일이 UTF-32 BOM으로 시작해 지정한 인코딩과 맞지 않습니다.")
        for other, mark in _BOMS.items():
            if head.startswith(mark) and other != codec:
                raise UndetectableEncoding(f"파일의 BOM({SUPPORTED[other]})이 지정한 인코딩({SUPPORTED[codec]})과 다릅니다.")
        mark = _BOMS.get(codec, b"")
        bom = len(mark) if mark and head.startswith(mark) else 0
        return self._named(codec, DECLARED, f"지정한 인코딩({SUPPORTED[codec]})으로 파일 전체를 읽을 수 없습니다.", bom)

    def _detected(self) -> TextEncoding:
        found = from_bytes(bytes(self._sample)) if self._sample else []
        clean = [match.encoding for match in found if match.chaos == 0]
        if len(clean) != 1:
            names = tuple(clean or [match.encoding for match in found])
            what = ("여러 인코딩이 똑같이 읽혀 하나로 정할 수 없습니다" if clean else
                    "읽히는 인코딩을 찾지 못했습니다")
            raise UndetectableEncoding(f"{what}{f' (후보: {', '.join(names)})' if names else ''}. {ACTION}", names)
        codec = _LIBRARY.get(clean[0])
        if codec is None:
            raise UndetectableEncoding(f"{clean[0]} 인코딩으로 보이지만 지원하지 않습니다. {ACTION}", (clean[0],))
        if codec != "cp949":  # UTF-16 without a mark: its byte order is not a fact of the bytes (module doc)
            raise UndetectableEncoding(f"{SUPPORTED[codec]}로 보이지만 BOM이 없어 확정할 수 없습니다. 인코딩을 지정하거나 {ACTION}",
                                       (clean[0],))
        if not self._euc_kr:  # CP949 needs its extension area: other double-byte encodings decode there too
            raise UndetectableEncoding(f"CP949로 보이지만 KS X 1001 밖의 글자가 있어 Shift_JIS 같은 다른 인코딩과 구분할 수 없습니다. "
                                       f"인코딩을 지정하거나 {ACTION}", (clean[0],))
        return self._named(codec, KS_X_1001, "CP949로 보이지만 파일 전체가 그 인코딩으로 읽히지 않습니다.")


def detect_bytes(data: bytes, declared: str | None = None) -> TextEncoding:
    probe = EncodingProbe()
    probe.feed(data)
    return probe.finish(declared)


def detect_file(path: Path, declared: str | None = None) -> TextEncoding:
    """The encoding of a whole file, read as a stream."""
    probe = EncodingProbe()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            probe.feed(chunk)
    return probe.finish(declared)


def read_text(data: bytes, declared: str | None = None) -> tuple[str, TextEncoding]:
    """The text of a whole file and the encoding it was read with."""
    encoding = detect_bytes(data, declared)
    return encoding.decode(data), encoding
