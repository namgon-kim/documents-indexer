"""An OpenAI-compatible vision model as an image OCR (`ocr` model type, contract 1.10): the text of one image through
`/chat/completions` with the image as a data URL.

What it reads is a model's transcription, not a recognizer's: it has no boxes (the text is the image's, shown where the
image is, `layout._placed`), and an answer cut short (`finish_reason = length`) is not a reading of the image
(`ParseResult.incomplete`: the unit is read again or recorded as failed, never kept half read). The instruction is the
model's `prompt` setting; the default asks for the text only, nothing added, nothing when there is none.
"""
import base64

import httpx

from indexer.contracts import IndexerError
from indexer.parsing.contracts import (
    ParseRequest,
    ParseResult,
    call_timeout,
    sync_status_error,
    sync_transport_error,
)

IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
DEFAULT_PROMPT = ("Transcribe all the text in this image exactly as written, in reading order, keeping line breaks. "
                  "Answer with the text only: no explanation, no description of the image, no quotation marks. "
                  "If the image has no text, answer with nothing.")


class OpenAIVisionOcrReader:
    def __init__(self, base_url: str, api_key: str, model: str, settings: dict, client: httpx.Client):
        self.base_url, self.api_key, self.model, self.settings, self.client = base_url.rstrip("/"), api_key, model, \
            settings, client
        self.sync_timeout = float(settings.get("sync_timeout", 900))
        self.image_timeout_seconds = self.sync_timeout

    def _body(self, request: ParseRequest) -> dict:
        data = base64.b64encode(request.path.read_bytes()).decode()
        body = {"model": self.model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": str(self.settings.get("prompt") or DEFAULT_PROMPT)},
            {"type": "image_url", "image_url": {"url": f"data:{IMAGE_TYPES[request.format.lower()]};base64,{data}"}}]}]}
        for key in ("temperature", "reasoning_effort"):  # sent only when set: models differ in what they accept
            if self.settings.get(key) not in (None, ""):
                body[key] = self.settings[key]
        if isinstance(self.settings.get("max_output_tokens"), int):
            body["max_tokens"] = self.settings["max_output_tokens"]
        return body

    def parse(self, request: ParseRequest) -> ParseResult:
        if request.format.lower() not in IMAGE_TYPES:
            raise IndexerError("PARSER_INPUT_UNSUPPORTED", "이미지 OCR은 PNG·JPEG 이미지만 읽습니다.", 422)
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            response = self.client.post(self.base_url + "/chat/completions", headers=headers, json=self._body(request),
                                        timeout=call_timeout(request.timeout_seconds, self.sync_timeout))
            response.raise_for_status()
        except httpx.TransportError as error:
            raise sync_transport_error(error) from error
        except httpx.HTTPStatusError as error:
            raise sync_status_error(error) from error
        except httpx.HTTPError as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답을 확인할 수 없습니다.", 503) from error
        try:
            result = response.json()
            choice = result["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답 형식을 확인할 수 없습니다.", 502) from error
        if isinstance(content, list):  # content parts
            content = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise IndexerError("PARSE_RESPONSE_INVALID", "OCR 응답 형식을 확인할 수 없습니다.", 502)
        text = content.strip()
        elements = [{"category": "paragraph", "page": 1, "content": {"text": text, "html": ""}}] if text else []
        return ParseResult(provider="openai_compatible", elements=elements, raw=result,
                           incomplete=choice.get("finish_reason") == "length")
