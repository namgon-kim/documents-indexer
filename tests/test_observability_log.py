"""Plan F-11 structured log fields and the redaction guard."""
import io
import json
import logging

import pytest
from indexer.contracts import IndexerError
from indexer.observability import (
    ContextFilter,
    StructuredFormatter,
    current_context,
    install,
    log_context,
    log_event,
    redact,
)
from indexer.store.errors import StoreError, store_error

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


def test_f11_api_logs_carry_the_request_and_run_ids_and_no_arguments(tmp_path, monkeypatch):
    """The API's own log output, as `create_app` configures it: a record of a request has the response's
    X-Request-ID, one of a run also `run_id`; formatted arguments, which may be content, are not written."""
    from fastapi.testclient import TestClient
    from indexer.config import Config

    from apps.api.main import create_app

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])  # no host configuration: the application configures its logs
    monkeypatch.setattr(root, "level", root.level)
    app = create_app(Config(tmp_path / "data", web_dir=tmp_path / "web", access_key="k" * 32))
    output = io.StringIO()
    root.handlers[0].setStream(output)

    @app.get("/probe-log")
    def probe():
        logging.getLogger("indexer.test.f11").info("parsed %s", SECRET)
        return {}

    with TestClient(app) as client:
        response = client.get("/probe-log")
    records = [json.loads(line) for line in output.getvalue().splitlines()]
    record = next(item for item in records if item["logger"] == "indexer.test.f11")
    assert record["request_id"] == response.headers["X-Request-ID"] and record["message"] == "parsed %s"
    assert SECRET not in output.getvalue()


def test_f11_an_exception_keeps_where_it_was_raised_and_never_what_it_said():
    stream = io.StringIO()
    handler = install(logging.StreamHandler(stream))
    logger = logging.getLogger("indexer.test.f11.stack")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    def read():
        raise KeyError(SECRET)

    try:
        try:
            read()
        except KeyError as error:
            raise RuntimeError(SECRET) from error
    except RuntimeError:
        log_event(logger, "job failed", logging.ERROR, exc_info=True, job_id="job-1", step="read")
    finally:
        logger.removeHandler(handler)
    record = json.loads(stream.getvalue())
    assert record["job_id"] == "job-1" and record["fields"] == {"step": "read"}
    assert record["exception"] == "RuntimeError" and SECRET not in stream.getvalue()
    [frame] = record["stack"]
    assert frame.startswith(__file__ + ":") and frame.endswith(test_f11_an_exception_keeps_where_it_was_raised_and_never_what_it_said.__name__)
    [cause] = record["causes"]
    assert cause["exception"] == "KeyError" and cause["stack"][-1].endswith(" read")


@pytest.mark.parametrize("module,argv", [
    ("indexer.ingestion.cli", ["--objects-root", "o", "--base-instructions", "b", "--quality-failure", "hold_for_review",
                               "--max-missing-unit-ratio", "0", "--max-failed-region-ratio", "0"]),
    ("indexer.agent.cli", ["--objects-root", "o"])])
def test_f11_the_worker_entry_points_write_structured_records(module, argv, monkeypatch):
    import importlib

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    entry = importlib.import_module(module)

    class Stop(Exception):
        pass

    def stop(_url):
        raise Stop

    monkeypatch.setattr(entry.Database, "from_url", stop)
    with pytest.raises(Stop):
        entry.main(argv)
    assert [type(handler.formatter) for handler in root.handlers] == [StructuredFormatter]


def _collect(name):
    stream = io.StringIO()
    handler = install(logging.StreamHandler(stream))
    logger = logging.getLogger(name)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, handler, stream


def test_f11_an_exception_keeps_the_code_it_carries():
    logger, handler, stream = _collect("indexer.test.f11.code")
    try:
        try:
            try:
                raise store_error("STATE_VERSION_MISMATCH", "stale")
            except StoreError as error:
                raise IndexerError("PARSER_HTTP_ERROR", SECRET) from error
        except IndexerError:
            log_event(logger, "store error in a runtime step", logging.ERROR, exc_info=True, step="judge")
    finally:
        logger.removeHandler(handler)
    record = json.loads(stream.getvalue())
    assert record["error_code"] == "PARSER_HTTP_ERROR" and SECRET not in stream.getvalue()
    assert [cause["error_code"] for cause in record["causes"]] == ["STATE_VERSION_MISMATCH"]


def test_f11_a_providers_message_never_reaches_the_log_however_short():
    quoted = "Invalid value: '올해 인건비는 3억 원'"
    logger, handler, stream = _collect("indexer.test.f11.provider")
    try:
        log_event(logger, "model call failed", provider_message=quoted, error_code="INVALID_REQUEST")
        log_event(logger, "model call failed", details={"provider_message": quoted, "status": 400})
    finally:
        logger.removeHandler(handler)
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert "인건비" not in first["fields"]["provider_message"] and "인건비" not in json.dumps(second, ensure_ascii=False)
    assert first["fields"]["error_code"] == "INVALID_REQUEST" and second["fields"]["details"]["status"] == 400
