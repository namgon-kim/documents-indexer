"""Upload format detection (contract 2.4, 3.15), pre-inspection unit lists (3.2) and the gateway assessor
(`TaskType.security_assessment`, 1.10/3.13) over a mock HTTP provider."""
import io
import json
import zipfile

import pytest
from indexer.contract.common import DataPolicy
from indexer.contract.model_refs import TaskType
from indexer.contract.values import SourceRange
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.formats import detect_format
from indexer.security import AssessmentRequest, assessment_value, make_item
from indexer.security.gateway_assessor import GatewayAssessor, require_content
from indexer.security.service import parse_output
from openpyxl import Workbook
from pptx import Presentation

from tests.support.ingestion import BASE, docx_bytes, memory_world
from tests.support.models import ALLOWED, make_world, model, provider
from tests.support.store_data import ADMIN


def _detect(tmp_path, data: bytes, name: str):
    path = tmp_path / "body"
    path.write_bytes(data)
    return detect_format(path, name)


def test_format_detection_matches_name_and_content(tmp_path):
    assert _detect(tmp_path, docx_bytes("x"), "a.DOCX").format == "docx"
    assert _detect(tmp_path, "본문".encode(), "a.md").media_type == "text/markdown"
    assert _detect(tmp_path, b"\x89PNG\r\n\x1a\n...", "a.png").format == "png"
    cases = [(b"PK\x03\x04garbage", "a.xlsx", "INVALID_FORMAT"), (b"a\x00b", "a.txt", "INVALID_FORMAT"),
             (b"%PDF-1.7", "a.png", "INVALID_FORMAT"), (b"x", "a.html", "INVALID_FORMAT")]
    for data, name, code in cases:
        with pytest.raises(IngestionError) as error:
            _detect(tmp_path, data, name)
        assert error.value.code == code
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w/>")
        archive.writestr("../evil", "x")
    with pytest.raises(IngestionError) as error:
        _detect(tmp_path, buffer.getvalue(), "a.docx")
    assert error.value.code == "INVALID_FORMAT"


def test_archive_limit_is_checked_before_opening(tmp_path, monkeypatch):
    monkeypatch.setattr("indexer.ingestion.formats.MAX_ARCHIVE_ENTRIES", 3)
    with pytest.raises(IngestionError) as error:
        _detect(tmp_path, docx_bytes("x"), "a.docx")
    assert error.value.code == "ARCHIVE_LIMIT"


class _Request:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path

    def getfixturevalue(self, name):
        return self.tmp_path


def test_xlsx_and_pptx_units_come_from_pre_inspection_including_empty_ones(tmp_path):
    w = memory_world(_Request(tmp_path))
    workbook = Workbook()
    workbook.active.title = "요약"
    workbook.active["A1"], workbook.active["B1"] = "항목", "값"
    workbook.active["A2"], workbook.active["B2"] = "매출", 10
    workbook.create_sheet("빈 시트")
    buffer = io.BytesIO()
    workbook.save(buffer)
    xlsx = w.upload(buffer.getvalue(), name="book.xlsx").document_id
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "발표 제목"
    deck.slides.add_slide(deck.slide_layouts[6])  # a slide without text
    buffer = io.BytesIO()
    deck.save(buffer)
    pptx = w.upload(buffer.getvalue(), name="deck.pptx").document_id
    w.run()
    sheets = w.stores.documents.list_source_units(xlsx)
    assert [(unit.unit_kind, unit.label) for unit in sheets] == [("sheet", "요약"), ("sheet", "빈 시트")]
    assert [unit.unit_kind for unit in w.stores.documents.list_source_units(pptx)] == ["slide", "slide"]
    assert w.phase(xlsx) == w.phase(pptx) == "basic_published"
    coverage = w.stores.security.get_state(xlsx).assessment_coverage
    assert coverage.state == "partial"  # the empty sheet has nothing to assess
    assert coverage.unconfirmed_ranges[0].source_unit_ids == [sheets[1].source_unit_id]
    # every slide carries at least its native label, so each slide is one assessed processing unit
    assert w.stores.security.get_state(pptx).assessment_coverage.state == "complete"
    # the deck is judged once, as one document version (3.13 #51)
    assert len([call for call in w.assessor.calls if call.document_id == pptx]) == 1


def _item(text):
    source_range = SourceRange(document_id="d1", source_unit_ids=["u1"])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text))


def _request(*items, request_policy=None):
    return AssessmentRequest(document_id="d1", trigger="upload" if request_policy is None else "query",
                             items=tuple(items), document_policy=DataPolicy(external_transfer="allowed",
                                                                            policy_version="p1"),
                             request_policy=request_policy, base_instructions=BASE, additional_instructions="추가",
                             criteria=None, run_id="r1" if request_policy else None)


POLICIES = {"d1": ALLOWED}  # the source document's stored policy


@pytest.fixture
def model_world(tmp_path):
    w = make_world(tmp_path)
    w.service.put_provider(provider("ext"), credential="sk-test")
    w.service.put_model(model("sec-1", "ext", capabilities=["text_generation", "structured_output"]))
    w.service.put_task_default(TaskType.SECURITY_ASSESSMENT, "sec-1", [], ADMIN, None)
    return w


def test_gateway_assessor_calls_the_security_model_and_returns_its_output(model_world):
    answer = {"classification": "sensitive", "confidence": 0.7,
              "findings": [{"category": "personal", "reason": "id number", "item_indexes": [0]}]}
    model_world.http.responses["/chat/completions"] = [
        (200, {"choices": [{"message": {"content": json.dumps(answer)}}]})]
    reply = GatewayAssessor(model_world.gateway(POLICIES))(_request(_item("주민번호 있음")))
    assert reply.status == "output" and reply.model.model.model_id == "sec-1"
    # the reply is gathered per item from its units' results (#61 review N05): the same result and ground
    output = parse_output(reply.output, 1)
    assert (output.classification, output.confidence) == ("sensitive", 0.7)
    assert [(finding.category, finding.item_indexes) for finding in output.findings] == [("personal", [0])]
    sent = json.loads(model_world.http.requests[-1].content)
    assert "(base instructions)" in sent["messages"][0]["content"] and "추가" in sent["messages"][0]["content"]
    assert json.loads(sent["messages"][1]["content"])["items"][0]["content"] == "주민번호 있음"


def test_gateway_assessor_failures_and_missing_models(model_world):
    model_world.http.responses["/chat/completions"] = [(503, {"error": "down"})]
    reply = GatewayAssessor(model_world.gateway(POLICIES))(_request(_item("본문")))
    assert reply.status == "failed" and reply.error.code == "DEPENDENCY_UNAVAILABLE"
    denied = DataPolicy(external_transfer="denied", policy_version="p2")
    reply = GatewayAssessor(model_world.gateway(POLICIES))(_request(_item("본문"), request_policy=denied))
    assert reply.status == "no_model" and reply.request_only  # only the question's own policy blocks it
    model_world.http.responses["/chat/completions"] = [(200, {"choices": [{"message": {"content": "not json"}}]})]
    assert GatewayAssessor(model_world.gateway(POLICIES))(_request(_item("본문"))).output is None
    calls = len(model_world.http.requests)
    reply = GatewayAssessor(model_world.gateway(POLICIES))(_request(_item("")))
    assert reply.status == "failed" and reply.error.code == "SECURITY_CONTENT_UNAVAILABLE"
    assert len(model_world.http.requests) == calls  # nothing sent
    assert require_content(lambda request: 1 / 0)(_request(_item(" "))).status == "failed"
