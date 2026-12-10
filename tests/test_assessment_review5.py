"""#61 fifth review (N05–N08): what is assessed (the target), what is judged together (the judgment unit), how
units go to the model (calls) and when a target is assessed are kept apart — so a result never depends on how a
request was split, concurrent callers never assess the same item at once, a row is read with every header and
merged cell that applies to it, and a model output means one thing."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import MarkerGateway, para
from tests.test_security_service import FakeGateway, context, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


# --- N05: a result never depends on the calls ---------------------------------------------------------------------

class UnitModel:
    """A model gateway judging each unit it gets on its own content: sensitive when it holds "주민번호"."""

    def __init__(self, context_tokens=None):
        self.settings = {"context_tokens": context_tokens, "max_output_tokens": 200} if context_tokens else {}
        self.calls = []

    def decide(self, call):
        return SimpleNamespace(model=SimpleNamespace(settings=self.settings))

    def run(self, decision, call, operation):
        return operation(self)

    def complete(self, payload, timeout):
        units = json.loads(payload["messages"][1]["content"])["items"]
        self.calls.append(units)
        marked = ["주민번호" in unit["content"] for unit in units]
        output = {"classification": "sensitive" if any(marked) else "general", "confidence": 0.9,
                  "items": [{"index": index, "classification": "sensitive" if flag else "general",
                             "confidence": 0.9} for index, flag in enumerate(marked)],
                  "findings": [{"category": "personal", "reason": "r", "item_indexes": [index],
                                "classification": "sensitive"} for index, flag in enumerate(marked) if flag]}
        return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(output)}}]}, usage=None)


def _request(*items):
    from indexer.contract.ingestion import SecurityAssessmentCriteria
    from indexer.security import AssessmentRequest, BaseInstructions

    return AssessmentRequest(document_id="d1", trigger="upload", items=items,
                             document_policy={"external_transfer": "allowed", "policy_version": "p1"},
                             request_policy=None, base_instructions=BaseInstructions("b", "base"),
                             additional_instructions=None,
                             criteria=SecurityAssessmentCriteria(base_version="b", additional_instructions_version=None))


def _cell(row, col, text, header=False, *, row_span=1, col_span=1, raw=None):
    from indexer.security.elements import TableCell

    return TableCell(row, col, row_span, col_span, text, raw, header)


def _blocks(cells):
    from indexer.contract.values import SourceLocation
    from indexer.security.elements import table_block_items

    return table_block_items(SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet"), "e1", cells)


def _per_item(reply, count):
    from indexer.security.service import parse_output, result_groups

    return [(str(classification), indexes) for classification, indexes in
            result_groups(parse_output(reply.output, count), count)]


def test_n05_a_table_is_judged_the_same_in_one_call_or_many():
    """The reproduction: a header and the value it names, judged together or in calls of a few rows, give the same
    result — every row is one unit carrying its header, and no call cuts a unit."""
    from indexer.security.gateway_assessor import GatewayAssessor

    cells = [_cell(0, 0, "성명", True), _cell(0, 1, "주민번호", True)]
    cells += [cell for row in range(1, 40) for cell in (_cell(row, 0, f"이름{row}"), _cell(row, 1, f"{row:013d}"))]
    [block] = _blocks(cells)
    caption = para("u1", 9, "표 설명")
    whole, split = UnitModel(), UnitModel(context_tokens=1200)
    one = GatewayAssessor(whole)(_request(caption, block))
    many = GatewayAssessor(split)(_request(caption, block))
    assert len(whole.calls) == 1 and len(split.calls) > 2
    assert _per_item(one, 2) == _per_item(many, 2) == [("general", [0]), ("sensitive", [1])]
    # the same units, each whole: the block larger than a call goes in parts of whole rows, and a part judged
    # sensitive settles it (#61 review N05-1: the combination across its parts can only be more restrictive)
    assert "\n".join(unit["content"] for call in split.calls for unit in call) == \
        "\n".join(unit["content"] for call in whole.calls for unit in call)


def test_n05_a_finding_on_several_items_is_never_a_result(stores):
    """A combination across items is not a ground (an item is one target, the scope of a judgment: #61 review
    N05-1): such an output is invalid however the items were called, recorded as a failed assessment that needs
    approval."""
    from indexer.security import AssessorReply

    register(stores)
    combined = AssessorReply(status="output", output={
        "classification": "sensitive", "confidence": 0.9,
        "items": [{"index": 0, "classification": "sensitive"}, {"index": 1, "classification": "sensitive"}],
        "findings": [{"category": "c", "reason": "r", "item_indexes": [0, 1], "classification": "sensitive"}]})
    service(stores, FakeGateway(combined)).assess("d1", [para("u1", 1, "성명"), para("u1", 2, "번호")],
                                                  trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert record.execution_status == "failed" and record.error.code == "SECURITY_OUTPUT_INVALID"


# --- N06: a lease per item, and the run's own refusal ----------------------------------------------------------------

def _published(stores):
    register(stores)
    service(stores, FakeGateway()).assess("d1", [para("u1", 1, "본문")], trigger="upload", requested_by=USER)


def test_n06_overlapping_batches_never_assess_the_same_item_twice(stores):
    """Another caller holds one item of this caller's batch: this caller assesses only the other item and takes
    the held one from the other caller's record — however the two batches were composed."""
    from indexer.store.security.interface import item_lease_key

    _published(stores)
    shared, own = para("u2", 1, "공유 문단"), para("u2", 2, "다른 문단")
    key = ("d1", item_lease_key(shared))
    other = stores.security.assessment_leases.acquire(key, "other-caller", timedelta(minutes=5))
    other_service = service(stores, FakeGateway("general"))

    def finish_other(seconds):
        from tests.test_security_service import _run

        [record] = other_service._run_assessor(_run(other_service, stores), other_service._target(1, [shared]),
                                               [shared])
        other_service.record(record, fencing_tokens=[other.fencing_token])
        stores.security.assessment_leases.release(key, other.fencing_token)

    gateway = MarkerGateway()
    check = service(stores, gateway, wait=finish_other).ensure_assessed(
        "d1", [shared, own], "direct_read", context(USER), generation=1)
    assert check.statuses == ("provisionable", "provisionable")
    assert [[entry.content_hash for entry in request.items] for request in gateway.calls] == [[own.content_hash]]


def test_n06_an_item_whose_lease_another_caller_keeps_is_incomplete_and_retryable(stores):
    from indexer.store.security.interface import item_lease_key

    _published(stores)
    held, free = para("u2", 1, "잡힌 문단"), para("u2", 2, "자유 문단")
    stores.security.assessment_leases.acquire(("d1", item_lease_key(held)), "other-caller", timedelta(minutes=5))
    check = service(stores, MarkerGateway(), max_polls=2).ensure_assessed(
        "d1", [held, free], "direct_read", context(USER), generation=1)
    assert check.statuses == ("incomplete", "provisionable") and check.retryable == (True, False)


def test_n06_a_runs_refusal_stands_over_a_later_record_of_another_run(stores):
    _published(stores)
    personal = para("u2", 1, "기밀 개인정보")
    refusing = service(stores, MarkerGateway())
    assert refusing.ensure_assessed("d1", [personal], "query", context(USER), generation=1,
                                    run_id="r1").statuses == ("withheld",)
    # another run (other criteria, another model) records the same content as general
    service(stores, FakeGateway("general")).ensure_assessed("d1", [personal], "query", context(USER),
                                                            generation=1, run_id="r2")
    assert refusing.ensure_assessed("d1", [personal], "query", context(USER), generation=1,
                                    run_id="r1").statuses == ("withheld",)
    assert refusing.ensure_assessed("d1", [personal], "query", context(USER), generation=1,
                                    run_id="r3").statuses == ("provisionable",)


def test_n06_a_record_carries_the_token_of_each_of_its_items(stores):
    from indexer.store.errors import StoreError
    from indexer.store.security.interface import item_lease_key

    from tests.support.store_data import assessment, derived

    register(stores)
    recorded = assessment("a1")
    [entry] = recorded.target.items
    lease = stores.security.assessment_leases.acquire(("d1", item_lease_key(entry)), "w", timedelta(minutes=5))
    state = stores.security.get_state("d1")
    next_state = derived(state, recorded, "not_required")
    for tokens, code in (([], "INVALID_REQUEST"), ([lease.fencing_token, 1], "INVALID_REQUEST"),
                         ([lease.fencing_token + 1], "STALE_WORKER")):
        with pytest.raises(StoreError) as error:
            stores.security.record_assessment(recorded, state.state_version, next_state, tokens)
        assert error.value.error.code == code
    assert stores.security.record_assessment(recorded, state.state_version, next_state,
                                             [lease.fencing_token]).latest_assessment_id == "a1"


# --- N07: what a row is read with, by the cells' spans ----------------------------------------------------------------

def _units(item):
    from indexer.security.elements import judgment_units

    return judgment_units(item.content)


def test_n07_a_value_spanning_columns_is_read_with_the_header_of_every_column_it_covers():
    cells = [_cell(0, 0, "구분", True), _cell(0, 1, "성명", True), _cell(0, 2, "주민번호", True), _cell(0, 3, "비고", True)]
    cells += [_cell(1, 0, "1"), _cell(1, 1, "홍길동 9001011234567", col_span=2), _cell(1, 3, "-")]
    [block] = _blocks(cells)
    row = _units(block)[1]
    assert "[column header] 0,1: 성명" in row and "[column header] 0,2: 주민번호" in row


def test_n07_a_row_header_spanning_rows_is_read_with_every_row_it_covers():
    cells = [_cell(0, 0, "부서", True), _cell(0, 1, "연락처", True)]
    cells += [_cell(1, 0, "인사팀", True, row_span=3), _cell(1, 1, "010-1")]
    cells += [_cell(2, 1, "010-2"), _cell(3, 1, "010-3"), _cell(4, 0, "총무팀", True), _cell(4, 1, "010-4")]
    [block] = _blocks(cells)
    units = _units(block)
    for row in (2, 3):
        assert units[row] == f"[column header] 0,0: 부서\n[column header] 0,1: 연락처\n" \
                             f"[row header] 1,0: 인사팀\n{row},1: 010-{row}"
    assert "인사팀" not in units[4]


def test_n07_a_row_reads_the_same_whichever_block_holds_it():
    """A row header spanning across a block boundary reaches the next block; the merged value from above is read
    with the rows it covers (`[from above]`)."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    last = TABLE_BLOCK_ROWS - 1
    cells = [_cell(0, 0, "부서", True), _cell(0, 1, "메모", True), _cell(0, 2, "번호", True)]
    cells += [cell for row in range(1, last) for cell in (_cell(row, 0, f"팀{row}", True), _cell(row, 1, "-"),
                                                          _cell(row, 2, f"{row}"))]
    cells += [_cell(last, 0, "경계팀", True, row_span=3), _cell(last, 1, "합친 메모", row_span=3),
              _cell(last, 2, f"{last}")]
    cells += [_cell(row, 2, f"{row}") for row in (last + 1, last + 2)]
    _, second = _blocks(cells)
    assert [cell[4] for cell in second.content["context"]["reaching"]] == ["경계팀", "합친 메모"]
    for row, unit in zip((last + 1, last + 2), _units(second), strict=True):
        assert unit == "[column header] 0,0: 부서\n[column header] 0,1: 메모\n[column header] 0,2: 번호\n" \
                       f"[row header] {last},0: 경계팀\n[from above] {last},1: 합친 메모\n{row},2: {row}"


def test_n07_a_streamed_table_gives_the_items_of_the_whole_table():
    from indexer.contract.values import SourceLocation
    from indexer.security.elements import TABLE_BLOCK_ROWS, TableItems

    cells = [_cell(0, 0, "부서", True), _cell(0, 1, "번호", True)]
    cells += [_cell(row, 0, f"팀{row}", True, row_span=7) for row in range(1, TABLE_BLOCK_ROWS * 2, 7)]
    cells += [_cell(row, 1, f"{row}") for row in range(1, TABLE_BLOCK_ROWS * 2)]
    cells.sort(key=lambda cell: (cell.row, cell.col))
    emitted = []
    streamed = TableItems(SourceLocation(document_id="d1", source_unit_id="u1", unit_kind="sheet"), "e1",
                          emitted.append)
    for cell in cells:
        streamed.add(*cell)
    streamed.close()
    whole = _blocks(cells)
    assert [item.content_hash for item in emitted] == [item.content_hash for item in whole]
    assert all("[row header]" in unit for item in whole for unit in _units(item)[1:])


# --- N08: one meaning of an output, one record for each ground ---------------------------------------------------------

def test_n08_a_ground_never_says_more_than_its_items_result():
    from indexer.security.service import OutputInvalid, parse_output

    single = {"classification": "general", "findings": [
        {"category": "c", "reason": "r", "item_indexes": [0], "classification": "sensitive"}]}
    across = {"classification": "sensitive",
              "items": [{"index": 0, "classification": "general"}, {"index": 1, "classification": "sensitive"}],
              "findings": [{"category": "c", "reason": "r", "item_indexes": [0, 1], "classification": "sensitive"}]}
    for raw, count in ((single, 1), (across, 2)):
        with pytest.raises(OutputInvalid):
            parse_output(raw, count)
    agreed = {**single, "classification": "sensitive"}
    assert parse_output(agreed, 1).findings[0].classification == "sensitive"


def test_n08_each_ground_is_recorded_with_its_items_result(stores):
    register(stores)
    product, personal = para("u1", 1, "제품 설명"), para("u1", 2, "기밀 개인정보")
    service(stores, MarkerGateway()).assess("d1", [product, personal], trigger="upload", requested_by=USER)
    records = {str(record.classification): record for record in stores.security.list_assessments("d1")}
    assert records["general"].findings == [] and len(records["sensitive"].findings) == 1
