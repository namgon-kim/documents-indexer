"""An OpenAI-compatible vision model (`vlm` model type, contract 1.10) as the two parsers it can be: the image parser
(one image's text) and the whole-document parser (a page's elements), both through `/chat/completions` with the
image as a data URL. The model is the same; what it is asked and how its answer is read differ by task.

A vision model's answer is a transcription, not a recognizer's output: it has no boxes (an image's text is shown where
the image is, a page's elements are placed on the whole page), and an answer cut short (`finish_reason = length`) is not
a reading (the unit is read again or recorded as failed, never kept half read). What a page answer is, is fixed by the
contract (1.10 `vlm`): JSON `{"elements": [{"category", "text", "html"?, "level"?}]}`; anything else is a page that was
not read, never text guessed from it.
"""
import base64
import io
import json
import math
import re
import time
from collections.abc import Callable

import httpx

from indexer.contracts import IndexerError
from indexer.parsing.contracts import (
    ParseRequest,
    ParseResult,
    call_timeout,
    send_cleared,
    sync_status_error,
    sync_transport_error,
)
from indexer.parsing.pdfium import PDFIUM_LOCK

IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
# One short sentence on purpose: a prompt that fixes the reading order, boxes or how lines are joined made a reasoning
# model spend ~8,600 reasoning tokens resolving rules that contradict each other on a diagram; this one took 35. The
# order of the text is not the point (the text is read to be found), so none is asked for.
DEFAULT_OCR_PROMPT = ("Transcribe the text that appears in this image. Output only the text, nothing else. "
                      "If there is no text, output nothing.")
DEFAULT_LAYOUT_PROMPT = (
    "You read one page of a document. Answer with JSON only, no other text: "
    '{"elements": [{"category": "...", "text": "...", "html": "...", "level": 1}]} listing what the page holds in '
    "reading order. category is one of heading, paragraph, list, table, figure, caption, footnote, header, footer. "
    "text is the text exactly as written (for a figure: its text, or empty). A table also needs html: one <table> with "
    "the rows, header cells as <th>, merged cells with rowspan/colspan. A heading may have level 1-6. "
    "Do not describe images and do not add anything that is not on the page.")
CATEGORIES = {"heading", "paragraph", "list", "table", "figure", "caption", "footnote", "header", "footer"}
DEFAULT_DPI = 150
MAX_PAGES = 100
MAX_PIXELS = 25_000_000  # of one rendered page: a crafted page size cannot take the worker's memory
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # of one page picture sent (base64 grows it by a third)


class _Vision:
    """One chat completion with an image; the settings of the model decide what is sent."""

    def __init__(self, base_url: str, api_key: str, model: str, settings: dict, client: httpx.Client):
        self.base_url, self.api_key, self.model, self.settings, self.client = base_url.rstrip("/"), api_key, model, \
            settings, client
        self.sync_timeout = float(settings.get("sync_timeout", 900))
        self.image_timeout_seconds = self.sync_timeout

    def ask(self, prompt: str, image: bytes, image_type: str, timeout: float | None,
            before_send: Callable[[], None]) -> tuple[str, bool]:
        """(the answer's text, whether it was cut short)."""
        body = {"model": self.model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{image_type};base64,{base64.b64encode(image).decode()}"}}]}]}
        for key in ("temperature", "reasoning_effort"):  # sent only when set: models differ in what they accept
            if self.settings.get(key) not in (None, ""):
                body[key] = self.settings[key]
        if isinstance(self.settings.get("max_output_tokens"), int):
            body["max_tokens"] = self.settings["max_output_tokens"]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            response = send_cleared(self.client, before_send, "POST", self.base_url + "/chat/completions",
                                    headers=headers, json=body, timeout=call_timeout(timeout, self.sync_timeout))
            response.raise_for_status()
        except httpx.TransportError as error:
            raise sync_transport_error(error) from error
        except httpx.HTTPStatusError as error:
            raise sync_status_error(error) from error
        except httpx.HTTPError as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "비전 모델 응답을 확인할 수 없습니다.", 503) from error
        try:
            choice = response.json()["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "비전 모델 응답 형식을 확인할 수 없습니다.", 502) from error
        if isinstance(content, list):  # content parts
            content = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise IndexerError("PARSE_RESPONSE_INVALID", "비전 모델 응답 형식을 확인할 수 없습니다.", 502)
        # an answer cut short, or one the provider filtered or refused, is not a reading (never an empty one)
        refused = choice.get("finish_reason") == "content_filter" or bool(choice["message"].get("refusal"))
        return content, choice.get("finish_reason") == "length" or refused


class OpenAIVisionOcrReader(_Vision):
    """The image parser: the text of one image (`ocr_prompt`)."""

    def parse(self, request: ParseRequest) -> ParseResult:
        if request.format.lower() not in IMAGE_TYPES:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "이미지 분석은 PNG·JPEG 이미지만 읽습니다.", 422)
        text, cut = self.ask(str(self.settings.get("ocr_prompt") or DEFAULT_OCR_PROMPT), request.path.read_bytes(),
                             IMAGE_TYPES[request.format.lower()], request.timeout_seconds, request.before_send)
        text = text.strip()
        elements = [{"category": "paragraph", "page": 1, "content": {"text": text, "html": ""}}] if text else []
        return ParseResult(provider="openai_compatible", elements=elements, raw={}, incomplete=cut, text_only=True)


def page_elements(answer: str, page: int) -> list[dict] | None:
    """The elements a page answer holds, as parser elements; None when the answer is not the format of the contract."""
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", answer.strip())
    try:
        found = json.loads(text)
    except ValueError:
        return None
    items = found.get("elements") if isinstance(found, dict) else None
    if not isinstance(items, list):
        return None
    elements = []
    for item in items:
        if not isinstance(item, dict) or item.get("category") not in CATEGORIES or not isinstance(item.get("text", ""), str):
            return None
        category, body, html = item["category"], item.get("text", "").strip(), item.get("html", "")
        if not isinstance(html, str) or (category == "table" and not html.strip()):
            return None
        if category == "heading":
            level = item.get("level", 1)
            category = f"heading{level}" if type(level) is int and 1 <= level <= 6 else "heading1"
        if not body and not html.strip():
            continue
        elements.append({"category": category, "page": page, "content": {"text": body, "html": html}})
    return elements


class OpenAIVisionPageReader(_Vision):
    """The whole-document parser: each page of the PDF is rendered (`request.dpi`, else `DEFAULT_DPI`) and read on its
    own (`layout_prompt`). A page whose answer is cut short is left unconfirmed (read again); one whose answer is not the
    contract's format is a failed page. The elements have no boxes: a page's elements are on the whole page."""

    @staticmethod
    def _render(page, dpi: int) -> bytes:
        """A page as a PNG: at `dpi`, but never over `MAX_PIXELS` pixels or `MAX_IMAGE_BYTES` bytes (the resolution
        is lowered to fit, as a page that is too large to read at the asked resolution is still a page to read)."""
        from PIL import Image

        width, height = page.get_size()
        scale = min(dpi / 72, math.sqrt(MAX_PIXELS / max(width * height, 1)))
        while True:
            buffer = io.BytesIO()
            Image.Image.save(page.render(scale=scale).to_pil().convert("RGB"), buffer, format="PNG")
            if buffer.tell() <= MAX_IMAGE_BYTES or scale < 0.3:
                return buffer.getvalue()
            scale *= 0.7

    def parse(self, request: ParseRequest) -> ParseResult:
        import pypdfium2

        # the unit as a whole is bounded in time: a page at a time, each within what is left of it
        deadline = time.monotonic() + float(request.timeout_seconds or self.sync_timeout)

        def ask(image: bytes, image_type: str) -> tuple[str, bool]:
            left = deadline - time.monotonic()
            if left <= 0:
                raise IndexerError("PROVIDER_TIMEOUT", "문서 읽기가 정한 시간을 넘었습니다.", 503)
            return self.ask(str(self.settings.get("layout_prompt") or DEFAULT_LAYOUT_PROMPT), image, image_type, left,
                            request.before_send)

        if request.format.lower() in IMAGE_TYPES:  # an image file is the one page
            answer, cut = ask(request.path.read_bytes(), IMAGE_TYPES[request.format.lower()])
            found = None if cut else page_elements(answer, 1)
            return ParseResult(provider="openai_compatible", elements=found or [], raw={1: answer},
                               failed={1} if found is None and not cut else set(), unavailable={1} if cut else set())
        if request.format.lower() != "pdf":
            raise IndexerError("PARSER_FORMAT_UNSUPPORTED", "비전 모델을 쓰는 정밀 분석은 PDF와 이미지 파일을 읽습니다.", 415)
        try:
            with PDFIUM_LOCK:
                document = pypdfium2.PdfDocument(str(request.path))
                pages = len(document)
        except (pypdfium2.PdfiumError, OSError) as error:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "PDF를 열 수 없습니다.", 422) from error
        try:
            if not 1 <= pages <= MAX_PAGES:
                raise IndexerError("PARSER_PAGE_LIMIT", "한 번에 읽을 수 있는 쪽 수를 넘었습니다.", 413)
            elements, failed, unavailable, raw = [], set(), set(), {}
            for number in range(1, pages + 1):
                with PDFIUM_LOCK:  # the page is drawn under the lock, the model reads it outside
                    image = self._render(document[number - 1], request.dpi or DEFAULT_DPI)
                answer, cut = ask(image, "image/png")
                if cut:
                    unavailable.add(number)
                    continue
                found = page_elements(answer, number)
                if found is None:
                    failed.add(number)
                    continue
                elements += found
                raw[number] = answer
        finally:
            with PDFIUM_LOCK:
                document.close()
        return ParseResult(provider="openai_compatible", elements=elements, raw=raw, failed=failed,
                           unavailable=unavailable)
