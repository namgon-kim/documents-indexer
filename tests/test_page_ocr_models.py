"""The registered models of the page reading (issue #59): the Upstage OCR API as an `ocr` model apart from Document
Parse, what each adapter declares, the operator default of the page OCR, and the two readers over the real gateway
(mock HTTP): pages go to the document parser with the OCR in force, images only to the OCR model, and an image with
no usable OCR model stays unread instead of going to the parser."""
import re
from io import BytesIO

import httpx
import pytest
from indexer.contract.documents import PageOcr
from indexer.contract.model_refs import TaskType
from indexer.contracts import IndexerError
from indexer.ingestion.errors import IngestionError
from indexer.model_registry.errors import ModelError
from indexer.parsing.contracts import ParserConfig, ParseRequest
from indexer.parsing.upstage_ocr_adapter import UpstageOcrReader

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context, pdf_bytes, registry_worlds, with_image
from tests.support.models import make_world, model, provider


def _form(request: httpx.Request) -> dict[str, str]:
    """The text fields of a multipart request."""
    body = request.content.decode("latin-1")
    return dict(re.findall(r'name="(\w+)"\r\n\r\n([^\r\n]*)\r\n', body))


def _parse_reply(request: httpx.Request):
    """Document Parse: a paragraph on every page the PDF sent holds (the pages are told by the page count of the
    request: one element per page)."""
    pages = len(re.findall(rb"/Type\s*/Page\b", request.content)) or 1
    elements = [{"page": page, "category": "paragraph", "id": page,
                 "content": {"text": f"read {page}", "html": f"<p>read {page}</p>"},
                 "coordinates": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.2},
                                 {"x": 0.1, "y": 0.2}]} for page in range(1, pages + 1)]
    return 200, {"api": "2.0", "elements": elements, "usage": {"pages": pages}}


def _ocr_reply():
    return 200, {"apiVersion": "1.1", "pages": [{"id": 0, "width": 200, "height": 100, "text": "stamp text",
                                                 "words": [{"text": "stamp", "boundingBox": {"vertices": [
                                                     {"x": 20, "y": 10}, {"x": 100, "y": 10}, {"x": 100, "y": 40},
                                                     {"x": 20, "y": 40}]}},
                                                           {"text": "text", "boundingBox": {"vertices": [
                                                               {"x": 110, "y": 10}, {"x": 180, "y": 10},
                                                               {"x": 180, "y": 40}, {"x": 110, "y": 40}]}}]}]}


def _serve(models):
    def reply(request):
        form = _form(request)
        return _ocr_reply() if form.get("model") == "ocr" else _parse_reply(request)
    models.http.handlers["/document-digitization"] = reply


def _register(models, *, parser=True, ocr=True, location="external"):
    models.service.put_provider(provider("up", provider_kind="upstage", base_url="https://up.example/v1",
                                         data_location=location), credential="sk-test")
    if parser:
        models.service.put_model(model("parser-1", "up", model_type="document_parser",
                                       provider_model_name="document-parse"))
        models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, None)
    if ocr:
        models.service.put_model(model("ocr-1", "up", model_type="ocr", provider_model_name="ocr"))
        models.service.put_task_default(TaskType.OCR, "ocr-1", [], ADMIN, None)
    _serve(models)


def _both(models):
    _register(models)


def _parser_only(models):
    _register(models, ocr=False)


both = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_both), strict=True)))
parser_only = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_parser_only), strict=True)))


def _calls(w):
    """(model, ocr, dpi) of each request that reached the provider."""
    return [(_form(request).get("model"), _form(request).get("ocr"), _form(request).get("dpi"))
            for request in w.models.http.requests if request.url.path.endswith("/document-digitization")]


# --- the OCR API reader ---------------------------------------------------------------------------------------------


def _reader(handler, **config):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return UpstageOcrReader(ParserConfig(provider="upstage", base_url="https://up.example/v1", api_key="k",
                                         model="ocr", **config), client)


def _image(tmp_path, suffix="png"):
    path = tmp_path / f"i.{suffix}"
    path.write_bytes(b"not read here")
    return path


def test_the_reader_sends_the_image_to_the_ocr_model_and_places_the_text_relative_to_the_image(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        status, body = _ocr_reply()
        return httpx.Response(status, json=body)

    result = _reader(handler).parse(ParseRequest(_image(tmp_path), "png"))
    [request] = seen
    assert request.url == "https://up.example/v1/document-digitization"
    assert request.headers["authorization"] == "Bearer k" and _form(request) == {"model": "ocr"}
    [element] = result.elements
    assert element["content"]["text"] == "stamp text" and element["page"] == 1
    assert [(p["x"], p["y"]) for p in element["coordinates"]] == [(0.1, 0.1), (0.9, 0.1), (0.9, 0.4), (0.1, 0.4)]
    assert result.provider == "upstage" and not result.incomplete and not result.unavailable


@pytest.mark.parametrize("body", [
    {}, {"pages": []}, {"pages": [{"width": 0, "height": 10, "text": "x", "words": []}]},
    {"pages": [{"width": 10, "height": 10, "text": "x", "words": [{"boundingBox": {}}]}]},
    {"pages": [{"width": 10, "height": 10, "text": 5, "words": []}]},
    {"pages": [{"width": 10, "height": 10, "text": "a"}, {"width": 10, "height": 10, "text": "b", "words": []}]},
    [],
])
def test_an_answer_that_is_not_the_documented_shape_is_invalid_and_not_a_reading(tmp_path, body):
    reader = _reader(lambda request: httpx.Response(200, json=body))
    with pytest.raises(IndexerError) as error:
        reader.parse(ParseRequest(_image(tmp_path), "png"))
    assert error.value.code == "PARSE_RESPONSE_INVALID"


def test_an_image_without_text_is_an_empty_reading_not_an_error(tmp_path):
    body = {"pages": [{"width": 10, "height": 10, "text": " ", "words": []}]}
    assert _reader(lambda request: httpx.Response(200, json=body)).parse(
        ParseRequest(_image(tmp_path), "png")).elements == []


def test_the_reader_takes_images_only_and_tells_http_errors_apart(tmp_path):
    reader = _reader(lambda request: httpx.Response(429, json={}))
    with pytest.raises(IndexerError) as error:
        reader.parse(ParseRequest(_image(tmp_path, "pdf"), "pdf"))
    assert error.value.code == "PARSER_INPUT_UNSUPPORTED"
    with pytest.raises(IndexerError) as error:
        reader.parse(ParseRequest(_image(tmp_path), "png"))
    assert error.value.code == "PARSER_HTTP_ERROR" and "429" in error.value.message


# --- registration -------------------------------------------------------------------------------------------------


def test_the_ocr_api_and_document_parse_are_models_of_different_types_over_one_connection(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    assert models.service.options(TaskType.OCR)[0].model_id == "ocr-1"
    assert [item.model_id for item in models.service.options(TaskType.LAYOUT_ANALYSIS)] == ["parser-1"]
    with pytest.raises(ModelError) as error:  # the parser is no OCR model, and the OCR model no parser
        models.service.put_task_default(TaskType.OCR, "parser-1", [], ADMIN, None)
    assert error.value.code == "MODEL_TYPE_MISMATCH"
    with pytest.raises(ModelError) as error:
        models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "ocr-1", [], ADMIN, None,)
    assert error.value.code == "MODEL_TYPE_MISMATCH"


def test_paddle_vl_cannot_be_registered_as_an_ocr_model(tmp_path):
    models = make_world(tmp_path)
    models.service.put_provider(provider("pd", provider_kind="paddle_vl", base_url="http://pd.example/v1",
                                         data_location="local", credential_ref=None))
    with pytest.raises(ModelError):
        models.service.put_model(model("pd-ocr", "pd", model_type="ocr"))


@pytest.mark.parametrize("kind,page,code", [
    ("upstage", PageOcr(ocr="force", dpi=300), None),
    ("upstage", PageOcr(dpi=700), "INVALID_REQUEST"),
    ("upstage", PageOcr(dpi=49), "INVALID_REQUEST"),
    ("paddle_vl", PageOcr(ocr="force"), "CAPABILITY_UNAVAILABLE"),
    ("paddle_vl", PageOcr(dpi=300), "CAPABILITY_UNAVAILABLE"),
    ("paddle_vl", PageOcr(ocr="auto"), None),
])
def test_the_operator_default_is_checked_against_what_the_default_model_declares(tmp_path, kind, page, code):
    models = make_world(tmp_path)
    models.service.put_provider(provider("p", provider_kind=kind, base_url="https://p.example/v1"),
                                credential=None if kind == "paddle_vl" else "sk-test")
    models.service.put_model(model("m", "p", model_type="document_parser"))
    if code is None:
        models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "m", [], ADMIN, None, page_ocr=page)
        assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr == page
    else:
        with pytest.raises(ModelError) as error:
            models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "m", [], ADMIN, None, page_ocr=page)
        assert error.value.code == code


def test_the_operator_default_belongs_to_the_layout_task_alone(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    with pytest.raises(ModelError) as error:
        models.service.put_task_default(TaskType.OCR, "ocr-1", [], ADMIN, None, page_ocr=PageOcr(ocr="force"))
    assert error.value.code == "INVALID_REQUEST"
    with pytest.raises(ModelError):
        models.service.put_task_defaults([(TaskType.OCR, "ocr-1", [], PageOcr(dpi=100))], ADMIN)


def test_saving_the_default_again_without_the_page_ocr_takes_it_back(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    first = models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN,
                                            models.service.task_default(TaskType.LAYOUT_ANALYSIS).updated_at,
                                            page_ocr=PageOcr(ocr="force"))
    assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr == PageOcr(ocr="force")
    models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, first.updated_at)
    assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr is None


# --- the two readers over the gateway --------------------------------------------------------------------------------


def test_forced_ocr_reaches_the_document_parser_as_the_request_body_says_and_images_go_to_the_ocr_model(both):
    w = both
    data = with_image(pdf_bytes("one", "two"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf", page_ocr={"ocr": "force", "dpi": 300}).document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert _calls(w) == [("document-parse", "force", "300")]  # every page at once, the image not sent alone
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items if element.text]
    assert "read 1" in texts and "read 2" in texts and "stamp text" not in texts


def test_an_image_drawn_on_a_page_goes_to_the_ocr_model_and_never_to_the_document_parser(both):
    w = both
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf").document_id
    w.run()
    assert sorted(_calls(w)) == sorted([("document-parse", "auto", None), ("ocr", None, None)])
    parse = next(r for r in w.models.http.requests if _form(r).get("model") == "document-parse")
    assert b"stamp" not in parse.content
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items if element.text]
    assert "stamp text" in texts and "read 1" in texts
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.image_ocr.deferred == 0 and view.reading.image_ocr.model["model"]["model_id"] == "ocr-1"
    assert view.reading.page_ocr["parser"]["model"]["model_id"] == "parser-1"


def test_without_an_ocr_model_the_image_stays_unread_and_the_status_says_why(parser_only):
    w = parser_only
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert _calls(w) == [("document-parse", "auto", None)]  # the parser did not read the image in its place
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.image_ocr.deferred == 1 and view.reading.image_ocr.reason == "no_model"
    assert view.reading.image_ocr.model is None
    # nothing is left that the document parser could read: the images are the OCR model's, and there is none
    assert view.reading.unprocessed == 1 and view.reading.reprocess_unavailable is not None
    assert "OCR" in view.reading.reprocess_unavailable
    elements = w.stores.models.list_elements(document_id, 1).items
    assert "read 1" in [element.text for element in elements]


def test_a_document_that_forbids_external_transfer_makes_no_external_call_by_either_path(both):
    w = both
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    with pytest.raises(IngestionError) as error:  # forced OCR sends every page outside
        w.upload(data, name="r.pdf", page_ocr={"ocr": "force"}, document_external_transfer="denied")
    assert error.value.code == "EXTERNAL_PROCESSING_DISABLED"
    document_id = w.upload(data, name="r.pdf", document_external_transfer="denied").document_id
    w.run()
    assert _calls(w) == []
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.image_ocr.model is None and view.reading.image_ocr.deferred == 1
    assert view.reading.image_ocr.reason == "external_denied"


def test_a_reprocess_of_unprocessed_images_reads_them_once_an_ocr_model_is_set(parser_only):
    w = parser_only
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf").document_id
    w.run()
    models = w.models
    models.service.put_model(model("ocr-1", "up", model_type="ocr", provider_model_name="ocr"))
    models.service.put_task_default(TaskType.OCR, "ocr-1", [], ADMIN, None)
    w.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    w.run()
    assert _calls(w)[-1][0] == "ocr" and _calls(w).count(("document-parse", "auto", None)) == 1  # pages not read again
    texts = [element.text for element in w.stores.models.list_elements(document_id, 2).items if element.text]
    assert "stamp text" in texts
    # what was taken over keeps the model that read it, next to the one that read the rest
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.page_ocr["parser"]["model"]["model_id"] == "parser-1"
    assert view.reading.image_ocr.model["model"]["model_id"] == "ocr-1" and view.reading.image_ocr.deferred == 0


def test_a_png_document_is_a_page_document_read_by_the_parser_not_an_image_for_the_ocr_model(both):
    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", (40, 40), (128, 0, 0)).save(buffer, format="PNG")
    w = both
    w.upload(buffer.getvalue(), name="p.png", page_ocr={"ocr": "force"})
    w.run()
    assert _calls(w) == [("document-parse", "force", None)]  # a page document is read by the parser


def test_each_reader_is_judged_on_its_own_availability(both, parser_only):
    from indexer.ingestion.routes.layout import parser_available
    document = both.stores.documents.get_document(
        both.upload(pdf_bytes("a"), name="r.pdf").document_id).document
    assert parser_available(both.ingestion.runtime.gateway, document)
    assert parser_available(both.ingestion.runtime.gateway, document, ocr=True)
    only = parser_only.stores.documents.get_document(
        parser_only.upload(pdf_bytes("a"), name="r.pdf").document_id).document
    assert parser_available(parser_only.ingestion.runtime.gateway, only)
    assert not parser_available(parser_only.ingestion.runtime.gateway, only, ocr=True)


# --- an OpenAI-compatible vision model as the image OCR ----------------------------------------------------------------


def _vision(handler, **settings):
    from indexer.parsing.openai_ocr_adapter import OpenAIVisionOcrReader
    return OpenAIVisionOcrReader("https://llm.example/v1", "k", "vlm-1", settings,
                                 httpx.Client(transport=httpx.MockTransport(handler)))


def _completion(text, finish="stop"):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}]})


def test_the_vision_reader_sends_the_image_as_a_data_url_with_the_instruction_and_only_the_set_parameters(tmp_path):
    import json
    seen = []
    reader = _vision(lambda request: seen.append(json.loads(request.content)) or _completion(" stamp text \n"),
                     prompt="Only the text", max_output_tokens=500, temperature=0)
    result = reader.parse(ParseRequest(_image(tmp_path), "png"))
    [body] = seen
    text, image = body["messages"][0]["content"]
    assert text == {"type": "text", "text": "Only the text"} and image["image_url"]["url"].startswith("data:image/png;base64,")
    assert body["model"] == "vlm-1" and body["max_tokens"] == 500 and body["temperature"] == 0
    assert "reasoning_effort" not in body  # sent only when the model sets it
    [element] = result.elements
    assert element["content"]["text"] == "stamp text" and "coordinates" not in element  # no place of its own
    assert not result.incomplete


def test_the_vision_reader_has_a_default_instruction_and_nothing_to_read_is_an_empty_reading(tmp_path):
    import json
    seen = []
    reader = _vision(lambda request: seen.append(json.loads(request.content)) or _completion(""))
    assert reader.parse(ParseRequest(_image(tmp_path), "jpg")).elements == []
    assert seen[0]["messages"][0]["content"][0]["text"].startswith("Transcribe all the text")


def test_a_transcription_cut_short_is_not_a_reading_and_a_bad_answer_is_invalid(tmp_path):
    assert _vision(lambda request: _completion("half of the te", "length")).parse(
        ParseRequest(_image(tmp_path), "png")).incomplete
    for body in ({}, {"choices": []}, {"choices": [{"message": {}}]}, {"choices": [{"message": {"content": 5}}]}):
        with pytest.raises(IndexerError) as error:
            _vision(lambda request, body=body: httpx.Response(200, json=body)).parse(
                ParseRequest(_image(tmp_path), "png"))
        assert error.value.code == "PARSE_RESPONSE_INVALID"
    with pytest.raises(IndexerError) as error:
        _vision(lambda request: _completion("x")).parse(ParseRequest(_image(tmp_path, "pdf"), "pdf"))
    assert error.value.code == "PARSER_INPUT_UNSUPPORTED"


def _vision_world(models):
    models.service.put_provider(provider("up", provider_kind="upstage", base_url="https://up.example/v1"),
                                credential="sk-test")
    models.service.put_model(model("parser-1", "up", model_type="document_parser", provider_model_name="document-parse"))
    models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, None)
    models.service.put_provider(provider("llm", base_url="https://llm.example/v1"), credential="sk-llm")
    models.service.put_model(model("vlm-1", "llm", model_type="ocr", provider_model_name="gpt-vision",
                                   settings={"prompt": "Only the text"}))
    models.service.put_task_default(TaskType.OCR, "vlm-1", [], ADMIN, None)
    models.http.handlers["/document-digitization"] = lambda request: _parse_reply(request)
    models.http.handlers["/chat/completions"] = lambda request: (200, {"choices": [{
        "message": {"content": "vision stamp"}, "finish_reason": "stop"}]})


vision = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_vision_world), strict=True)))


def test_an_image_of_a_pdf_is_read_by_the_vision_model_over_the_gateway_and_the_pages_by_the_parser(vision):
    w = vision
    document_id = w.upload(with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100)), name="r.pdf").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    paths = sorted(request.url.path.rsplit("/", 1)[-1] for request in w.models.http.requests)
    assert paths == ["completions", "document-digitization"]
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items if element.text]
    assert "vision stamp" in texts and "read 1" in texts


def test_the_vision_model_registers_as_an_ocr_model_only_and_with_its_declared_settings(tmp_path):
    models = make_world(tmp_path)
    models.service.put_provider(provider("llm", base_url="https://llm.example/v1"), credential="sk")
    models.service.put_model(model("vlm-1", "llm", model_type="ocr", settings={"prompt": "x", "temperature": 0}))
    assert models.service.options(TaskType.OCR)[0].model_id == "vlm-1"
    with pytest.raises(ModelError):  # a key the adapter does not declare for this type
        models.service.put_model(model("vlm-2", "llm", model_type="ocr", settings={"mode": "x"}))
    with pytest.raises(ModelError) as error:  # it is no page reader
        models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "vlm-1", [], ADMIN, None)
    assert error.value.code == "MODEL_TYPE_MISMATCH"


def test_a_null_text_part_of_a_vision_answer_is_an_empty_part_not_a_crash(tmp_path):
    body = {"choices": [{"message": {"content": [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]},
                         "finish_reason": "stop"}]}
    [element] = _vision(lambda request: httpx.Response(200, json=body)).parse(ParseRequest(_image(tmp_path), "png")).elements
    assert element["content"]["text"] == "ok"


def test_a_model_of_the_wrong_type_is_told_as_that_before_the_page_ocr_is_judged(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    with pytest.raises(ModelError) as error:
        models.service.put_task_default(TaskType.LAYOUT_ANALYSIS, "ocr-1", [], ADMIN, None, page_ocr=PageOcr(ocr="force"))
    assert error.value.code == "MODEL_TYPE_MISMATCH"
