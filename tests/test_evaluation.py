"""Retrieval evaluation (issue #54): the case file, where evidence is judged to be, the metrics, and an evaluation run
through the tool executor over a real snapshot (memory stores; no SQL is involved)."""
import json

import pytest
from indexer.evaluation.assembly import evaluation_agent
from indexer.evaluation.cases import CaseError, Evidence, parse_cases
from indexer.evaluation.cells import ElementCells
from indexer.evaluation.location import evidence_matches, matches_terms
from indexer.evaluation.metrics import score_hits, summarize
from indexer.evaluation.runner import evaluate, variants
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog

from tests.support.agent import agent_world
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import OTHER, context

DOC = "doc"


def hit(document_id=DOC, *, excerpt="", **location):
    return {"element_ref": {"document_id": document_id, "generation": 1, "element_id": "e1"}, "excerpt": excerpt,
            "source_locations": [{"document_id": document_id, "source_unit_id": "u1", "unit_kind": "page",
                                  **location}]}


def no_cells(*_):
    return {}


def one(**fields) -> Evidence:
    return parse_cases([{"id": "c", "query": "q", "evidence": [{"document_id": DOC, **fields}]}])[0].evidence[0]


# --- the case file -----------------------------------------------------------------------------------------------


def test_the_former_case_format_is_read_unchanged():
    cases = parse_cases([{"id": "table-001", "group": "table", "query": "2026년 설비비는 얼마인가요?", "evidence": [
        {"document_id": "d", "page": 5, "row": 2, "column": 4, "contains_line": ["설비비", "2026년", "15.25"]}]}])
    [evidence] = cases[0].evidence
    assert (cases[0].group, evidence.page, evidence.row, evidence.column) == ("table", 5, 2, 4)
    assert evidence.contains_line == ("설비비", "2026년", "15.25")
    assert parse_cases([{"id": "x", "query": "q", "evidence": [{"document_id": "d", "page": 1}]}])[0].group == "general"


@pytest.mark.parametrize("evidence", [
    {"document_id": "d"},  # no location
    {"document_id": "d", "page": 1, "slide": 2},  # two locations
    {"document_id": "d", "page": 0},  # counted from 1
    {"document_id": "d", "page": 1, "a1_range": "A1"},  # a range belongs to a sheet
    {"document_id": "d", "sheet": "s", "a1_range": "A:B"},  # not a cell or range of cells
    {"document_id": "d", "sheet": "s", "a1_range": "not a range"},
    {"document_id": "d", "slide": 1, "paragraph": 1},  # a paragraph belongs to a section
    {"document_id": "d", "page": 1, "row": 0},
    {"document_id": "d", "page": 1, "contains_line": "text"},
    {"document_id": "d", "page": 1, "unknown": 1},
    {"page": 1},
])
def test_an_evidence_that_names_no_single_location_is_refused(evidence):
    with pytest.raises(CaseError):
        parse_cases([{"id": "c", "query": "q", "evidence": [evidence]}])


def test_cases_need_unique_ids_queries_and_evidence_and_repeated_evidence_is_one():
    evidence = {"document_id": "d", "page": 1}
    for bad in ([], [{"id": "a", "query": "q", "evidence": []}], [{"id": "a", "query": " ", "evidence": [evidence]}],
                [{"id": "a", "query": "q", "evidence": [evidence]}] * 2):
        with pytest.raises(CaseError):
            parse_cases(bad)
    assert len(parse_cases([{"id": "a", "query": "q", "evidence": [evidence, dict(evidence)]}])[0].evidence) == 1


# --- where evidence is --------------------------------------------------------------------------------------------


def test_a_pdf_page_case_matches_the_page_of_the_document_only():
    assert evidence_matches(one(page=4), hit(page_number=4), no_cells)
    assert not evidence_matches(one(page=4), hit(page_number=5), no_cells)
    assert not evidence_matches(one(page=4), hit("other", page_number=4), no_cells)


def test_contains_line_needs_one_line_of_the_provided_excerpt_with_every_text():
    excerpt = "교육 계획\n설비비 | 2026년 | 15.25"
    assert evidence_matches(one(page=1, contains_line=["설비비", "15.25"]), hit(excerpt=excerpt, page_number=1), no_cells)
    assert not evidence_matches(one(page=1, contains_line=["교육", "15.25"]), hit(excerpt=excerpt, page_number=1), no_cells)
    assert not matches_terms(["15"], "설비비 15.25")  # a number is a whole number
    assert not matches_terms(["15"], "115")
    assert matches_terms(["15"], "설비비 15원")


def test_a_pptx_slide_case_matches_the_slide():
    assert evidence_matches(one(slide=3), hit(slide_number=3, unit_kind="slide"), no_cells)
    assert not evidence_matches(one(slide=3), hit(slide_number=2, unit_kind="slide"), no_cells)
    assert not evidence_matches(one(slide=3), hit(page_number=3), no_cells)


def test_an_hwp_body_case_matches_the_section_and_paragraph_counted_from_one():
    place = {"unit_kind": "section", "paragraph_path": [1, 4]}  # the document model counts from 0
    assert evidence_matches(one(section=2), hit(**place), no_cells)
    assert evidence_matches(one(section=2, paragraph=5), hit(**place), no_cells)
    assert not evidence_matches(one(section=2, paragraph=4), hit(**place), no_cells)
    assert not evidence_matches(one(section=1), hit(**place), no_cells)
    assert not evidence_matches(one(section=1), hit(unit_kind="section"), no_cells)  # no paragraph path: not placed


def test_an_xlsx_case_matches_a_hit_whose_range_holds_the_cells_it_names():
    sheet = {"unit_kind": "sheet", "sheet_name": "예산", "a1_range": "A1:E7"}
    assert evidence_matches(one(sheet="예산"), hit(**sheet), no_cells)
    assert evidence_matches(one(sheet="예산", a1_range="c3"), hit(**sheet), no_cells)
    assert evidence_matches(one(sheet="예산", a1_range="B2:E7"), hit(**sheet), no_cells)
    assert not evidence_matches(one(sheet="예산", a1_range="F2"), hit(**sheet), no_cells)
    assert not evidence_matches(one(sheet="예산", a1_range="A1:E8"), hit(**sheet), no_cells)
    assert not evidence_matches(one(sheet="다른", a1_range="C3"), hit(**sheet), no_cells)
    assert not evidence_matches(one(sheet="예산", a1_range="C3"), hit(unit_kind="sheet", sheet_name="예산"), no_cells)


def test_a_cell_case_is_judged_on_the_cell_not_on_other_cells_of_the_table():
    cells = {(1, 1): "교육 / 12", (2, 1): "연구 / 15"}
    asked = []

    def read(_hit, row, column):
        asked.append((row, column))
        return {key: text for key, text in cells.items()
                if (row is None or key[0] == row) and (column is None or key[1] == column)}
    table = hit(page_number=4, excerpt="교육 / 12\n연구 / 15")
    assert evidence_matches(one(page=4, row=2, column=2, contains_line=["교육", "12"]), table, read)
    assert asked == [(1, 1)]  # the case counts from 1, table coordinates from 0
    assert not evidence_matches(one(page=4, row=3, column=2, contains_line=["교육", "12"]), table, read)
    assert evidence_matches(one(page=4, column=2, contains_line=["연구"]), table, read)  # any row of the column
    assert evidence_matches(one(page=4, row=3, column=2), table, read)  # the cell exists
    assert not evidence_matches(one(page=4, row=9, column=2), table, read)
    assert not evidence_matches(one(page=4, row=2, column=2, contains_line=["교육"]), hit(page_number=5), read)


# --- metrics ------------------------------------------------------------------------------------------------------


def test_scores_are_hit_recall_and_the_reciprocal_rank_of_the_first_expected_hit():
    expected = [one(page=1), one(page=2), one(page=3)]
    hits = [hit(page_number=9), hit(page_number=2), hit(page_number=2), hit(page_number=1)]
    scored = score_hits(expected, hits, lambda evidence, item: evidence_matches(evidence, item, no_cells))
    assert scored == {"hit": True, "recall": 2 / 3, "reciprocal_rank": 0.5, "first_rank": 2}
    assert score_hits(expected, [], lambda *_: True)["reciprocal_rank"] == 0


def test_summary_means_percentiles_and_groups():
    rows = [{"group": "g" if index < 2 else "h", "hit": index != 1, "recall": 1 if index != 1 else 0,
             "reciprocal_rank": 1 / (index + 1) if index != 1 else 0, "latency_ms": 10 * (index + 1)}
            for index in range(4)]
    result = summarize(rows)
    assert result["hit_rate"] == 0.75 and result["p50_ms"] == 20 and result["p95_ms"] == 40
    assert result["by_group"]["g"] == {"count": 2, "hit_rate": 0.5, "recall": 0.5, "mrr": 0.5}
    with pytest.raises(ValueError):
        summarize([])


# --- through the tool executor ------------------------------------------------------------------------------------


@pytest.fixture
def world(request):
    return agent_world(request, "memory")


def evaluation(world, actor=None, **options):
    runtime = world.ingestion.runtime
    agent = evaluation_agent(runtime.stores, world.ingestion.search, runtime.security, runtime.gateway,
                             clock=world.clock.now)
    log = runtime.gateway.usage_sink = ModelUseLog()
    session = EvaluationSession(agent, context(actor) if actor else context(), **options)
    return session, ElementCells(agent.deps.models, agent.deps.datasets), log


def budget_cases(document_id, other=None):
    cell = {"document_id": document_id, "sheet": "예산", "row": 2, "column": 2, "contains_line": ["장비"]}
    cases = [{"id": "sheet", "group": "table", "query": "장비 예산", "evidence": [
                  {"document_id": document_id, "sheet": "예산"}]},
             {"id": "cell", "group": "table", "query": "장비 예산", "evidence": [cell]},
             {"id": "wrong-cell", "group": "table", "query": "장비 예산", "evidence": [{**cell, "row": 3}]}]
    if other:
        cases.append({"id": "denied", "group": "denied", "query": "장비 예산", "evidence": [
            {"document_id": other, "sheet": "예산"}]})
    return parse_cases(cases)


def test_an_evaluation_scores_what_the_executor_provides_on_one_snapshot(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, cells, models = evaluation(world)
    report = evaluate(session, budget_cases(document_id), 5, variants("all", "off"), cells, models)
    assert report["snapshot"]["documents"] == {document_id: 1}
    assert [variant["name"] for variant in report["variants"]] == ["lexical", "hybrid"]
    for variant in report["variants"]:
        rows = {row["id"]: row for row in variant["cases"]}
        assert rows["sheet"]["hit"] and rows["sheet"]["reciprocal_rank"] > 0
        assert rows["cell"]["hit"] and not rows["wrong-cell"]["hit"]
        assert variant["hit_rate"] == 2 / 3 and variant["by_group"]["table"]["count"] == 3
        assert variant["outcomes"] == {"ok": 3}
    hybrid = report["variants"][1]
    assert {item["channel"] for item in hybrid["channel_outcomes"]} == {"lexical", "dense"}
    assert {item["channel"] for item in report["variants"][0]["channel_outcomes"]} == {"lexical"}
    assert [model["task_type"] for model in hybrid["models_used"]] == ["embedding"]
    assert report["variants"][0]["models_used"] == [] and report["embedding_spaces"]
    assert "장비" not in json.dumps(report["variants"][0]["cases"], ensure_ascii=False)  # ids and ranks only


def test_the_same_snapshot_gives_the_same_metrics_whatever_the_response_time(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, cells, models = evaluation(world)

    def stable(report):
        return [[{key: value for key, value in row.items() if key != "latency_ms"} for row in variant["cases"]]
                for variant in report["variants"]]
    first = evaluate(session, budget_cases(document_id), 5, variants("all", "off"), cells, models)
    second = evaluate(session, budget_cases(document_id), 5, variants("all", "off"), cells, models)
    assert stable(first) == stable(second) and first["snapshot"] == second["snapshot"]


def test_unreadable_documents_are_not_in_the_result_and_not_counted(world):
    mine = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    other = world.upload(budget_xlsx(), name="other.xlsx", actor=OTHER).document_id
    world.run()
    session, cells, models = evaluation(world)
    report = evaluate(session, budget_cases(mine, other), 5, variants("lexical", "off"), cells, models)
    assert other not in report["snapshot"]["documents"] and other not in json.dumps(report)
    denied = next(row for row in report["variants"][0]["cases"] if row["id"] == "denied")
    assert not denied["hit"] and all(item["document_id"] == mine for item in denied["returned"])


def test_a_variant_that_did_not_run_what_it_names_stops_the_evaluation(world, monkeypatch):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, cells, models = evaluation(world)
    with pytest.raises(EvaluationError, match="no case was reranked"):  # no reranking model is registered
        evaluate(session, budget_cases(document_id), 5, variants("lexical", "on"), cells, models)
    monkeypatch.setattr(world.stores.indexes, "vectors", None)  # no vector index: the snapshot has no space
    no_dense, cells, models = evaluation(world)
    assert not no_dense.snapshot.embedding_spaces
    with pytest.raises(EvaluationError, match="dense"):
        evaluate(no_dense, budget_cases(document_id), 5, variants("hybrid", "off"), cells, models)


def test_a_changed_snapshot_stops_the_evaluation(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, cells, models = evaluation(world)
    session.generations[document_id] = 2  # the pinned state is no longer what the snapshot shows
    with pytest.raises(EvaluationError, match="snapshot"):
        evaluate(session, budget_cases(document_id), 5, variants("lexical", "off"), cells, models)
