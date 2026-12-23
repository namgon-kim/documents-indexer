"""Upstage OCR API (`model = ocr` of `/document-digitization`): the text of one image, as elements whose boxes are
relative to the image.

This reads an image, not a page of a document: the page reading is `UpstageParser` (Document Parse). The two are
registered as different model types over one connection (`ocr` and `document_parser`) and never stand in for each other.

Answer (documented response of the API): `pages[]`, each with its `width` and `height` in pixels, its `text` and its
`words[]` (`text`, `boundingBox.vertices` in pixels). An image has one page. The words are the evidence of where text
is, so the element's box is the box around them (relative to the page size); the page `text` is its text. An answer
that is not that shape is `PARSE_RESPONSE_INVALID`; a readable image without text is an empty reading, not an error.
"""
import httpx

from indexer.contracts import IndexerError
from indexer.parsing.contracts import (
    ParserConfig,
    ParseRequest,
    ParseResult,
    call_timeout,
    send_cleared,
    sync_status_error,
    sync_transport_error,
)

IMAGE_FORMATS = {"png", "jpg", "jpeg"}


class UpstageOcrReader:
    """One synchronous request per image."""

    def __init__(self, config: ParserConfig, client: httpx.Client):
        self.config, self.client = config, client
        self.image_timeout_seconds = float(config.sync_timeout)

    def parse(self, request: ParseRequest) -> ParseResult:
        if not self.config.api_key:
            raise ValueError("OCR API 인증 정보를 설정해 주세요")
        if request.format.lower() not in IMAGE_FORMATS:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "OCR API는 PNG·JPEG 이미지만 읽습니다.", 422)
        try:
            with request.path.open("rb") as stream:
                response = send_cleared(
                    self.client, request.before_send, "POST", self.config.base_url + "/document-digitization",
                    headers={"Authorization": f"Bearer {self.config.api_key}"}, data={"model": self.config.model},
                    files={"document": (request.path.name, stream)},
                    timeout=call_timeout(request.timeout_seconds, self.config.sync_timeout))
            response.raise_for_status()
        except httpx.TransportError as error:
            raise sync_transport_error(error) from error
        except httpx.HTTPStatusError as error:
            raise sync_status_error(error) from error
        except httpx.HTTPError as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답을 확인할 수 없습니다.", 503) from error
        try:
            result = response.json()
        except ValueError as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답 형식을 확인할 수 없습니다.", 502) from error
        return ParseResult(provider="upstage", elements=self._elements(result), raw=result, text_only=True)

    @staticmethod
    def _invalid() -> IndexerError:
        return IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답에 이미지의 글자 정보가 없습니다.", 502)

    @classmethod
    def _elements(cls, result) -> list[dict]:
        pages = result.get("pages") if isinstance(result, dict) else None
        if not isinstance(pages, list) or len(pages) != 1 or not isinstance(pages[0], dict):
            raise cls._invalid()
        page = pages[0]
        width, height, text, words = page.get("width"), page.get("height"), page.get("text"), page.get("words")
        if (not isinstance(width, (int, float)) or not isinstance(height, (int, float)) or width <= 0 or height <= 0
                or not isinstance(text, str) or not isinstance(words, list)):
            raise cls._invalid()
        if not text.strip():
            return []
        points = []
        for word in words:
            vertices = ((word or {}).get("boundingBox") or {}).get("vertices") if isinstance(word, dict) else None
            if not isinstance(vertices, list) or not vertices:
                raise cls._invalid()
            for vertex in vertices:
                if (not isinstance(vertex, dict) or not isinstance(vertex.get("x"), (int, float))
                        or not isinstance(vertex.get("y"), (int, float))):
                    raise cls._invalid()
                points.append((vertex["x"] / width, vertex["y"] / height))
        element = {"category": "paragraph", "page": 1, "content": {"text": text.strip(), "html": ""}}
        if points:  # no word, no place: the text is the image's, shown where the image is
            x0, x1 = max(0.0, min(p[0] for p in points)), min(1.0, max(p[0] for p in points))
            y0, y1 = max(0.0, min(p[1] for p in points)), min(1.0, max(p[1] for p in points))
            element["coordinates"] = [{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]
        return [element]
