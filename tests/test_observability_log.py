"""Plan F-11 structured log fields and the redaction guard."""
import json
import logging

import pytest
from indexer.observability import (
    ContextFilter,
    StructuredFormatter,
    current_context,
    log_context,
    log_event,
    redact,
)

from tests.support.models import SECRET

# Secret-holding setting names (credentials of providers and of the API itself).
SECRET_FIELDS = ("parser_api_key", "embedding_api_key", "reranker_api_key", "llm_api_key", "qdrant_key",
                 "access_key", "embed_secret")


def test_f11_redact_strips_secret_keys_and_long_text():
    data = {name: SECRET for name in SECRET_FIELDS} | {
        "Authorization": f"Bearer {SECRET}", "credential": SECRET, "credential_ref": "file:provider-llm",
        "nested": [{"api_key": SECRET, "count": 3}], "question": "가" * 500, "model_id": "llm-a",
        "context_tokens": 8192, "settings_hash": "sha256:abc"}
    cleaned = redact(data)
    assert SECRET not in json.dumps(cleaned, ensure_ascii=False)
    assert cleaned["credential_ref"] == "file:provider-llm" and cleaned["settings_hash"] == "sha256:abc"
    assert cleaned["question"] == "[TEXT len=500]" and cleaned["nested"] == [{"api_key": "[REDACTED]", "count": 3}]
    assert cleaned["context_tokens"] == 8192 and cleaned["model_id"] == "llm-a"


def test_f11_log_context_fields_reach_structured_records():
    stream = []

    class Collect(logging.Handler):
        def emit(self, record):
            stream.append(self.format(record))

    logger = logging.getLogger("indexer.test.f11")
    handler = Collect()
    handler.setFormatter(StructuredFormatter())
    handler.addFilter(ContextFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        with log_context(request_id="req-1", run_id="run-1"), log_context(document_id="doc-1", job_id=None):
            assert current_context() == {"request_id": "req-1", "run_id": "run-1", "document_id": "doc-1"}
            log_event(logger, "model_call_failed", model_id="m1", api_key=SECRET, prompt="x" * 1000)
            logger.info("parsed %s", SECRET)
        assert current_context() == {}
        try:
            raise RuntimeError(SECRET)
        except RuntimeError:
            logger.exception("failed")
    finally:
        logger.removeHandler(handler)
    first, second, third = (json.loads(line) for line in stream)
    assert first["request_id"] == "req-1" and first["run_id"] == "run-1" and first["document_id"] == "doc-1"
    assert "job_id" not in first
    assert first["fields"] == {"model_id": "m1", "api_key": "[REDACTED]", "prompt": "[TEXT len=1000]"}
    assert second["message"] == "parsed %s" and third["exception"] == "RuntimeError" and "request_id" not in third
    assert SECRET not in "\n".join(stream)
    with pytest.raises(ValueError), log_context(user_text="x"):
        pass


def test_f11_api_request_id_is_the_log_request_id(tmp_path):
    from fastapi.testclient import TestClient
    from indexer.config import Config

    from apps.api.main import create_app

    seen = {}
    app = create_app(Config(tmp_path / "data", web_dir=tmp_path / "web", access_key="k" * 32))

    @app.get("/probe-log-context")
    def probe():
        seen.update(current_context())
        return {}

    with TestClient(app) as client:
        response = client.get("/probe-log-context")
    assert seen == {"request_id": response.headers["X-Request-ID"]}
