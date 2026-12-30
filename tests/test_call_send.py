"""`ExternalCall.send` is the last thing before a parser's request leaves: the job records the request as sent then, so
nothing that takes time or can fail may come between the two, and nothing goes out once the job gave the call up."""
import io
from pathlib import Path
from types import SimpleNamespace

import httpx
import httpx._models
import httpx._multipart
import pypdfium2
import pytest
from indexer.contract.common import DataPolicy
from indexer.contracts import IndexerError
from indexer.ingestion.failures import CallNotSent
from indexer.ingestion.routes.layout import LayoutUnit, read_unit
from indexer.ingestion.workers.context import ExternalCall
from indexer.parsing.contracts import ParserConfig
from indexer.parsing.openai_vision_adapter import OpenAIVisionOcrReader, OpenAIVisionPageReader
from indexer.parsing.paddle_vl_adapter import PaddleVLParser
from indexer.parsing.upstage_adapter import UpstageParser
from indexer.parsing.upstage_ocr_adapter import UpstageOcrReader
from PIL import Image

PAGES, IMAGE = LayoutUnit("pages-1-1", (1,)), LayoutUnit("file", (1,))
PICTURE = LayoutUnit("file", (1,), reader="ocr")


def _png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (40, 30), "black").save(output, "PNG")
    return output.getvalue()


def _pdf(pages: int = 1) -> bytes:
    document = pypdfium2.PdfDocument.new()
    for _ in range(pages):
        document.new_page(200, 200)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _config(provider):
    return ParserConfig(provider, "http://parser", "key")


def _vision(reader):
    return lambda client: reader("http://parser", "key", "model", {}, client)


# (the adapter, the unit it reads, the unit's bytes, its format): every parser, on every way it takes its input
READERS = {
    "paddle-image": (lambda client: PaddleVLParser(_config("paddle_vl"), client), IMAGE, _png, "png"),
    "paddle-pdf": (lambda client: PaddleVLParser(_config("paddle_vl"), client), PAGES, _pdf, "pdf"),
    "upstage-pdf": (lambda client: UpstageParser(_config("upstage"), client), PAGES, _pdf, "pdf"),
    "upstage-async": (lambda client: UpstageParser(_config("upstage"), client), PAGES, lambda: b"hwp", "hwp"),
    "upstage-ocr": (lambda client: UpstageOcrReader(_config("upstage"), client), PICTURE, _png, "png"),
    "vision-ocr": (_vision(OpenAIVisionOcrReader), PICTURE, _png, "png"),
    "vision-image": (_vision(OpenAIVisionPageReader), IMAGE, _png, "png"),
    "vision-pdf": (_vision(OpenAIVisionPageReader), PAGES, _pdf, "pdf"),
}


def _read(name, call, respond, data=None):
    build, unit, make, suffix = READERS[name]
    data = make() if data is None else data
    document = SimpleNamespace(document_id="d", data_policy=DataPolicy(external_transfer="allowed", policy_version="p"),
                               model_selection=None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = build(client)
        gateway = SimpleNamespace(invoke=lambda _, operation: operation(SimpleNamespace(parser=lambda: parser)))
        read_unit(gateway, document, unit, data, suffix, timeout_seconds=5, call=call)


@pytest.mark.parametrize("name", READERS)
def test_the_input_is_prepared_before_the_request_is_cleared_to_go_out(monkeypatch, name):
    events, data = [], READERS[name][2]()

    def traced(target, attribute):
        original = getattr(target, attribute)

        def call(*args, **kwargs):
            events.append("prepare")
            return original(*args, **kwargs)

        monkeypatch.setattr(target, attribute, call)

    traced(Path, "read_bytes")
    traced(Image, "open")
    traced(pypdfium2, "PdfDocument")
    traced(httpx._models, "encode_request")  # the JSON body is made here, a multipart one is only set up ...
    traced(httpx._multipart.FileField, "render_data")  # ... and its file is read here

    def respond(request):
        events.append("request")
        return httpx.Response(401)

    with pytest.raises(IndexerError):
        _read(name, SimpleNamespace(send=lambda: events.append("send")), respond, data)
    sent = events.index("send")
    assert "prepare" in events[:sent]  # the preparation was seen at all, so its order says something
    assert events[sent:sent + 2] == ["send", "request"]


@pytest.mark.parametrize("name", READERS)
def test_no_request_goes_out_when_the_call_is_not_cleared(name):
    requests = []

    def refuse():
        raise CallNotSent()

    with pytest.raises(CallNotSent):
        _read(name, SimpleNamespace(send=refuse), lambda request: requests.append(request) or httpx.Response(401))
    assert requests == []


def test_a_call_the_job_gave_up_sends_no_further_request():
    call, requests = ExternalCall(), []
    call.clear()  # the job let the unit go out

    def respond(request):
        requests.append(request)
        call.withdraw()  # ... and gives it up (deadline, deletion, lost lease) while the first page is read
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"elements": []}'}}]})

    document = SimpleNamespace(document_id="d", data_policy=DataPolicy(external_transfer="allowed", policy_version="p"),
                               model_selection=None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        parser = OpenAIVisionPageReader("http://parser", "key", "model", {}, client)
        gateway = SimpleNamespace(invoke=lambda _, operation: operation(SimpleNamespace(parser=lambda: parser)))
        with pytest.raises(CallNotSent):
            read_unit(gateway, document, LayoutUnit("pages-1-3", (1, 2, 3)), _pdf(3), "pdf", timeout_seconds=5,
                      call=call)
    assert len(requests) == 1
