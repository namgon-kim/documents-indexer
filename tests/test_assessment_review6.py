"""#61 sixth review (N05-1, N07-1, N09–N11): the assessment policy is kept — a combination within one assessment
target is judged — while the size of a model call stays apart from the size of a target, and completion, failure,
retry and the right to assess (the lease) are tracked per target."""
import json
from types import SimpleNamespace

import pytest

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_assessment_review import para
from tests.test_assessment_review3 import _units
from tests.test_assessment_review5 import _blocks, _cell, _request
from tests.test_security_service import register, service

# --- N07-1: a row's structure comes from every cell that occupies it ------------------------------------------------


def _merged_table(first_row=0):
    """구분 | 식별번호 header, then A | 111 (the value spans two rows), B (only its row header), C | 222."""
    top = first_row
    return [_cell(top, 0, "구분", True), _cell(top, 1, "식별번호", True),
            _cell(top + 1, 0, "A", True), _cell(top + 1, 1, "111", row_span=2),
            _cell(top + 2, 0, "B", True),
            _cell(top + 3, 0, "C", True), _cell(top + 3, 1, "222")]


def test_n07_1_a_row_filled_by_a_merged_value_from_above_is_a_row_of_values():
    """The reproduction: row B's own cells are headers only, but the merged value above fills the rest of it — it is
    read with the real column headers and never replaces them for the rows below."""
    header, _row_a, row_b, row_c = _units(_blocks(_merged_table())[0])
    assert header == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호"
    assert row_b == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호\n[from above] 1,1: 111\n[row header] 2,0: B"
    assert row_c == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호\n[row header] 3,0: C\n3,1: 222"


def test_n07_1_the_same_rows_read_the_same_across_a_block_boundary():
    """The rows straddling a block boundary (the merged value in one block, the row it reaches into in the next)
    read as they do inside one block."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    start = TABLE_BLOCK_ROWS - 2  # header at 48, A at 49 (block 0), B at 50 and C at 51 (block 1)
    filler = [_cell(row, 0, f"행{row}") for row in range(start)]
    _first, second = _blocks(filler + _merged_table(start))
    row_b, row_c = _units(second)
    assert row_b == (f"[column header] {start},0: 구분\n[column header] {start},1: 식별번호\n"
                     f"[from above] {start + 1},1: 111\n[row header] {start + 2},0: B")
    assert row_c.startswith(f"[column header] {start},0: 구분\n[column header] {start},1: 식별번호\n")


def test_n07_1_a_header_spanning_rows_still_extends_a_header_band():
    """A header band whose first row holds a header spanning both header rows: the second row is filled by header
    cells only, so it continues the band and both head the values."""
    cells = [_cell(0, 0, "기간", True, row_span=2), _cell(0, 1, "금액", True, col_span=2),
             _cell(1, 1, "원", True), _cell(1, 2, "달러", True),
             _cell(2, 0, "1월"), _cell(2, 1, "100"), _cell(2, 2, "1")]
    *_, values = _units(_blocks(cells)[0])
    assert values.splitlines()[:4] == ["[column header] 0,0: 기간", "[column header] 0,1: 금액",
                                       "[column header] 1,1: 원", "[column header] 1,2: 달러"]


# --- a model and requests ---------------------------------------------------------------------------------------------

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def _too_long():
    import httpx

    request = httpx.Request("POST", "http://model/chat/completions")
    return httpx.HTTPStatusError("too long", request=request, response=httpx.Response(
        400, request=request, text="maximum context length exceeded"))


class _Transient(Exception):
    def __init__(self):
        from indexer.contract.errors import make_error

        super().__init__("provider unavailable")
        self.error = make_error("DEPENDENCY_UNAVAILABLE", "down")


class Model:
    """A model gateway judging each numbered item on its own content (`sensitive(content)`): it refuses a call of
    more than `limit` content bytes as too long, fails a call when `fails(contents)`, and runs `during(contents)`
    inside each call."""

    def __init__(self, *, limit=None, context_tokens=None, sensitive=lambda content: "기밀" in content,
                 fails=lambda contents: False, during=lambda contents: None):
        self.settings = {"context_tokens": context_tokens, "max_output_tokens": 10} if context_tokens else {}
        self.limit, self.sensitive, self.fails, self.during = limit, sensitive, fails, during
        self.calls = []

    def decide(self, call):
        return SimpleNamespace(model=SimpleNamespace(settings=self.settings))

    def request_only_restriction(self, call):
        return False

    def run(self, decision, call, operation):
        return operation(self)

    def complete(self, payload, timeout):
        contents = [item["content"] for item in json.loads(payload["messages"][1]["content"])["items"]]
        self.calls.append(contents)
        self.during(contents)
        if self.fails(contents):
            raise _Transient()
        if self.limit is not None and sum(len(content.encode()) for content in contents) > self.limit:
            raise _too_long()
        marked = [bool(self.sensitive(content)) for content in contents]
        output = {"classification": "sensitive" if any(marked) else "general", "confidence": 0.9,
                  "items": [{"index": index, "classification": "sensitive" if flag else "general", "confidence": 0.9}
                            for index, flag in enumerate(marked)],
                  "findings": [{"category": "c", "reason": "r", "item_indexes": [index], "classification": "sensitive"}
                               for index, flag in enumerate(marked) if flag]}
        return SimpleNamespace(value={"choices": [{"message": {"content": json.dumps(output)}}]}, usage=None)


def _assessor(model):
    from indexer.security.gateway_assessor import GatewayAssessor

    return GatewayAssessor(model)


def _outcome(reply, count):
    """Each request item's result: its classification, or its failure's code."""
    results = {item["index"]: item["classification"] for item in (reply.output or {}).get("items", ())}
    if reply.status == "failed":
        return [reply.error.code] * count
    return [results.get(index) or reply.failures[index].code for index in range(count)]


def _combination(content):  # sensitive only when both attributes are read together
    return "속성A" in content and "속성B" in content


def _two_attribute_block():
    """One table block whose two rows each hold one attribute: general apart, sensitive together."""
    return _blocks([_cell(0, 0, "항목", True), _cell(0, 1, "값", True),
                    _cell(1, 0, "첫째", True), _cell(1, 1, "속성A"),
                    _cell(2, 0, "둘째", True), _cell(2, 1, "속성B")])[0]


# --- N05-1: a combination within one target is judged --------------------------------------------------------------

def test_n05_1_a_combination_within_one_target_is_judged():
    """The rows of one table block go to the model together, as one item: what they reveal together is judged."""
    model = Model(sensitive=_combination)
    reply = _assessor(model)(_request(_two_attribute_block()))
    assert len(model.calls) == 1 and len(model.calls[0]) == 1  # the whole block, one numbered item
    assert _outcome(reply, 1) == ["sensitive"]


def test_n05_1_a_combination_across_targets_is_outside_the_scope():
    """Two paragraphs are two targets: each is judged on its own content, apart from the other."""
    model = Model(sensitive=_combination)
    reply = _assessor(model)(_request(para("u1", 1, "속성A"), para("u1", 2, "속성B")))
    assert _outcome(reply, 2) == ["general", "general"]


def _one_row(block):
    """A model input limit that takes one row of `block` at most: the block is refused and judged in parts."""
    from indexer.security.elements import judgment_units

    return max(len(unit.encode()) for unit in judgment_units(block.content))


def test_n05_1_a_target_judged_in_parts_is_never_settled_less_restrictive():
    """A block the provider refuses whole goes in parts of whole rows. Without a sensitive part the combination
    across its parts is unconfirmed — a failure, not `general`; a sensitive part settles it as sensitive."""
    block = _two_attribute_block()
    combined = _assessor(Model(limit=_one_row(block), sensitive=_combination))(_request(block))
    assert _outcome(combined, 1) == ["SECURITY_COMBINATION_UNCONFIRMED"]
    assert not combined.error.retryable
    marked = _blocks([_cell(0, 0, "항목", True), _cell(1, 0, "기밀"), _cell(2, 0, "일반")])[0]
    model = Model(limit=_one_row(marked))
    assert _outcome(_assessor(model)(_request(marked)), 1) == ["sensitive"]
    assert [len(call[0].splitlines()) for call in model.calls if len(call[0].encode()) <= _one_row(marked)] == \
        [1, 2, 2]  # the header row, then each row with its header: whole rows only


def test_n05_1_an_unconfirmed_combination_is_recorded_as_a_failure_that_needs_approval(stores):
    from indexer.contract.ingestion import ApprovalState

    register(stores)
    block = _two_attribute_block()
    outcome = service(stores, _assessor(Model(limit=_one_row(block), sensitive=_combination))).assess(
        "d1", [block], trigger="upload", requested_by=USER)
    [record] = stores.security.list_assessments("d1")
    assert outcome.statuses == ("assessed",) and record.execution_status == "failed"
    assert record.error.code == "SECURITY_COMBINATION_UNCONFIRMED"
    assert stores.security.get_state("d1").approval_state == ApprovalState.PENDING


# --- N09: only the refused call is made smaller -----------------------------------------------------------------------

def test_n09_a_refused_call_is_repacked_and_never_fails_what_fits():
    """The reproduction: the model takes 1000 bytes; A (900) and B (300) together are refused, each alone fits."""
    a, b = para("u1", 1, "a" * 900), para("u1", 2, "b" * 300)
    model = Model(limit=1000)
    reply = _assessor(model)(_request(a, b))
    assert _outcome(reply, 2) == ["general", "general"]
    assert [[len(content) for content in call] for call in model.calls] == [[900, 300], [900], [300]]


def test_n09_one_refusal_never_shrinks_the_other_calls():
    """Only the refused call is split: the targets of another call stay together."""
    items = [para("u1", 1, "a" * 600), para("u1", 2, "b" * 600), para("u1", 3, "c" * 300), para("u1", 4, "d" * 300)]
    model = Model(limit=1000)
    reply = _assessor(model)(_request(*items))
    assert _outcome(reply, 4) == ["general"] * 4
    assert [[len(content) for content in call] for call in model.calls] == \
        [[600, 600, 300, 300], [600, 600], [600], [600], [300, 300]]


def test_n09_a_unit_is_too_large_only_when_refused_alone():
    """A unit larger than the planned call is still sent alone; only the provider's refusal of it alone fails its
    target."""
    big = para("u1", 1, "x" * 5000)
    taken = _assessor(Model(context_tokens=1000))(_request(big))
    assert _outcome(taken, 1) == ["general"]
    refused = Model(limit=1000)
    assert _outcome(_assessor(refused)(_request(big)), 1) == ["SECURITY_INPUT_TOO_LARGE"]
    assert [[len(content) for content in call] for call in refused.calls] == [[5000]]


# --- N10: completion and failure are per target --------------------------------------------------------------------

def test_n10_a_target_too_large_never_fails_another(stores):
    """The reproduction: a short paragraph is judged and recorded although a paragraph beside it is too large."""
    register(stores)
    small, huge = para("u1", 1, "짧은 문단"), para("u1", 2, "x" * 5000)
    model = Model(limit=1000, context_tokens=3000)
    outcome = service(stores, _assessor(model)).assess("d1", [small, huge], trigger="upload", requested_by=USER)
    assert ["짧은 문단"] in model.calls
    records = stores.security.list_assessments("d1")
    by_item = {record.target.items[0].content_hash: record for record in records}
    assert by_item[small.content_hash].execution_status == "succeeded"
    assert by_item[huge.content_hash].error.code == "SECURITY_INPUT_TOO_LARGE"
    assert all(len(record.target.items) == 1 for record in records) and outcome.statuses == ("assessed", "assessed")


def test_n10_a_transient_failure_is_retried_for_its_own_targets_only(stores):
    """An attempt the job retries: the targets with a result are recorded, the transient failure goes to the job,
    and the retry sends only the target without a result."""
    from indexer.security import AssessmentDeferred

    register(stores)
    first, second = para("u1", 1, "첫 문단"), para("u1", 2, "둘째 문단")
    model = Model(context_tokens=1, fails=lambda contents: contents == ["둘째 문단"])
    assessing = service(stores, _assessor(model))
    with pytest.raises(AssessmentDeferred) as raised:
        assessing.assess("d1", [first, second], trigger="upload", requested_by=USER, defer_transient=True)
    assert raised.value.error.retryable
    [record] = stores.security.list_assessments("d1")
    assert record.target.items[0].content_hash == first.content_hash and record.execution_status == "succeeded"
    model.fails, model.calls = (lambda contents: False), []
    outcome = assessing.assess("d1", [first, second], trigger="upload", requested_by=USER, defer_transient=True)
    assert model.calls == [["둘째 문단"]] and outcome.statuses == ("assessed", "assessed")


# --- N11: the right to assess lives as long as the work ----------------------------------------------------------

def test_n11_a_run_longer_than_the_lease_is_recorded_while_its_right_is_renewed(stores):
    """Each call takes three minutes (nine in all, past the five-minute lease): the leases are renewed before every
    call and the recording, so every result is recorded."""
    register(stores)
    items = [para("u1", index, f"문단 {index}") for index in range(1, 4)]
    model = Model(context_tokens=1, during=lambda contents: stores.clock.advance(minutes=3))
    outcome = service(stores, _assessor(model)).assess("d1", items, trigger="upload", requested_by=USER)
    assert len(model.calls) == 3 and outcome.statuses == ("assessed",) * 3
    assert [record.execution_status for record in stores.security.list_assessments("d1")] == ["succeeded"]


def test_n11_a_lost_right_stops_further_calls_and_is_never_recorded(stores):
    """One call outlives the lease and another caller takes an item meanwhile: this caller makes no further call
    and records nothing it no longer holds."""
    from datetime import timedelta

    from indexer.store.security.interface import item_lease_key

    register(stores)
    first, second = para("u1", 1, "첫 문단"), para("u1", 2, "둘째 문단")

    def outlive(contents):
        stores.clock.advance(minutes=6)
        stores.security.assessment_leases.acquire(("d1", item_lease_key(second)), "other-caller",
                                                  timedelta(minutes=5))

    model = Model(context_tokens=1, during=outlive)
    outcome = service(stores, _assessor(model)).assess("d1", [first, second], trigger="upload", requested_by=USER)
    assert model.calls == [["첫 문단"]]  # the second item is never sent
    assert outcome.statuses == ("unavailable", "unavailable") and stores.security.list_assessments("d1") == []
