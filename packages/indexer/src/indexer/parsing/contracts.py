from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from indexer.contracts import IndexerError, status_cause

CONNECT_SECONDS = 10.0
# Pages one synchronous parser request may hold: Upstage's synchronous limit (PaddleOCR-VL has none). A longer PDF
# goes to Upstage's asynchronous API, whose request id the layout route does not keep.
SYNC_PAGE_LIMIT = 100


@dataclass(frozen=True)
class ParserConfig:
    provider: str
    base_url: str
    api_key: str = field(repr=False)
    model: str = ""
    mode: str = ""
    options: dict[str, str] = field(default_factory=dict)
    sync_timeout: int = 900
    # Named parser connection the credential came from (`parser_profiles`; "environment" for the server's own
    # settings). Not secret; stored in job snapshots so reprocessing resolves the same credential.
    profile_id: str | None = None


def _cleared() -> None:
    """A caller with nothing to decide before a request goes out."""


@dataclass(frozen=True)
class ParseRequest:
    path: Path
    format: str
    ocr: str = "auto"
    dpi: int | None = None
    page_count: int | None = None
    checkpoint: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    persist: Callable[[str, dict], None] | None = field(default=None, repr=False, compare=False)
    progress: Callable[[int, int | None], None] | None = field(default=None, repr=False, compare=False)
    timeout_seconds: float | None = None
    # A parser runs this before each request it sends, after the request's body is made (`send_cleared`): the caller
    # records the request as sent then, and raises when it must not go out.
    before_send: Callable[[], None] = field(default=_cleared, repr=False, compare=False)


@dataclass(frozen=True)
class ParseResult:
    """Parser elements may include source_location: {kind: xlsx_cell, sheet, cell}
    or {kind: pptx_slide, slide}. Such locations are provider claims, not verified mappings.
    """
    provider: str
    elements: list[dict[str, Any]]
    raw: dict[str, Any]
    failed: set[int] = field(default_factory=set)
    unavailable: set[int] = field(default_factory=set)
    incomplete: bool = False
    terminal_unavailable: set[int] = field(default_factory=set)
    # The reader returns text alone and recognizes no layout (an OCR API): a table on what it read stays unseen.
    text_only: bool = False


class Parser(Protocol):
    def parse(self, request: ParseRequest) -> ParseResult: ...


def send_cleared(client: httpx.Client, before_send: Callable[[], None], method: str, url: Any, *,
                 follow_redirects: Any = httpx.USE_CLIENT_DEFAULT, **request: Any) -> httpx.Response:
    """`client.request` with `before_send` between making the request and sending it: the whole body is made first
    (a JSON body is encoded as the request is built, the files of a multipart one are read here), so what is left after
    `before_send` is the transmission. Every parser sends through this."""
    built = client.build_request(method, url, **request)
    built.read()
    before_send()
    return client.send(built, follow_redirects=follow_redirects)


def call_timeout(requested: float | None, limit: float) -> httpx.Timeout:
    """The timeouts of one parser call: reading waits the request's time, never longer than the parser's own setting
    (`limit`); connecting waits at most `CONNECT_SECONDS`, so an unreachable parser is told apart from a slow one."""
    seconds = min(requested, limit) if requested else limit
    return httpx.Timeout(seconds, connect=min(CONNECT_SECONDS, seconds))


def sync_status_error(error: httpx.HTTPStatusError) -> IndexerError:
    """A parser call the parser answered with an HTTP error status, by its cause (`contracts.status_cause`), with what
    to check: `PARSER_HTTP_ERROR` (transient, may be sent again), `PARSER_REQUEST_REJECTED` (this input or a parameter
    sent with it) or `MODEL_UNAVAILABLE` (the registered connection or model: the parser cannot be used)."""
    code = error.response.status_code
    advice = ("모델 API 인증 정보를 확인해 주세요." if code in {401, 403} else
              "모델 API 주소와 요청 경로를 확인해 주세요." if code == 404 or 300 <= code < 400 else
              "문서가 모델 API 또는 프록시의 크기 제한을 초과했는지 확인해 주세요." if code == 413 else
              "모델 API 요청 한도에 도달했습니다. 잠시 후 다시 확인해 주세요." if code == 429 else
              "모델 API 또는 프록시의 오류를 확인해 주세요." if code >= 500 else
              "문서 형식과 모델 설정을 확인해 주세요.")
    message = f"문서 읽기 요청에 오류가 발생했습니다 (HTTP {code}). {advice}"
    cause = status_cause(code)
    if cause == "transient":
        return IndexerError("PARSER_HTTP_ERROR", message, 502)
    return IndexerError("PARSER_REQUEST_REJECTED" if cause == "request" else "MODEL_UNAVAILABLE", message, 422)


# Transport failures before the request left this process: nothing reached the parser.
_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError, httpx.UnsupportedProtocol)


def sync_transport_error(error: httpx.TransportError) -> IndexerError:
    """A synchronous parser call that failed in transport, by whether its request reached the parser:
    - not sent (connecting, a pooled connection, the proxy): `PARSER_CONNECTION_FAILED`, it may be sent again;
    - sent and not answered in time: `PARSER_SYNC_TIMEOUT`;
    - sent and the connection broke: `REMOTE_SUBMISSION_UNKNOWN`.
    The last two may still run at the parser: sending them again can run (and bill) the request twice."""
    if isinstance(error, _UNSENT):
        return IndexerError("PARSER_CONNECTION_FAILED", "모델 API에 연결하지 못해 요청을 보내지 않았습니다. 모델 API 주소와 서버 상태를 "
                            "확인해 주세요.", 503)
    if isinstance(error, httpx.TimeoutException):
        return IndexerError("PARSER_SYNC_TIMEOUT", "모델 API 응답 시간이 초과되었습니다. 접수 여부를 확인할 수 없으며 다시 요청하면 "
                            "비용이 중복될 수 있습니다.", 503)
    return IndexerError("REMOTE_SUBMISSION_UNKNOWN", "요청을 보낸 뒤 연결이 끊겨 접수 여부를 확인할 수 없습니다. 다시 요청하면 "
                        "비용이 중복될 수 있습니다.", 503)
