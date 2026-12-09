"""#61 review R01–R10: the security assessment of published content — item identity, the first assessment's
completion, what a dataset table's items are made of, query-time results and the approval, deadlines, policy
withholding, the read path's cost, coverage causes, streaming and data published before the change."""
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import SourceLocation, SourceRange
from indexer.security import AssessorReply, assessment_value, make_item

from tests.support.contract_suite import implementations
from tests.support.store_data import USER
from tests.support.stores import memory_stores, postgres_stores
from tests.test_security_service import FakeGateway, context, register, service

stores = implementations(memory=memory_stores, postgres=postgres_stores)


def para(unit: str, number: int, text: str, document_id: str = "d1"):
    """A body text item of paragraph `number` of `unit`."""
    location = SourceLocation(document_id=document_id, source_unit_id=unit, unit_kind="page", page_number=1,
                              paragraph_path=[number])
    source_range = SourceRange(document_id=document_id, source_unit_ids=[unit], source_locations=[location])
    return make_item(source_range, "body_text", assessment_value("body_text", text=text))


class MarkerGateway(FakeGateway):
    """`sensitive` (with a finding) for a request holding `marker`, `general` otherwise."""

    def __init__(self, marker="기밀"):
        super().__init__()
        self.marker = marker

    def __call__(self, request):
        self.calls.append(request)
        if self.marker in str([item.content for item in request.items]):
            return AssessorReply(status="output", output={"classification": "sensitive", "confidence": 0.9,
                                                          "findings": [{"category": "c", "reason": "r",
                                                                        "item_indexes": [0]}]})
        return AssessorReply(status="output", output={"classification": "general", "confidence": 0.9,
                                                      "findings": []})


# --- R01 ---------------------------------------------------------------------------------------------------------

def test_r01_first_assessment_settles_whatever_batches_the_items_fell_into(stores):
    """The same item twice among the first assessment's items: completion is decided per item, so the batches
    the model calls were cut into do not keep the document `not_evaluated`."""
    from indexer.security.service import ASSESS_BATCH_CHARS

    register(stores)
    big = para("u1", 1, "가" * (ASSESS_BATCH_CHARS * 7 // 12))
    second = para("u1", 2, "나" * (ASSESS_BATCH_CHARS // 4))
    third = para("u1", 3, "다" * (ASSESS_BATCH_CHARS // 4))
    gateway = FakeGateway()
    outcome = service(stores, gateway).assess("d1", [big, second, third, big], trigger="upload", requested_by=USER)
    assert set(outcome.statuses) == {"assessed"}
    assert stores.security.get_state("d1").approval_state == "not_required"
    assert sum(len(request.items) for request in gateway.calls) == 3  # every distinct item sent once


# --- R02 ---------------------------------------------------------------------------------------------------------

def test_r02_row_parts_of_one_table_are_separate_targets(stores):
    """A table's row parts assessed in separate records: a later general part never replaces an earlier sensitive
    one, which stays the ground of the approval it needs."""
    from indexer.security.elements import table_part_items

    register(stores)
    location = SourceLocation(document_id="d1", source_unit_id="u1", unit_kind=SourceUnitKind.SHEET,
                              sheet_name="S", a1_range="A1:B3")
    cells = [(0, 0, "항목"), (0, 1, "값"), (1, 0, "기밀" + "가" * 7000), (2, 0, "나" * 7000)]
    parts = table_part_items(location, cells)
    assert len(parts) >= 2
    service(stores, MarkerGateway()).assess("d1", parts, trigger="upload", requested_by=USER)
    state = stores.security.get_state("d1")
    sensitive = [record.assessment_id for record in stores.security.list_assessments("d1")
                 if record.classification == "sensitive"]
    assert state.approval_state == "pending" and sensitive and state.approval_basis_assessment_ids == sensitive


# --- R07 ---------------------------------------------------------------------------------------------------------

class CountingStore:
    def __init__(self, inner):
        self.inner, self.counts = inner, {}

    def __getattr__(self, name):
        found = getattr(self.inner, name)
        if not callable(found):
            return found

        def counted(*args, **kwargs):
            self.counts[name] = self.counts.get(name, 0) + 1
            return found(*args, **kwargs)
        return counted


def test_r07_a_provision_check_of_assessed_items_is_one_read(stores):
    from indexer.security.service import SecurityService

    register(stores)
    items = [para(unit, number, f"{unit} 본문 {number}") for unit in ("u1", "u2", "u3") for number in (1, 2)]
    base = service(stores, FakeGateway())
    base.assess("d1", items, trigger="upload", requested_by=USER)
    counting, gateway = CountingStore(stores.security), FakeGateway()
    svc = SecurityService(counting, stores.documents, base._base, gateway, clock=stores.clock.now,
                          wait=lambda seconds: None)
    check = svc.ensure_assessed("d1", items, "query", context(USER), generation=1, run_id="r1")
    assert set(check.statuses) == {"provisionable"} and not gateway.calls
    assert counting.counts.get("item_states") == 1
    assert "list_assessments" not in counting.counts
