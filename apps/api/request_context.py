"""Contract 10.1 `RequestContext` reception (plan F-05 내용 1). One FastAPI dependency for every endpoint.

Locations: JSON body `context` field, multipart `context` part (JSON text), and for body-less requests the
`X-Request-Context` header (Base64 of the JSON). The query string is never read and a `context` there is
rejected. Any other body type is treated as body-less, so the header carries the context.
The values are trusted as delivered by the front end (contract 10.1); this module only checks the form.

Trust boundary (plan D-01): in production a trusted front proxy sets the context in these locations and the
API is reachable only through it. For local development without such a proxy, `INDEXER_DEV_ACTOR` (a JSON
`RequestContext`) is injected into requests that carry no context at all. It is refused at start-up unless
`INDEXER_DEV_AUTH` is on, and applies only to loopback requests (`Auth.local`); a request that carries a
context always uses its own, so the browser never chooses a role.
"""
import base64
import binascii
import json
from typing import Annotated, Any

from fastapi import Depends, Request
from indexer.contract.common import RequestContext
from indexer.contract.errors import Error, http_status, make_error
from indexer.contracts import IndexerError
from pydantic import ValidationError
from starlette.datastructures import UploadFile

HEADER = "x-request-context"
FIELD = "context"
_QUERY_KEYS = frozenset({FIELD, HEADER})


class RequestContextError(IndexerError):
    """`IndexerError` carrying the contract `Error`, so the existing error handler renders it."""

    def __init__(self, error: Error):
        super().__init__(error.code, error.message, http_status(error), retryable=error.retryable)
        self.error = error


def _invalid(message: str) -> RequestContextError:
    # Messages never echo the received values (contract 1.8).
    return RequestContextError(make_error("INVALID_REQUEST", message))


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").partition(";")[0].strip().lower()


def _load_json(text: str | bytes) -> Any:
    try:
        return json.loads(text)
    except (ValueError, UnicodeDecodeError) as error:
        raise _invalid("요청 문맥(context)이 올바른 JSON이 아닙니다.") from error


async def _body_context(request: Request) -> tuple[bool, Any]:
    """(whether the request has a body that carries the context, the raw context or None)."""
    media_type = _media_type(request)
    if media_type == "application/json":
        body = await request.body()
        if not body:
            return False, None
        data = _load_json(body)
        if not isinstance(data, dict):
            raise _invalid("요청 본문은 JSON 객체여야 합니다.")
        return True, data.get(FIELD)
    if media_type == "multipart/form-data":
        form = await request.form()
        parts = form.getlist(FIELD)
        if len(parts) > 1:
            raise _invalid("요청 문맥(context)은 하나만 보낼 수 있습니다.")
        if not parts:
            return True, None
        if isinstance(parts[0], UploadFile):
            raise _invalid("요청 문맥(context) 파트는 JSON 텍스트여야 합니다.")
        return True, _load_json(parts[0])
    return False, None


def _header_context(request: Request) -> Any:
    values = request.headers.getlist(HEADER)
    if not values:
        return None
    if len(values) > 1:
        raise _invalid("요청 문맥(X-Request-Context)은 하나만 보낼 수 있습니다.")
    try:
        decoded = base64.b64decode(values[0], validate=True)
    except (binascii.Error, ValueError) as error:
        raise _invalid("요청 문맥(X-Request-Context)이 올바른 Base64가 아닙니다.") from error
    return _load_json(decoded)


async def request_context(request: Request) -> RequestContext:
    if any(key.lower() in _QUERY_KEYS for key in request.query_params):
        raise _invalid("요청 문맥은 쿼리 문자열로 보낼 수 없습니다.")
    has_body, raw = await _body_context(request)
    header_present = bool(request.headers.getlist(HEADER))
    if has_body and header_present:
        # Both locations, or the header on a request whose body must carry the context.
        raise _invalid("요청 문맥은 본문 또는 X-Request-Context 헤더 중 정해진 한 곳으로만 보낼 수 있습니다.")
    if not has_body:
        raw = _header_context(request)
    if raw is None and not header_present:
        development = getattr(request.app.state, "dev_context", None)
        if development is not None and request.app.state.is_local(request):
            return development
    if not isinstance(raw, dict) or raw.get("actor") is None:
        raise _invalid("요청 문맥(context)의 요청자(actor)가 필요합니다.")
    try:
        return RequestContext.model_validate(raw)
    except ValidationError as error:
        raise _invalid("요청 문맥(context)을 확인해 주세요.") from error


def development_context(value: str, dev_auth: bool) -> RequestContext | None:
    """`INDEXER_DEV_ACTOR`: None when empty; refused unless the development login is on."""
    if not value:
        return None
    if not dev_auth:
        raise ValueError("INDEXER_DEV_ACTOR is for development only: set INDEXER_DEV_AUTH=1 or remove it")
    return RequestContext.model_validate_json(value)


RequestContextDep = Annotated[RequestContext, Depends(request_context)]
