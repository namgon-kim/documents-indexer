"""Contract 1.5 (#77): extracted content counts whatever read it. `degraded` (a parser's or OCR's reading) decides
requirements, goals, computed results and source completeness like `accepted`; `unprocessed` establishes nothing."""
import io
from dataclasses import replace
from itertools import product
from types import SimpleNamespace

import pytest
from indexer.agent.answer import answer_evidence
from indexer.agent.coverage import source_processing_of
from indexer.agent.judgment import goal_outputs, requirement_status
from indexer.contract.agent import GoalType, RelevantSource, RequirementStatus, Stance
from indexer.contract.capabilities import CapabilityState, Operation
from indexer.contract.enums import CheckType, ElementType, RelationLayer, RelationType
from indexer.contract.model import Relation, RelationEndpoint
from indexer.contract.model_refs import TaskType
from indexer.contract.values import (
    Completeness,
    CoverageGapReason,
    QualityStatus,
    SourceRange,
    derived_quality,
)
from indexer.tools.common import element_ref
from indexer.tools.relations import relation_items
from PIL import Image

from tests.support.agent import agent_world, ask, goal, stored_answer
from tests.support.ingestion import pdf_bytes
from tests.test_agent_units import complete, evidence_ref, ledger_with
from tests.test_element_bundles import LOCATION, PROVENANCE, REGISTRY, build, table_html

ESTABLISHING = (QualityStatus.ACCEPTED, QualityStatus.DEGRADED, QualityStatus.USER_VERIFIED)
CASES = [(GoalType.LOOKUP, "standard", CheckType.RANKED_SEARCH, Stance.SUPPORTS),
         (GoalType.FACT_CHECK, "standard", CheckType.RANKED_SEARCH, Stance.REFUTES),
         (GoalType.ABSENCE_PROOF, "strict", CheckType.RANKED_SEARCH, Stance.REFUTES),
         (GoalType.AGGREGATION, "strict", CheckType.EXACT_MATCH_SCAN, Stance.SUPPORTS),
         (GoalType.AGGREGATION, "standard", CheckType.CALCULATION, Stance.SUPPORTS),
         (GoalType.AGGREGATION, "strict", CheckType.STRUCTURED_QUERY, Stance.SUPPORTS)]
KINDS = {CheckType.CALCULATION: "calculation", CheckType.STRUCTURED_QUERY: "query_result"}


def judged(case, quality):
    goal_type, strictness, check, stance = case
    ledger, goal_, requirement = ledger_with(goal_type, strictness, (check,))
    ref = evidence_ref(kind=KINDS.get(check, "element")).model_copy(update={"quality_status": quality})
    item, _ = ledger.add_evidence(ref, "T1")
    ledger.assess(item.evidence_id, requirement.requirement_id, stance, "model")
    requirement = complete(ledger, requirement.requirement_id)
    valid = {item.evidence_id}
    status = requirement_status(ledger, requirement, valid)
    return status, answer_evidence(ledger, valid), [output.evidence_ids for output in
                                                     goal_outputs(ledger, goal_, valid)]


@pytest.mark.parametrize("case,quality", list(product(CASES, QualityStatus)))
def test_every_establishing_quality_decides_alike_and_unprocessed_never(case, quality):
    status, cited, outputs = judged(case, quality)
    if quality in ESTABLISHING:
        assert (status, cited, outputs) == judged(case, QualityStatus.ACCEPTED)
        assert status == RequirementStatus.SATISFIED and cited
    else:
        assert status == RequirementStatus.UNCONFIRMED and cited == [] and outputs == []


@pytest.mark.parametrize("inputs,expected", [
    ((), QualityStatus.ACCEPTED), (ESTABLISHING, QualityStatus.DEGRADED),
    ((QualityStatus.USER_VERIFIED, QualityStatus.ACCEPTED), QualityStatus.ACCEPTED),
    ((QualityStatus.DEGRADED, QualityStatus.UNPROCESSED), QualityStatus.UNPROCESSED)])
def test_a_computed_result_is_no_better_than_its_worst_input(inputs, expected):
    assert derived_quality(inputs) == expected


FORM = {"form_state": "filled", "fields": [{"label": "name", "field_kind": "text_input",
                                             "value": {"raw": "a", "value": "a", "value_type": "text"}}]}


@pytest.mark.parametrize("element_type,data,content_type,quality", [
    (element_type, data, content_type, quality)
    for element_type, data, content_type in ((ElementType.TABLE, {"html": table_html()}, "table"),
                                             (ElementType.FORM, FORM, "form"))
    for quality in QualityStatus])
def test_an_extracted_table_or_form_is_enumerable(element_type, data, content_type, quality):
    element = build(element_type, data, quality=quality, content_type=content_type)
    state = REGISTRY[element_type].capabilities(element).operations[Operation.ENUMERATE].state
    assert state == (CapabilityState.LIMITED if quality == QualityStatus.UNPROCESSED else CapabilityState.AVAILABLE)


def completeness(*reasons, state=None):
    return Completeness(state=state or ("partial" if reasons else "complete"), reasons=list(reasons))


def processing(extracted, validated) -> Completeness:
    item = SimpleNamespace(evidence_kind="body_text", may_contain="yes", extracted=extracted, validated=validated, 
                           unverified_properties=["text"])
    facts = SimpleNamespace(
        documents=lambda: {"d1": SimpleNamespace(publication_id="p1",
                                                 visibility=SimpleNamespace(visible_generation=1))},
        coverage=lambda document_id, generation: {"u1": [item]}, manifest=lambda publication_id: None)
    source = RelevantSource(ranges=[SourceRange(document_id="d1")], evidence_kinds=["body_text"],
                            required_properties=[], exclusions=[])
    return source_processing_of(source, [], facts)


DEGRADED = CoverageGapReason.DEGRADED_PROPERTY


@pytest.mark.parametrize("extracted,validated,gaps", [
    (completeness(), completeness(), []),
    (completeness(), completeness(DEGRADED), []),
    (completeness(), completeness(DEGRADED, CoverageGapReason.UNPROCESSED), [CoverageGapReason.UNPROCESSED]),
    (completeness(), completeness(DEGRADED, CoverageGapReason.FAILED), [CoverageGapReason.FAILED]),
    (completeness(CoverageGapReason.DEFERRED), completeness(DEGRADED), [CoverageGapReason.DEFERRED]),
    (completeness(), completeness(state="unknown"), [CoverageGapReason.UNKNOWN]),
])
def test_only_a_degraded_reading_is_no_gap_in_source_processing(extracted, validated, gaps):
    result = processing(extracted, validated)
    assert result.reasons == gaps and (result.state == "complete") == (not gaps)


class LayoutByFake:
    """The layout and OCR calls of ingestion go to the fake parser, every other model call to the real gateway."""

    def __init__(self, real, parser, text_only=False):
        self.real, self.parser, self.text_only = real, parser, text_only

    def _of(self, call):
        return self.parser if call.task_type in (TaskType.LAYOUT_ANALYSIS, TaskType.OCR) else self.real

    def decide(self, call):
        return self._of(call).decide(call)

    def invoke(self, call, operation):
        if self._of(call) is self.real:
            return self.real.invoke(call, operation)
        return self.parser.invoke(call, self._as_text_only(operation) if self.text_only else operation)

    @staticmethod
    def _as_text_only(operation):
        """The answer as an OCR API gives it: text, no layout."""
        return lambda adapter: replace(operation(adapter), text_only=True)

    def operator_page_ocr(self):
        return None

    def page_ocr_support(self, decision):
        return self.parser.page_ocr_support(decision)


SENTENCE = "The 2024 education budget is 1200 won."
SHADE = 200


def png() -> bytes:
    buffer = io.BytesIO()
    Image.new("L", (400, 300), SHADE).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.parametrize("route,quality,tables_looked_for", [
    ("text_layer", "accepted", True), ("page_parser", "degraded", True), ("image_parser", "degraded", True),
    ("text_only_ocr", "degraded", False)])
def test_a_question_is_answered_from_whatever_read_the_text(request, route, quality, tables_looked_for):
    world = agent_world(request)
    world.ingestion.runtime.gateway = LayoutByFake(world.ingestion.runtime.gateway, world.parser,
                                                   text_only=route == "text_only_ocr")
    if route in ("image_parser", "text_only_ocr"):
        world.parser.figures = {SHADE: SENTENCE}
        document_id = world.upload(png(), name="a.png").document_id
    else:
        world.parser.pages = {1: SENTENCE}
        options = {"page_ocr": {"whole_document": True}} if route == "page_parser" else {}
        document_id = world.upload(pdf_bytes(SENTENCE), name="a.pdf", **options).document_id
    world.run()
    assert bool(world.parser.requests) == (route != "text_layer")
    world.llm.analysis = {"goals": [goal("2024 education budget", terms="education budget")]}
    run = ask(world, "What is the 2024 education budget?")
    answer = stored_answer(world, run.run_id)
    assert (run.stop_reason.value, answer["answer_status"]) == ("goals_resolved", "answered")
    assert any("1200" in claim["text"] and claim["support"] == "supported" for claim in answer["claims"])
    [citation] = answer["citations"]
    assert citation["evidence_ref"]["document_ids"] == [document_id]
    assert citation["evidence_ref"]["quality_status"] == quality
    # No table came back: that is "no table" only where a reader that could recognize one read the whole page.
    ref = citation["evidence_ref"]["element_ref"]
    coverage = world.ingestion.runtime.stores.models.get_evidence_coverage(document_id, ref["generation"])
    [table] = [item for items in coverage.values() for item in items if item.evidence_kind == "table_value"]
    assert (table.validated.state == "complete") == tables_looked_for


@pytest.mark.parametrize("start,other", product(QualityStatus, QualityStatus))
def test_relation_evidence_takes_the_lowest_quality_of_its_ends(start, other):
    """1.5: a derived result, relations included, is no better than what it rests on."""
    elements = {}
    for name, quality in (("el_a", start), ("el_b", other)):
        element = build(ElementType.TEXT, {"text": name, "text_role": "body"}, quality=quality)
        element = element.model_copy(update={"element_id": name})
        elements[element.element_id] = element
    first, second = (RelationEndpoint(element_ref=element_ref(element)) for element in elements.values())
    relation = Relation(relation_id="rel1", document_id="d1", generation=1, relation_type=RelationType.REFERENCES,
                        layer=RelationLayer.STRUCTURAL, source=first, target=second, provenance=PROVENANCE,
                        evidence_locations=[LOCATION], usable_as_evidence=True)
    models = SimpleNamespace(get_element=lambda doc, generation, element_id: elements[element_id])
    [item] = relation_items(models, SimpleNamespace(snapshot_id="snap1"), [(relation, "outgoing")])
    assert item.evidence.quality_status == derived_quality([start, other])
