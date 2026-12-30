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
from indexer.contract.model_registry import ModelType
from indexer.contracts import IndexerError
from indexer.ingestion.errors import IngestionError
from indexer.model_registry.errors import ModelError
from indexer.parsing.contracts import ParserConfig, ParseRequest
from indexer.parsing.upstage_ocr_adapter import UpstageOcrReader

from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, context, pdf_bytes, registry_worlds, with_image
from tests.support.models import make_world, model, provider, put_task_default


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
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, None)
    if ocr:
        models.service.put_model(model("ocr-1", "up", model_type="ocr", provider_model_name="ocr"))
        put_task_default(models.service, TaskType.OCR, "ocr-1", [], ADMIN, None)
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
    assert result.text_only  # no layout: a table on the image is not looked for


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
        put_task_default(models.service, TaskType.OCR, "parser-1", [], ADMIN, None)
    assert error.value.code == "MODEL_TYPE_MISMATCH"
    with pytest.raises(ModelError) as error:
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "ocr-1", [], ADMIN, None,)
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
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "m", [], ADMIN, None, page_ocr=page)
        assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr == page
    else:
        with pytest.raises(ModelError) as error:
            put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "m", [], ADMIN, None, page_ocr=page)
        assert error.value.code == code


def test_the_operator_default_belongs_to_the_layout_task_alone(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    with pytest.raises(ModelError) as error:
        put_task_default(models.service, TaskType.OCR, "ocr-1", [], ADMIN, None, page_ocr=PageOcr(ocr="force"))
    assert error.value.code == "INVALID_REQUEST"
    with pytest.raises(ModelError):
        models.service.put_task_defaults([(TaskType.OCR, "ocr-1", [], PageOcr(dpi=100))], ADMIN)


def test_saving_the_default_again_without_the_page_ocr_takes_it_back(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    first = put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN,
                                            models.service.task_default(TaskType.LAYOUT_ANALYSIS).updated_at,
                                            page_ocr=PageOcr(ocr="force"))
    assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr == PageOcr(ocr="force")
    put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN, first.updated_at)
    assert models.service.task_default(TaskType.LAYOUT_ANALYSIS).page_ocr is None


# --- the two readers over the gateway --------------------------------------------------------------------------------


def test_forced_ocr_reaches_the_document_parser_as_the_request_body_says_and_images_go_to_the_ocr_model(both):
    w = both
    data = with_image(pdf_bytes("one", "two"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf", page_ocr={"whole_document": True, "ocr": "force", "dpi": 300}).document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert _calls(w) == [("document-parse", "force", "300")]  # every page at once, the image not sent alone
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items if element.text]
    assert "read 1" in texts and "read 2" in texts and "stamp text" not in texts


def test_by_default_the_pdf_text_is_read_from_the_source_and_only_the_image_goes_to_the_image_parser(both):
    w = both
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf").document_id
    w.run()
    assert _calls(w) == [("ocr", None, None)]  # the document parser is not called at all
    texts = [element.text for element in w.stores.models.list_elements(document_id, 1).items if element.text]
    assert "stamp text" in texts and "one" in texts and "read 1" not in texts
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.image_ocr.deferred == 0 and view.reading.image_ocr.model["model"]["model_id"] == "ocr-1"
    assert view.reading.page_ocr["whole_document"] is False and view.reading.page_ocr["parser"] is None


def test_without_an_ocr_model_the_image_stays_unread_and_the_status_says_why(parser_only):
    w = parser_only
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    document_id = w.upload(data, name="r.pdf").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert _calls(w) == []  # nothing else read the image in its place, and the pages are read from the source
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.image_ocr.deferred == 1 and view.reading.image_ocr.reason == "no_model"
    assert view.reading.image_ocr.model is None
    # nothing is left that the document parser could read: the images are the OCR model's, and there is none
    assert view.reading.unprocessed == 1 and view.reading.reprocess_unavailable is not None
    assert view.reading.reprocess_unavailable == "문서의 데이터 정책을 만족하면서 지금 쓸 수 있는 이미지 분석 모델이 없습니다."
    elements = w.stores.models.list_elements(document_id, 1).items
    assert "one" in [element.text for element in elements]  # the page's own text is there


def test_a_document_that_forbids_external_transfer_makes_no_external_call_by_either_path(both):
    w = both
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    with pytest.raises(IngestionError) as error:  # the whole-document parser sends every page outside
        w.upload(data, name="r.pdf", page_ocr={"whole_document": True, "ocr": "force"},
                 document_external_transfer="denied")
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
    put_task_default(models.service, TaskType.OCR, "ocr-1", [], ADMIN, None)
    w.ingestion.control.reprocess(context(USER), document_id, reason="user_request", scope="unprocessed")
    w.run()
    assert _calls(w) == [("ocr", None, None)]  # the page text is from the source: the image is the only thing read
    texts = [element.text for element in w.stores.models.list_elements(document_id, 2).items if element.text]
    assert "stamp text" in texts
    # what was taken over keeps the model that read it, next to the one that read the rest
    view = w.ingestion.control.status(context(USER), document_id)
    assert view.reading.page_ocr["parser"] is None  # no whole-document parser read anything
    assert view.reading.image_ocr.model["model"]["model_id"] == "ocr-1" and view.reading.image_ocr.deferred == 0


def test_an_image_file_goes_to_the_image_parser_and_to_the_whole_document_parser_only_when_asked(both):
    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", (40, 40), (128, 0, 0)).save(buffer, format="PNG")
    w = both
    w.upload(buffer.getvalue(), name="p.png")
    w.run()
    assert _calls(w) == [("ocr", None, None)]
    w.upload(buffer.getvalue(), name="q.png", page_ocr={"whole_document": True, "ocr": "force"}, allow_duplicate=True)
    w.run()
    assert _calls(w)[1:] == [("document-parse", "force", None)]


def _availability(w):
    from indexer.ingestion.routes.layout import parser_available

    document = w.stores.documents.get_document(w.upload(pdf_bytes("a"), name="r.pdf").document_id).document
    gateway = w.ingestion.runtime.gateway
    return parser_available(gateway, document), parser_available(gateway, document, ocr=True)


# One world each: on PostgreSQL two worlds of one test share a database.
def test_both_readers_are_available_when_both_are_registered(both):
    assert _availability(both) == (True, True)


def test_each_reader_is_judged_on_its_own_availability(parser_only):
    assert _availability(parser_only) == (True, False)


# --- an OpenAI-compatible vision model as either parser ---------------------------------------------------------------


def _vision(handler, cls="ocr", **settings):
    from indexer.parsing.openai_vision_adapter import OpenAIVisionOcrReader, OpenAIVisionPageReader
    reader = OpenAIVisionOcrReader if cls == "ocr" else OpenAIVisionPageReader
    return reader("https://llm.example/v1", "k", "vlm-1", settings, httpx.Client(transport=httpx.MockTransport(handler)))


def _completion(text, finish="stop"):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}]})


def _asked(seen):
    """The text part and the image part of the one message of a recorded request."""
    return seen["messages"][0]["content"]


def test_the_image_reader_sends_the_image_as_a_data_url_with_its_own_prompt_and_only_the_set_parameters(tmp_path):
    import json
    seen = []
    reader = _vision(lambda request: seen.append(json.loads(request.content)) or _completion(" stamp text \n"),
                     ocr_prompt="Only the text", layout_prompt="NOT THIS", max_output_tokens=500, temperature=0)
    result = reader.parse(ParseRequest(_image(tmp_path), "png"))
    [body] = seen
    text, image = _asked(body)
    assert text == {"type": "text", "text": "Only the text"} and image["image_url"]["url"].startswith("data:image/png;base64,")
    assert body["model"] == "vlm-1" and body["max_tokens"] == 500 and body["temperature"] == 0
    assert "reasoning_effort" not in body  # sent only when the model sets it
    [element] = result.elements
    assert element["content"]["text"] == "stamp text" and "coordinates" not in element  # no place of its own
    assert not result.incomplete and result.text_only


def test_the_image_reader_has_a_default_prompt_and_nothing_to_read_is_an_empty_reading(tmp_path):
    import json
    seen = []
    reader = _vision(lambda request: seen.append(json.loads(request.content)) or _completion(""))
    assert reader.parse(ParseRequest(_image(tmp_path), "jpg")).elements == []
    assert _asked(seen[0])[0]["text"] == (
        "Transcribe the text that appears in this image. Output only the text, nothing else. "
        "If there is no text, output nothing.")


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


def test_a_null_text_part_of_a_vision_answer_is_an_empty_part_not_a_crash(tmp_path):
    body = {"choices": [{"message": {"content": [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]},
                         "finish_reason": "stop"}]}
    [element] = _vision(lambda request: httpx.Response(200, json=body)).parse(
        ParseRequest(_image(tmp_path), "png")).elements
    assert element["content"]["text"] == "ok"


def _pdf(tmp_path, *pages):
    path = tmp_path / "p.pdf"
    path.write_bytes(pdf_bytes(*pages))
    return path


PAGE_ONE = ('{"elements": [{"category": "heading", "text": "Title", "level": 2}, '
            '{"category": "paragraph", "text": "Body"}, '
            '{"category": "table", "text": "A B", "html": "<table><tr><th>A</th><th>B</th></tr></table>"}]}')


def test_the_page_reader_renders_each_page_at_the_dpi_and_reads_the_json_elements_of_each(tmp_path):
    import json
    seen = []
    answers = [PAGE_ONE, "```json\n" + '{"elements": [{"category": "paragraph", "text": "Second"}]}' + "\n```"]

    def handler(request):
        seen.append(json.loads(request.content))
        return _completion(answers[len(seen) - 1])

    result = _vision(handler, "page", layout_prompt="Page JSON").parse(
        ParseRequest(_pdf(tmp_path, "one", "two"), "pdf", dpi=72, page_count=2))
    assert len(seen) == 2 and _asked(seen[0])[0]["text"] == "Page JSON"
    assert _asked(seen[0])[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert [(e["page"], e["category"], e["content"]["text"]) for e in result.elements] == [
        (1, "heading2", "Title"), (1, "paragraph", "Body"), (1, "table", "A B"), (2, "paragraph", "Second")]
    assert "<th>A</th>" in result.elements[2]["content"]["html"] and "coordinates" not in result.elements[0]
    assert not result.failed and not result.unavailable


@pytest.mark.parametrize("answer", [
    "not json", "[]", '{"elements": "x"}', '{"elements": [{"category": "banner", "text": "x"}]}',
    '{"elements": [{"category": "table", "text": "x"}]}',  # a table without its html
    '{"elements": [{"category": "paragraph", "text": 5}]}', '{"elements": [5]}',
])
def test_a_page_answer_that_is_not_the_contracts_format_is_a_page_not_read_and_nothing_is_guessed(tmp_path, answer):
    result = _vision(lambda request: _completion(answer), "page").parse(
        ParseRequest(_pdf(tmp_path, "one"), "pdf", page_count=1))
    assert result.failed == {1} and result.elements == []


def test_a_page_answer_cut_short_is_left_unconfirmed_to_be_read_again(tmp_path):
    answers = iter([_completion(PAGE_ONE), _completion('{"elements": [{"cat', "length")])
    result = _vision(lambda request: next(answers), "page").parse(
        ParseRequest(_pdf(tmp_path, "one", "two"), "pdf", page_count=2))
    assert result.unavailable == {2} and not result.failed and {e["page"] for e in result.elements} == {1}


def test_the_page_reader_takes_a_pdf_or_an_image_file_only(tmp_path):
    with pytest.raises(IndexerError) as error:
        _vision(lambda request: _completion("{}"), "page").parse(ParseRequest(_image(tmp_path, "txt"), "txt"))
    assert error.value.code == "PARSER_FORMAT_UNSUPPORTED"


def _vlm_world(models):
    models.service.put_provider(provider("llm", base_url="https://llm.example/v1"), credential="sk-llm")
    models.service.put_model(model("vlm-1", "llm", model_type="vlm", provider_model_name="gpt-vision"))
    put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "vlm-1", [], ADMIN, None)
    put_task_default(models.service, TaskType.OCR, "vlm-1", [], ADMIN, None)

    def reply(request):
        import json
        prompt = json.loads(request.content)["messages"][0]["content"][0]["text"]
        if prompt.startswith("Transcribe"):
            return 200, {"choices": [{"message": {"content": "vision stamp"}, "finish_reason": "stop"}]}
        return 200, {"choices": [{"message": {"content": PAGE_ONE}, "finish_reason": "stop"}]}

    models.http.handlers["/chat/completions"] = reply


vision = implementations(**dict(zip(("memory", "postgres"), registry_worlds(_vlm_world), strict=True)))


def _completions(w):
    import json
    return [json.loads(request.content)["messages"][0]["content"][0]["text"][:10]
            for request in w.models.http.requests if request.url.path.endswith("/completions")]


def test_one_vision_model_reads_pages_as_the_whole_document_parser_and_images_as_the_image_parser(vision):
    w = vision
    data = with_image(pdf_bytes("one"), 1, box=(72, 400, 200, 100))
    by_default = w.upload(data, name="r.pdf").document_id
    w.run()
    assert _completions(w) == ["Transcribe"]  # only the image: the text is read from the source
    texts = [element.text for element in w.stores.models.list_elements(by_default, 1).items if element.text]
    assert "vision stamp" in texts and "one" in texts
    whole = w.upload(data, name="r2.pdf", page_ocr={"whole_document": True}, allow_duplicate=True).document_id
    w.run()
    # the page by the whole-document parser; its text-page's drawn image is still the image parser's (a page read does
    # not read the text inside a picture), unless the pages are all forced to OCR (then the page read is the image read)
    assert _completions(w)[1:] == ["You read o", "Transcribe"]
    texts = [element.text for element in w.stores.models.list_elements(whole, 1).items if element.text]
    assert {"Title", "Body", "vision stamp"} <= set(texts)
    view = w.ingestion.control.status(context(USER), whole)
    assert view.reading.page_ocr["whole_document"] is True and view.reading.page_ocr["parser"]["model"]["model_id"] == "vlm-1"


def test_the_vision_model_registers_for_both_tasks_with_its_declared_settings_and_no_forced_ocr(tmp_path):
    models = make_world(tmp_path)
    models.service.put_provider(provider("llm", base_url="https://llm.example/v1"), credential="sk")
    models.service.put_model(model("vlm-1", "llm", model_type="vlm", settings={"layout_prompt": "x", "ocr_prompt": "y"}))
    assert [item.model_id for item in models.service.options(TaskType.OCR)] == ["vlm-1"]
    assert [item.model_id for item in models.service.options(TaskType.LAYOUT_ANALYSIS)] == ["vlm-1"]
    with pytest.raises(ModelError):  # a key the adapter does not declare for this type
        models.service.put_model(model("vlm-2", "llm", model_type="vlm", settings={"mode": "x"}))
    put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "vlm-1", [], ADMIN, None, page_ocr=PageOcr(dpi=200))
    with pytest.raises(ModelError) as error:  # it always reads the picture: there is no forced OCR to ask for
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "vlm-1", [], ADMIN,
                                        models.service.task_default(TaskType.LAYOUT_ANALYSIS).updated_at,
                                        page_ocr=PageOcr(ocr="force"))
    assert error.value.code == "CAPABILITY_UNAVAILABLE"


def test_a_model_of_the_wrong_type_is_told_as_that_before_the_page_ocr_is_judged(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    with pytest.raises(ModelError) as error:
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "ocr-1", [], ADMIN, None,
                                        page_ocr=PageOcr(ocr="force"))
    assert error.value.code == "MODEL_TYPE_MISMATCH"


def test_a_page_is_rendered_within_the_pixel_and_byte_limits_whatever_size_it_declares(tmp_path):
    import io

    from indexer.parsing import openai_vision_adapter as vision
    from PIL import Image
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(14400, 14400)  # a crafted page size: at 600 dpi its bitmap would be tens of gigabytes
    path = tmp_path / "big.pdf"
    with path.open("wb") as stream:
        writer.write(stream)
    import pypdfium2
    with pypdfium2.PdfDocument(str(path)) as document:
        png = vision.OpenAIVisionPageReader._render(document[0], 600)
    with Image.open(io.BytesIO(png)) as image:
        assert image.width * image.height <= vision.MAX_PIXELS * 1.01 and len(png) <= vision.MAX_IMAGE_BYTES


def test_the_page_reader_stops_when_the_unit_ran_out_of_time_instead_of_asking_for_the_pages_left(tmp_path):
    import time
    seen = []

    def slow(request):
        seen.append(1)
        time.sleep(0.6)
        return _completion(PAGE_ONE)

    with pytest.raises(IndexerError) as error:
        _vision(slow, "page").parse(ParseRequest(_pdf(tmp_path, "a", "b", "c"), "pdf", page_count=3, timeout_seconds=0.5))
    assert error.value.code == "PROVIDER_TIMEOUT" and len(seen) == 1


def test_the_page_reader_reads_an_image_file_as_its_one_page(tmp_path):
    result = _vision(lambda request: _completion(PAGE_ONE), "page").parse(
        ParseRequest(_image(tmp_path), "png", page_count=1))
    assert {element["page"] for element in result.elements} == {1} and not result.failed


def test_a_model_whose_dpi_is_for_forced_ocr_is_given_it_only_with_the_pages_forced_to_ocr(tmp_path):
    from types import SimpleNamespace

    from indexer.contract.common import DataPolicy
    from indexer.contract.model_registry import PageOcrSupport
    from indexer.ingestion.routes.layout import LayoutUnit, read_unit
    from indexer.model_gateway.adapters.catalog import SPECS

    assert SPECS["upstage"].page_ocr[ModelType.DOCUMENT_PARSER].dpi_with_forced_ocr_only  # Document Parse
    assert not SPECS["openai_compatible"].page_ocr[ModelType.VLM].dpi_with_forced_ocr_only  # renders every page itself
    document = SimpleNamespace(document_id="d", data_policy=DataPolicy(external_transfer="allowed", policy_version="p"),
                               model_selection=None)
    for support, expected in ((PageOcrSupport(forced_ocr=True, dpi_range=(50, 600), dpi_with_forced_ocr_only=True),
                               {"auto": None, "force": 200}),
                              (PageOcrSupport(dpi_range=(50, 600)), {"auto": 200, "force": 200})):
        for ocr, dpi in expected.items():
            seen = []
            adapter = SimpleNamespace(page_ocr_support=support,
                                      parser=lambda seen=seen: SimpleNamespace(parse=lambda request: seen.append(request.dpi)))
            gateway = SimpleNamespace(invoke=lambda call, operation, adapter=adapter: operation(adapter))
            try:
                read_unit(gateway, document, LayoutUnit("pages-1-1", (1,), ocr=ocr, dpi=200), b"x", "pdf",
                          timeout_seconds=1, call=SimpleNamespace(send=lambda: None))
            except AttributeError:
                pass  # the fake reader answers nothing: the request was made, which is what is looked at
            assert seen == [dpi], (support, ocr)


def test_a_filtered_or_refused_vision_answer_is_not_a_reading_of_the_image(tmp_path):
    for message, finish in (({"content": None, "refusal": "I cannot"}, "stop"), ({"content": ""}, "content_filter")):
        body = {"choices": [{"message": message, "finish_reason": finish}]}
        assert _vision(lambda request, body=body: httpx.Response(200, json=body)).parse(
            ParseRequest(_image(tmp_path), "png")).incomplete


def test_the_operator_default_cannot_say_whether_the_whole_document_parser_is_used(tmp_path):
    models = make_world(tmp_path)
    _register(models)
    with pytest.raises(ModelError) as error:
        put_task_default(models.service, TaskType.LAYOUT_ANALYSIS, "parser-1", [], ADMIN,
                                        models.service.task_default(TaskType.LAYOUT_ANALYSIS).updated_at,
                                        page_ocr=PageOcr(whole_document=True))
    assert error.value.code == "INVALID_REQUEST"


def test_a_reasoning_model_answer_with_extra_fields_reads_the_text_and_not_the_reasoning(tmp_path):
    """The shape such a server answers with (an OpenAI-compatible server for a reasoning model): leading blank lines, a
    `reasoning_content` next to the `content`, the refusal only inside `provider_specific_fields`, and reasoning tokens
    counted in the usage. The words are placeholders."""
    body = {"id": "chatcmpl-1", "model": "reasoning-model", "object": "chat.completion", "choices": [{
        "finish_reason": "stop", "index": 0, "message": {
            "content": "\n\nAlpha box\nBeta box\n\nline one\nline two\nGamma",
            "role": "assistant",
            "reasoning_content": "The user wants a transcription of all text in the image.",
            "provider_specific_fields": {"refusal": None, "reasoning": "The user wants a transcription."}}}],
        "usage": {"completion_tokens": 288, "prompt_tokens": 2781, "completion_tokens_details": {"reasoning_tokens": 35}}}
    result = _vision(lambda request: httpx.Response(200, json=body)).parse(ParseRequest(_image(tmp_path), "png"))
    [element] = result.elements
    assert element["content"]["text"] == "Alpha box\nBeta box\n\nline one\nline two\nGamma"
    assert "user wants" not in element["content"]["text"] and not result.incomplete
