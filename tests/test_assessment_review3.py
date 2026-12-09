"""#61 third review (R02-2, R09-2, R09-3, N01, N02): generated representations as targets, the table context a
model input needs whatever its split, one check of model outputs, and results applied per assessed item."""
from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_security_service import FakeGateway, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N01 ---------------------------------------------------------------------------------------------------------

def test_n01_every_split_call_is_checked_like_a_single_reply():
    from indexer.security.gateway_assessor import _combined

    valid = {"classification": "general", "confidence": 0.8, "findings": []}
    assert _combined([({"classification": "general", "confidence": "invalid", "findings": []}, [0]),
                      (valid, [1])], 2) is None
    assert _combined([({"classification": "general", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [1]}]}, [0]), (valid, [1])], 2) is None  # outside its call
    assert _combined([(valid, [0])], 2) is None  # an item without any result
    combined = _combined([({"classification": "sensitive", "confidence": 0.9, "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0], "confidence": None}]}, [0]), (valid, [1])], 2)
    assert combined == {"classification": "sensitive", "confidence": 0.8,
                        "items": [{"index": 0, "classification": "sensitive", "confidence": 0.9},
                                  {"index": 1, "classification": "general", "confidence": 0.8}],
                        "findings": [{"category": "c", "reason": "r", "item_indexes": [0], "confidence": None,
                                      "classification": None}]}


def test_n01_an_invalid_split_output_is_a_failed_assessment(stores):
    """Split or not, an output outside the format is the same failure (recorded, needs approval)."""
    from indexer.security import AssessorReply

    register(stores)
    reply = AssessorReply(status="output", output={"classification": "general", "confidence": "invalid",
                                                   "findings": []})
    service(stores, FakeGateway(reply)).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"


# --- N02 ---------------------------------------------------------------------------------------------------------

def _query(svc, *items, run_id="r1"):
    from tests.test_security_service import context

    return svc.ensure_assessed("d1", list(items), "query", context(USER), generation=1, run_id=run_id).statuses


def _published(stores):
    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)


def test_n02_an_item_is_provided_on_its_own_result_whatever_its_batch(stores):
    """A general item called with a sensitive one is provided; only the sensitive one is refused, and only it is
    remembered as refused for the run."""
    from tests.test_assessment_review import MarkerGateway

    _published(stores)
    gateway = MarkerGateway()
    svc = service(stores, gateway)
    product, personal = para("u2", 1, "제품 설명"), para("u2", 2, "기밀 개인정보")
    assert _query(svc, product, personal) == ("provisionable", "withheld") and len(gateway.calls) == 1
    recorded = stores.security.list_assessments("d1")[-1]
    assert [item.content_hash for item in recorded.target.items] == [product.content_hash]  # only general data
    assert _query(svc, product, personal) == ("provisionable", "withheld") and len(gateway.calls) == 1


def test_n02_items_sensitive_only_together_are_restricted_together(stores):
    from indexer.security import AssessorReply

    _published(stores)
    together = AssessorReply(status="output", output={
        "classification": "sensitive", "confidence": 0.9,
        "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "general"},
                  {"index": 2, "classification": "general"}],
        "findings": [{"category": "combination", "reason": "r", "item_indexes": [0, 1],
                      "classification": "sensitive"}]})
    name, number, other = para("u2", 1, "성명"), para("u2", 2, "번호"), para("u2", 3, "무관한 내용")
    assert _query(service(stores, FakeGateway(together)), name, number, other) == (
        "withheld", "withheld", "provisionable")


def test_n02_an_upload_records_each_items_own_classification(stores):
    """One call, one record per classification: the approval rests on the sensitive items' record only."""
    from tests.test_assessment_review import MarkerGateway

    register(stores)
    product, personal = para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")
    service(stores, MarkerGateway()).assess("d1", [product, personal], trigger="upload", requested_by=USER)
    records = {record.classification: record for record in stores.security.list_assessments("d1")}
    assert set(records) == {"general", "sensitive"}
    assert [item.content_hash for item in records["sensitive"].target.items] == [personal.content_hash]
    state = stores.security.get_state("d1")
    assert state.approval_state == "pending" and state.approval_basis_assessment_ids == [
        records["sensitive"].assessment_id]


def test_n02_a_batch_result_without_item_results_is_not_taken_for_its_items(stores):
    from indexer.security import AssessorReply

    register(stores)
    batch_only = AssessorReply(status="output", output={"classification": "general", "findings": []})
    service(stores, FakeGateway(batch_only)).assess(
        "d1", [para("u1", 1, "가"), para("u1", 2, "나")], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"


def test_n02_a_resumed_reassessment_finds_the_records_of_each_classification(stores):
    from tests.test_assessment_review import MarkerGateway

    register(stores)
    items = [para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")]
    service(stores, MarkerGateway()).assess("d1", items, trigger="upload", requested_by=USER)
    first = MarkerGateway()
    service(stores, first).assess("d1", items, trigger="reprocess", requested_by=USER, reassessment_id="job-1")
    again = MarkerGateway()
    service(stores, again).assess("d1", items, trigger="reprocess", requested_by=USER, reassessment_id="job-1")
    assert len(first.calls) == 1 and again.calls == []
    assert len(stores.security.list_assessments("d1")) == 4  # two classifications, twice (upload, re-assessment)


# --- R02-2 -------------------------------------------------------------------------------------------------------

def test_r02_2_summaries_of_one_section_are_told_apart_by_what_they_were_made_from(stores):
    """A long section's part summaries and the summary combining them share kind, section and range: each is the
    target its representation is (the elements it was made from). The same range summarized again is the same
    target with new content, and records of different parts never replace each other."""
    from types import SimpleNamespace

    from indexer.contract.values import AssessmentSubject, SourceLocation
    from indexer.security.elements import generated_text_item
    from indexer.security.rules import valid_assessments
    from indexer.store.security.interface import identity_key

    register(stores)
    anchor = SimpleNamespace(document_id="d1", source_locations=[
        SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="whole_file")])
    AssessmentSubject(kind="generated", representation_kind="section_summary")  # recorded before R02-2: reads
    first = generated_text_item(anchor, "기밀 첫 부분 요약", "section_summary", "s1", ["e1", "e2"])
    second = generated_text_item(anchor, "둘째 부분 요약", "section_summary", "s1", ["e3"])
    combined = generated_text_item(anchor, "통합 요약", "section_summary", "s1", ["e1", "e2", "e3"])
    again = generated_text_item(anchor, "다시 만든 첫 부분 요약", "section_summary", "s1", ["e1", "e2"])
    assert len({identity_key(item) for item in (first, second, combined)}) == 3
    assert identity_key(again) == identity_key(first) and again.content_hash != first.content_hash
    from tests.test_assessment_review import MarkerGateway

    svc = service(stores, MarkerGateway())
    svc.assess("d1", [first], trigger="upload", requested_by=USER)
    svc.assess("d1", [second, combined], trigger="upload", requested_by=USER)
    records = stores.security.list_assessments("d1")
    sensitive = [record for record in records if record.classification == "sensitive"]
    assert sensitive and sensitive[0] in valid_assessments(records)  # the combined summary replaces nothing
    assert sensitive[0].assessment_id in stores.security.get_state("d1").approval_basis_assessment_ids


def test_r02_2_the_summaries_a_read_provides_are_the_targets_publish_assessed(request):
    """A section longer than one summarization call gets part summaries and a combining summary; each is its own
    target, assessed when the publication was made, and the overview read checks exactly those targets."""
    import io

    from docx import Document as DocxDocument
    from indexer.contract.tools import ReadInput
    from indexer.search.overview import INPUT_CHARS
    from indexer.store.security.interface import identity_key
    from indexer.tools.read import read_overview

    from tests.test_overview_completeness import _publish, _scope, _world

    book = DocxDocument()
    book.add_heading("교육혁신 계획", level=1)
    book.add_heading("긴 절", level=2)
    for index in range(INPUT_CHARS // 300 * 3):  # paragraphs of about 300 characters, three calls' worth
        book.add_paragraph(f"{index}번 과제: " + "교육 과정을 개편한다. " * 25)
    data = io.BytesIO()
    book.save(data)
    world = _world(request)
    document_id = _publish(world, data.getvalue())
    stores = world.stores
    run = read_overview(stores.models, stores.publication, _scope(world),
                        ReadInput(mode="overview", document_ids=[document_id]))
    summaries = [item for item in run.items if item.generated and item.content["kind"] == "section_summary"]
    targets = [item.assess[0] for item in summaries]
    assert len(targets) >= 3  # parts and the combination
    assert len({identity_key(target) for target in targets}) == len(targets)
    assert all(world.ingestion.security.assessed(document_id, targets))


# --- R09-2, R09-3 ------------------------------------------------------------------------------------------------

def _cell(row, col, text, header=False, raw=None, col_span=1):
    from indexer.security.elements import TableCell

    return TableCell(row, col, 1, col_span, text, raw, header)


def _blocks(cells):
    from indexer.contract.values import SourceLocation
    from indexer.security.elements import table_block_items

    return table_block_items(SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet"), "e1", cells)


def _parts(item, budget):
    from indexer.security.gateway_assessor import _byte_size, _item_parts

    parts = _item_parts(item.content, budget)
    assert all(_byte_size(part) <= budget for part in parts)  # context and data together within the input
    return parts


def test_r09_2_every_part_of_a_split_block_carries_its_headers():
    """The first block holds its own header row; split for the model input, every part still has it (no block
    is handled apart), and every value reaches the model once."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    cells = [_cell(0, 0, "계좌번호", True)] + [_cell(row, 0, f"{row:013d}") for row in range(1, TABLE_BLOCK_ROWS)]
    [first] = _blocks(cells)
    parts = _parts(first, 300)
    assert len(parts) > 2 and all(part.startswith("[column header] 0,0: 계좌번호") for part in parts)
    values = [line for part in parts for line in part.splitlines() if not line.startswith("[")]
    assert values == [f"{row},0: {row:013d}" for row in range(1, TABLE_BLOCK_ROWS)]


def test_r09_3_the_headers_in_force_are_the_nearest_band_above_never_all_seen():
    """A second header band (a table whose columns change, a header repeated per page) replaces the first for the
    rows below it: a block's context and a part's headers are the band in force, never every header seen."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    cells = [_cell(0, 0, "성명", True), _cell(0, 1, "주민번호", True)]
    cells += [_cell(row, col, f"v{row}") for row in range(1, 30) for col in (0, 1)]
    cells += [_cell(30, 0, "품목", True), _cell(30, 1, "수량", True)]
    cells += [_cell(row, col, f"w{row}") for row in range(31, TABLE_BLOCK_ROWS + 5) for col in (0, 1)]
    first, second = _blocks(cells)
    assert [cell[4] for cell in second.content["context"]] == ["품목", "수량"]
    for part in _parts(first, 600):
        headers = [line for line in part.splitlines() if line.startswith("[column header]")]
        rows = {int(line.split(",")[0]) for line in part.splitlines() if not line.startswith("[")}
        if rows and min(rows) > 30:
            assert all("성명" not in line and "주민번호" not in line for line in headers)


def test_r09_3_a_row_too_large_is_cut_by_columns_each_with_its_headers():
    """Wide headers larger than the input: a row is cut into groups of columns, each part with the column headers
    of its own columns and the row's header, within the input."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    cells = [_cell(0, 0, "구분", True)] + [_cell(0, col, f"{col}열 " + "머리글" * 20, True) for col in range(1, 9)]
    for row in range(1, TABLE_BLOCK_ROWS + 3):
        cells += [_cell(row, 0, f"행{row}", True)] + [_cell(row, col, f"값{row}-{col}") for col in range(1, 9)]
    later = _blocks(cells)[1]
    parts = _parts(later, 512)
    for part in parts:
        lines = part.splitlines()
        values = [line for line in lines if not line.startswith("[")]
        for line in values:
            row, col = (int(value) for value in line.split(":")[0].split(","))
            assert any(header.startswith(f"[column header] 0,{col}:") for header in lines)
            assert f"[row header] {row},0: 행{row}" in lines


def test_r09_3_a_merged_header_applies_to_every_column_it_covers():
    cells = [_cell(0, 0, "연락처", True, col_span=2)] + [_cell(1, 0, "010"), _cell(1, 1, "1234")]
    [block] = _blocks(cells)
    for budget in (40, 60):
        for part in _parts(block, budget):
            assert part.startswith("[column header] 0,0: 연락처")


def test_r09_3_a_call_refused_as_too_long_is_sent_again_smaller_and_ends():
    import json
    from types import SimpleNamespace

    import httpx
    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.security import AssessmentRequest, BaseInstructions
    from indexer.security.gateway_assessor import GatewayAssessor

    from tests.test_assessment_review import para

    def too_long():
        request = httpx.Request("POST", "http://model/chat/completions")
        response = httpx.Response(400, request=request, text="maximum context length exceeded")
        return httpx.HTTPStatusError("too long", request=request, response=response)

    class Gateway:
        def __init__(self, limit):
            self.limit, self.sizes = limit, []

        def decide(self, call):
            return SimpleNamespace(model=SimpleNamespace(settings={}))

        def run(self, decision, call, operation):
            return operation(self)

        def complete(self, payload, timeout):
            items = json.loads(payload["messages"][1]["content"])["items"]
            size = sum(len(item["content"].encode()) for item in items)
            self.sizes.append(size)
            if size > self.limit:
                raise too_long()
            return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(
                {"classification": "general", "findings": [],
                 "items": [{"index": index, "classification": "general"} for index in range(len(items))]})}}]},
                usage=None)

    request = AssessmentRequest(document_id="d1", trigger="upload", items=(para("u1", 1, "낱말 " * 2000),),
                                document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                                request_policy=None, base_instructions=BaseInstructions("b", "base"),
                                additional_instructions=None,
                                criteria=SecurityAssessmentCriteria(base_version="b",
                                                                    additional_instructions_version=None))
    fitting = Gateway(limit=3000)
    assert GatewayAssessor(fitting)(request).status == "output"
    refused = [size for size in fitting.sizes if size > 3000]
    assert refused and fitting.sizes[len(refused):] and all(size <= 3000 for size in fitting.sizes[len(refused):])
    never = Gateway(limit=10)  # no call can ever fit: it ends as a failure, not a loop
    assert GatewayAssessor(never)(request).status == "failed" and len(never.sizes) < 20


def test_r09_3_a_header_row_beyond_the_input_is_cut_not_dropped():
    cells = [_cell(0, col, f"{col}번 " + "긴머리글 " * 20, True) for col in range(4)] + [_cell(1, 0, "값")]
    [block] = _blocks(cells)
    text = " ".join(_parts(block, 512))
    assert all(f"{col}번" in text for col in range(4)) and "1,0: 값" in text

