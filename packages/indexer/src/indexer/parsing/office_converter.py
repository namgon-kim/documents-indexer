"""The client of the office converter (contract 3.6 `format_conversion`; the service is `indexer.converter.server`).

`INDEXER_CONVERTER_URL` names it: `unix:///run/converter/converter.sock`, or `http://127.0.0.1:8787` for
development. Nothing converts in this process: an upload is opened by LibreOffice only inside the converter.
"""
import os

import httpx

# What a conversion made depends on the converter. Raise this when its image or its filters change what comes out:
# results kept from an earlier one are then made again (`ingestion.conversion.content_identity`).
CONVERSION_REVISION = 1
URL_ENV = "INDEXER_CONVERTER_URL"
# Waiting includes the turn: the converter takes one document at a time.
WAIT_SECONDS = float(os.getenv("INDEXER_CONVERTER_WAIT_SECONDS", "900"))


class ConversionError(Exception):
    """`reason`: `failed` (nothing could be made of the file), `timeout`, or `unavailable` (no answer about the
    file: the converter is not configured or reached, or was stopped)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def configured() -> bool:
    return bool(os.getenv(URL_ENV))


def convert(data: bytes, source: str, target: str) -> bytes:
    url = os.getenv(URL_ENV)
    if not url:
        raise ConversionError("unavailable")
    unix = url.startswith("unix://")
    transport = httpx.HTTPTransport(uds=url.removeprefix("unix://")) if unix else None
    try:
        with httpx.Client(transport=transport, base_url="http://converter" if unix else url, trust_env=False,
                          timeout=httpx.Timeout(10.0, read=WAIT_SECONDS, write=WAIT_SECONDS)) as client:
            response = client.post("/convert", params={"from": source, "to": target}, content=data)
    except (httpx.HTTPError, OSError) as error:
        raise ConversionError("unavailable") from error
    if response.status_code == 200 and response.content:
        return response.content
    raise ConversionError({422: "failed", 504: "timeout"}.get(response.status_code, "unavailable"))
