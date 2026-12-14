"""Retrieval evaluation (issue #54): the case file, where evidence is judged to be, the metrics, and an evaluation run
through the tool executor over a real snapshot (memory stores; no SQL is involved)."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from indexer.evaluation.assembly import evaluation_agent
from indexer.evaluation.cases import CaseError, Evidence, parse_cases
from indexer.evaluation.content import ElementContent
from indexer.evaluation.documents import resolve_cases
from indexer.evaluation.location import evidence_matches, locates, matches_terms
from indexer.evaluation.metrics import score_hits, summarize
from indexer.evaluation.runner import comparison, evaluate, execution, run_variant, score_case, variants
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog, SearchCall, Unreadable

from tests.support.agent import agent_world
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import OTHER, context

DOC = "doc"


def hit(document_id=DOC, *, excerpt="", unit="u1", **location):
    """A hit located in source unit `unit` (the id every location of a hit carries)."""
    return {"element_ref": {"document_id": document_id, "generation": 1, "element_id": "e1"}, "excerpt": excerpt,
            "source_locations": [{"document_id": document_id, "source_unit_id": unit, "unit_kind": "page",
                                  **location}]}


class FakeContent:
    """What lies in an evidence's source range: the readings `readings` returns for any hit and evidence."""

    def __init__(self, readings=()):
        self._readings = list(readings)

    def readings(self, _hit, _expected, _locations):
        return self._readings


no_cells = FakeContent()


def one(unit="u1", **fields) -> Evidence:
    """An evidence as written, resolved to source unit `unit` (what `documents.resolve_evidence` does from a
    document's stored metadata; `unit=None`: not resolved)."""
    written = parse_cases([{"id": "c", "query": "q", "evidence": [{"document_id": DOC, **fields}]}])[0].evidence[0]
    return replace(written, unit_id=unit)


def resolved_cases(raw):
    """Cases whose evidence all lie in source unit `u1`, the unit `hit` and `search_call` place their hits in."""
    return [replace(case, evidence=tuple(replace(item, unit_id="u1") for item in case.evidence))
            for case in parse_cases(raw)]


# --- the case file -----------------------------------------------------------------------------------------------


def test_the_former_case_format_is_read_unchanged():
    cases = parse_cases([{"id": "table-001", "group": "table", "query": "2026년 설비비는 얼마인가요?", "evidence": [
        {"document_id": "d", "page": 5, "row": 2, "column": 4, "contains_line": ["설비비", "2026년", "15.25"]}]}])
    [evidence] = cases[0].evidence
    assert (cases[0].group, evidence.page, evidence.row, evidence.column) == ("table", 5, 2, 4)
    assert evidence.contains_line == ("설비비", "2026년", "15.25")
    assert parse_cases([{"id": "x", "query": "q", "evidence": [{"document_id": "d", "page": 1}]}])[0].group == "general"


@pytest.mark.parametrize("evidence", [
    {"document_id": "d", "page": 1, "slide": 2},  # two places
    {"document_id": "d", "page": 0},  # counted from 1
    {"document_id": "d", "sheet": "s", "a1_range": "A:B"},  # not a cell or range of cells
    {"document_id": "d", "sheet": "s", "a1_range": "not a range"},
    {"document_id": "d", "slide": 1, "paragraph": 1},  # a paragraph belongs to a section
    {"document_id": "d", "sheet": " "},
    {"document_id": "d", "page": 1, "row": 0},
    {"document_id": "d", "page": 1, "contains_line": "text"},
    {"document_id": "d", "page": 1, "unknown": 1},
    {"page": 1},
])
def test_an_evidence_that_is_not_well_formed_is_refused(evidence):
    with pytest.raises(CaseError):
        parse_cases([{"id": "c", "query": "q", "evidence": [evidence]}])


def test_the_place_is_optional_in_the_case_file_because_a_whole_file_has_none():
    for raw in ({"document_id": "d"}, {"document_id": "d", "row": 2, "column": 3},
                {"document_id": "d", "a1_range": "b2:c9", "contains_line": ["x"]}):
        [evidence] = parse_cases([{"id": "c", "query": "q", "evidence": [raw]}])[0].evidence
        assert evidence.unit_id is None  # what it means is read from the document's metadata


def test_cases_need_unique_ids_queries_and_evidence_and_repeated_evidence_is_one():
    evidence = {"document_id": "d", "page": 1}
    for bad in ([], [{"id": "a", "query": "q", "evidence": []}], [{"id": "a", "query": " ", "evidence": [evidence]}],
                [{"id": "a", "query": "q", "evidence": [evidence]}] * 2):
        with pytest.raises(CaseError):
            parse_cases(bad)
    assert len(parse_cases([{"id": "a", "query": "q", "evidence": [evidence, dict(evidence)]}])[0].evidence) == 1


def test_resolving_a_unit_does_not_change_what_an_evidence_says():
    assert one("p4", page=4).key() == one(None, page=4).key()


# --- where evidence is --------------------------------------------------------------------------------------------


def test_an_evidence_is_where_its_source_unit_is():
    assert evidence_matches(one("p4", page=4), hit(unit="p4"), no_cells)
    assert not evidence_matches(one("p4", page=4), hit(unit="p5"), no_cells)
    assert not evidence_matches(one("p4", page=4), hit("other", unit="p4"), no_cells)
    assert not evidence_matches(one(None, page=4), hit(unit="p4"), no_cells)  # not resolved: located nowhere


def test_contains_line_needs_one_reading_of_the_source_range_with_every_text():
    content = FakeContent(["교육 계획", "설비비 | 2026년 | 15.25"])
    assert evidence_matches(one(page=1, contains_line=["설비비", "15.25"]), hit(), content)
    assert not evidence_matches(one(page=1, contains_line=["교육", "15.25"]), hit(), content)
    # the hit's excerpt is a view and decides nothing; a place alone is met by the element being there
    assert not evidence_matches(one(page=1, contains_line=["15.25"]), hit(excerpt="15.25"), no_cells)
    assert evidence_matches(one(page=1), hit(), no_cells)
    assert not matches_terms(["15"], "설비비 15.25")  # a number is a whole number
    assert not matches_terms(["15"], "115")
    assert matches_terms(["15"], "설비비 15원")


def test_a_paragraph_narrows_an_hwp_section_and_counts_from_one():
    place = {"unit_kind": "section", "paragraph_path": [1, 4]}  # the document model counts from 0
    assert evidence_matches(one("s2", section=2), hit(unit="s2", **place), no_cells)
    assert evidence_matches(one("s2", section=2, paragraph=5), hit(unit="s2", **place), no_cells)
    assert not evidence_matches(one("s2", section=2, paragraph=4), hit(unit="s2", **place), no_cells)
    assert not evidence_matches(one("s1", section=1), hit(unit="s2", **place), no_cells)
    assert not evidence_matches(one("s2", section=2, paragraph=1), hit(unit="s2", unit_kind="section"), no_cells)


def test_an_a1_range_narrows_a_sheet_or_a_files_table_by_the_range_the_hit_holds():
    sheet = {"unit_kind": "sheet", "unit": "sh1", "a1_range": "A1:E7"}
    assert evidence_matches(one("sh1", sheet="예산"), hit(**sheet), FakeContent(["x"]))
    assert evidence_matches(one("sh1", sheet="예산", a1_range="c3"), hit(**sheet), FakeContent(["x"]))
    assert evidence_matches(one("sh1", sheet="예산", a1_range="B2:E7"), hit(**sheet), FakeContent(["x"]))
    assert not evidence_matches(one("sh1", sheet="예산", a1_range="F2"), hit(**sheet), FakeContent(["x"]))
    assert not evidence_matches(one("sh1", sheet="예산", a1_range="A1:E8"), hit(**sheet), FakeContent(["x"]))
    assert not evidence_matches(one("sh1", sheet="예산", a1_range="C3"), hit(unit="sh1"), FakeContent(["x"]))
    # a CSV is one whole-file unit with no sheet: its rows and columns are the range
    csv = hit(unit="f1", unit_kind="whole_file", a1_range="A1:D40")
    assert evidence_matches(one("f1", a1_range="B2:C9"), csv, FakeContent(["x"]))
    assert not evidence_matches(one("f1", a1_range="B2:E9"), csv, FakeContent(["x"]))
    assert not evidence_matches(one("f1", a1_range="B2"), hit(unit="f1", unit_kind="whole_file"), FakeContent(["x"]))


def test_a_range_needs_readings_inside_it():
    table = hit()
    assert evidence_matches(one(page=4, row=2, column=2, contains_line=["설비비", "2026년", "15.25"]), table,
                            FakeContent(["설비비 2026년 15.25"]))
    assert not evidence_matches(one(page=4, row=2, column=2, contains_line=["연구비"]), table,
                                FakeContent(["설비비 2026년 15.25"]))
    assert evidence_matches(one(page=4, row=3, column=2), table, FakeContent(["any"]))  # the cell exists
    assert not evidence_matches(one(page=4, row=9, column=2), table, FakeContent())  # nothing lies in the range


def test_finding_the_element_is_kept_apart_from_finding_the_evidence():
    table = hit()
    content = FakeContent(["설비비 15.25"])
    wrong = one(page=4, row=2, column=2, contains_line=["연구비"])
    assert locates(wrong, table) and not evidence_matches(wrong, table, content)
    scored = score_hits([wrong], [table], lambda e, h: evidence_matches(e, h, content), locates)
    assert scored["located_hit"] and not scored["hit"] and scored["located_reciprocal_rank"] == 1
    assert scored["reciprocal_rank"] == 0


def fragments(*pairs):
    return SimpleNamespace(fragments=[SimpleNamespace(source_unit_id=unit, row_range=SimpleNamespace(
        start_row=first, end_row=last)) for unit, first, last in pairs])


def test_the_source_range_is_cut_to_the_fragments_of_its_pages_then_to_its_rows_column_and_a1_range():
    table = fragments(("p4", 0, 5), ("p5", 6, 9))
    windows = ElementContent._windows
    place = {"a1_range": "B3:F12"}
    assert windows(table, one(page=4), [place], {"p4"}) == [(0, 5, None, None)]
    assert windows(table, one(page=5, column=2), [place], {"p5"}) == [(6, 9, 1, 1)]  # a page, a column
    assert windows(table, one(page=4, row=8), [place], {"p4"}) == []  # row 8 is on the second page's fragment
    assert windows(table, one(page=5, row=8), [place], {"p5"}) == [(7, 7, None, None)]
    assert windows(table, one(page=4), [place], set()) == []
    # a sheet cell is the table's origin plus its position: B3:F12 starts at row 3, column 2
    assert windows(table, one(sheet="s", a1_range="C4:D5"), [place], {"p4", "p5"}) == [(1, 2, 1, 2)]
    assert windows(table, one(sheet="s", a1_range="C4:D5", column=1), [place], {"p4"}) == []  # column 1 is B


# --- metrics ------------------------------------------------------------------------------------------------------


def test_scores_are_hit_recall_and_the_reciprocal_rank_of_the_first_expected_hit():
    expected = [one("p1", page=1), one("p2", page=2), one("p3", page=3)]
    hits = [hit(unit="p9"), hit(unit="p2"), hit(unit="p2"), hit(unit="p1")]
    scored = score_hits(expected, hits, lambda evidence, item: evidence_matches(evidence, item, no_cells), locates)
    assert scored == {"hit": True, "recall": 2 / 3, "reciprocal_rank": 0.5, "first_rank": 2, "located_hit": True,
                      "located_reciprocal_rank": 0.5}
    assert score_hits(expected, [], lambda *_: True, lambda *_: True)["reciprocal_rank"] == 0


def test_summary_means_percentiles_and_groups():
    rows = [{"group": "g" if index < 2 else "h", "hit": index != 1, "recall": 1 if index != 1 else 0,
             "reciprocal_rank": 1 / (index + 1) if index != 1 else 0, "located_hit": True,
             "located_reciprocal_rank": 1, "latency_ms": 10 * (index + 1)}
            for index in range(4)]
    result = summarize(rows)
    assert result["hit_rate"] == 0.75 and result["p50_ms"] == 20 and result["p95_ms"] == 40
    assert result["by_group"]["g"] == {"count": 2, "hit_rate": 0.5, "recall": 0.5, "mrr": 0.5, "located_hit_rate": 1,
                                   "located_mrr": 1}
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
    return session, ElementContent(agent.deps.models, agent.deps.datasets), log


def budget_cases(document_id, other=None):
    cell = {"document_id": document_id, "sheet": "예산", "row": 2, "column": 2, "contains_line": ["장비"]}
    cases = [{"id": "sheet", "group": "table", "query": "장비 예산", "evidence": [
                  {"document_id": document_id, "sheet": "예산"}]},
             {"id": "cell", "group": "table", "query": "장비 예산", "evidence": [cell]},
             {"id": "wrong-cell", "group": "table", "query": "장비 예산", "evidence": [{**cell, "row": 3}]},
             # the same cell by its A1 range, and a range that does not hold it (B3 is 소모품)
             {"id": "a1", "group": "table", "query": "장비 예산", "evidence": [
                 {"document_id": document_id, "sheet": "예산", "a1_range": "B2", "contains_line": ["장비"]}]},
             {"id": "outside", "group": "table", "query": "장비 예산", "evidence": [
                 {"document_id": document_id, "sheet": "예산", "a1_range": "B3", "contains_line": ["장비"]}]},
             # row, column and value of one cell, with the headers over and beside it
             {"id": "headers", "group": "table", "query": "장비 예산", "evidence": [
                 {"document_id": document_id, "sheet": "예산", "contains_line": ["금액(원)", "300"]}]}]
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
        assert rows["cell"]["hit"] and rows["a1"]["hit"] and rows["headers"]["hit"]
        assert not rows["wrong-cell"]["hit"] and not rows["outside"]["hit"]
        assert rows["wrong-cell"]["located_hit"] and rows["outside"]["located_hit"]  # the table was found
        assert variant["overall"]["hit_rate"] == 4 / 6 and variant["overall"]["by_group"]["table"]["count"] == 6
        assert variant["outcomes"] == {"ok": 6} and variant["execution"]["completed"] == 6
    hybrid = report["variants"][1]
    assert {item["channel"] for item in hybrid["channel_outcomes"]} == {"lexical", "dense"}
    assert {item["channel"] for item in report["variants"][0]["channel_outcomes"]} == {"lexical"}
    assert [model["task_type"] for model in hybrid["models_used"]] == ["embedding"]
    assert report["variants"][0]["models_used"] == [] and report["embedding_spaces"]
    assert report["comparison"]["case_count"] == 6 and report["comparison"]["excluded"] == []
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
    with pytest.raises(EvaluationError, match="no case ran as the variant names"):  # no reranking model is registered
        evaluate(session, budget_cases(document_id), 5, variants("lexical", "on"), cells, models)
    monkeypatch.setattr(world.stores.indexes, "vectors", None)  # no vector index: the snapshot has no space
    no_dense, cells, models = evaluation(world)
    assert not no_dense.snapshot.embedding_spaces
    with pytest.raises(EvaluationError, match="no case ran as the variant names"):
        evaluate(no_dense, budget_cases(document_id), 5, variants("hybrid", "off"), cells, models)


def test_a_changed_snapshot_stops_the_evaluation(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, cells, _models = evaluation(world)
    cases = resolve_cases(session, budget_cases(document_id)).cases
    session.generations[document_id] = 2  # the pinned state is no longer what the snapshot shows
    with pytest.raises(EvaluationError, match="snapshot"):
        run_variant(session, cases, 5, variants("lexical", "off")[0], cells)


def search_call(*, dense="ok", lexical="ok", reranked=3, retrieved=3, rerank_failed=False, page=1):
    hits = [{**hit(unit=f"u{page}"), "rank": 1}]
    channels = [{"channel": "lexical", "outcome": lexical}]
    if dense is not None:
        channels.append({"channel": "dense", "embedding_contract": "c", "outcome": dense})
    return SearchCall("ok", hits, {"reranked_count": reranked, "retrieved_count": retrieved}, channels, 5.0,
                      rerank_failed)


def test_each_case_is_classified_by_what_its_search_really_ran():
    hybrid_rerank = variants("hybrid", "on")[0]
    assert execution(hybrid_rerank, search_call()) == ("completed", None)
    assert execution(hybrid_rerank, search_call(dense="error"))[0] == "failed"
    assert execution(hybrid_rerank, search_call(dense=None))[0] == "failed"  # no dense space was searched
    assert execution(hybrid_rerank, search_call(dense="not_applicable"))[0] == "not_applicable"
    assert execution(hybrid_rerank, search_call(dense="partial"))[0] == "partial"
    assert execution(hybrid_rerank, search_call(lexical="error"))[0] == "failed"  # a requested channel failed
    assert execution(hybrid_rerank, search_call(reranked=None))[0] == "failed"
    assert execution(hybrid_rerank, search_call(reranked=None, rerank_failed=True))[1] == \
        "reranking: the model failed"
    assert execution(hybrid_rerank, search_call(reranked=None, retrieved=0))[0] == "not_applicable"
    assert execution(variants("lexical", "off")[0], search_call(dense=None, reranked=None))[0] == "completed"
    # one of several dense spaces failing beside one that worked is partial, not completed
    two_spaces = search_call()
    two_spaces.channels_used.append({"channel": "dense", "embedding_contract": "d", "outcome": "error"})
    assert execution(variants("hybrid", "off")[0], two_spaces)[0] == "partial"


class Fake:
    def __init__(self, calls):
        self.calls = iter(calls)

    def search(self, *_args, **_kwargs):
        return next(self.calls)

    def check_snapshot(self):
        pass


def numbered(count):
    return resolved_cases([{"id": str(index), "query": "q", "evidence": [{"document_id": DOC, "page": 1}]}
                        for index in range(count)])


def test_all_cases_and_the_same_cases_are_two_measurements():
    cases = numbered(3)
    lexical, hybrid = variants("all", "off")
    one = run_variant(Fake([search_call(dense=None, page=1)] * 3), cases, 5, lexical, no_cells)
    two = run_variant(Fake([search_call(), search_call(dense="error", page=2), search_call(dense="not_applicable")]),
                      cases, 5, hybrid, no_cells)
    assert two["execution"] == {"completed": 1, "not_applicable": 1, "partial": 0, "failed": 1}
    assert two["overall"]["count"] == 3 and two["overall"]["hit_rate"] == 2 / 3  # all cases, as served
    result = comparison([one, two])
    assert result["case_count"] == 2 and result["excluded"] == [
        {"id": "1", "execution": {"lexical": "completed", "hybrid": "failed"},
         "unreadable": {"lexical": 0, "hybrid": 0}}]
    assert {name: scores["count"] for name, scores in result["variants"].items()} == {"lexical": 2, "hybrid": 2}
    assert comparison([one, run_variant(Fake([search_call(dense="error")] * 2 + [search_call()]), cases, 5, hybrid,
                                        no_cells)])["case_count"] == 1


def test_a_variant_in_which_no_case_ran_as_named_stops_the_evaluation():
    hybrid = variants("hybrid", "off")[0]
    for outcome in ("error", "not_applicable"):
        with pytest.raises(EvaluationError):
            run_variant(Fake([search_call(dense=outcome)] * 2), numbered(2), 5, hybrid, no_cells)


def test_a_change_of_the_requesters_access_during_the_evaluation_stops_it(world, monkeypatch):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, content, models = evaluation(world)
    assert session.readable == {document_id}
    monkeypatch.setattr(session, "_readable", lambda: frozenset())  # the document is deleted or its scope changed
    with pytest.raises(EvaluationError, match="access"):
        evaluate(session, budget_cases(document_id), 5, variants("lexical", "off"), content, models)


def test_a_cell_is_only_in_an_element_that_has_cells(world):
    from tests.support.ingestion import docx_bytes
    document_id = world.upload(docx_bytes("2024년 교육혁신 사업 예산은 1,200원이다."), name="a.docx").document_id
    world.run()
    _session, content, _ = evaluation(world)
    element = world.stores.models.list_elements(document_id, 1, element_type="text").items[0]
    ref = {"document_id": document_id, "generation": 1, "element_id": element.element_id}
    assert list(content.readings({"element_ref": ref}, one(page=1), [])) == ["2024년 교육혁신 사업 예산은 1,200원이다."]
    assert list(content.readings({"element_ref": ref}, one(page=1, row=1), [])) == []  # text holds no cell
    assert list(content.readings({"element_ref": ref}, one(page=1, column=1), [])) == []


def test_a_large_table_is_read_whole_in_tiles_and_judged_like_a_small_one(world, monkeypatch):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, content, models = evaluation(world)
    whole = evaluate(session, budget_cases(document_id), 5, variants("lexical", "off"), content, models)
    monkeypatch.setattr("indexer.evaluation.content.MAX_CELLS", 4)  # tiles of a few cells
    tiled = evaluate(session, budget_cases(document_id), 5, variants("lexical", "off"), content, models)

    def hits(report):
        return {row["id"]: (row["hit"], row["located_hit"]) for row in report["variants"][0]["cases"]}
    assert hits(tiled) == hits(whole) and hits(whole)["headers"] == (True, True)


def budget_table(world):
    """(the content reader, the xlsx's dataset table element, its ElementRef contract and the ref as a hit has it)."""
    from indexer.element_types.bundle import element_ref
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    _session, content, _ = evaluation(world)
    [table] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items
               if item.extension and item.extension.data.get("representation") == "dataset"]
    return content, table, element_ref(table)


def test_a_cells_read_says_whether_cells_were_left_out(world):
    content, table, ref = budget_table(world)
    datasets = content.datasets
    dataset = datasets.dataset(table)
    whole, cut = datasets.read_cells(ref, table, dataset)
    assert not cut and len(whole) >= 30
    few, cut = datasets.read_cells(ref, table, dataset, limit=3)
    assert cut and len(few) == 3 and datasets.cells(ref, table, dataset, limit=3) == few
    exact, cut = datasets.read_cells(ref, table, dataset, limit=len(whole))
    assert not cut and exact == whole  # exactly the limit is not a cut


def test_a_cut_read_is_split_until_every_part_is_whole_and_never_taken_for_the_range(world, monkeypatch):
    content, table, ref = budget_table(world)
    dataset, read = content.datasets.dataset(table), content.datasets.read_cells
    whole = content._cells(ref, table, dataset, (0, 6), (0, 4))
    calls = []

    def small_reads(ref_, element, dataset_, *, rows=None, columns=None, limit=None):
        found, _cut = read(ref_, element, dataset_, rows=rows, columns=columns)
        calls.append((rows, columns))
        cells = sorted(found.items())
        return dict(cells[:2]), len(cells) > 2  # the store cuts every read at two cells
    monkeypatch.setattr(content.datasets, "read_cells", small_reads)
    assert content._cells(ref, table, dataset, (0, 6), (0, 4)) == whole
    assert len(calls) > 3
    monkeypatch.setattr(content.datasets, "read_cells", lambda *a, **k: ({}, True))  # a cell the store cannot read
    with pytest.raises(Unreadable):
        content._cells(ref, table, dataset, (0, 0), (0, 0))


def cross_tab_xlsx(merged: bool) -> bytes:
    """A cross tab: years over the columns, row names left (merged over two rows when `merged`)."""
    import io

    from openpyxl import Workbook
    book = Workbook()
    sheet = book.active
    sheet.title = "예산"
    if merged:
        sheet.append(["구분", "세목", "2025년", "2026년"])
        sheet.append(["설비", "국내", 10, 15.25])
        sheet.append([None, "해외", 20, 30.5])
        sheet.append(["운영", "인건", 40, 50.75])
        sheet.append([None, "경비", 60, 70.5])
        sheet.merge_cells("A2:A3")
        sheet.merge_cells("A4:A5")
    else:
        sheet.append(["구분", "2025년", "2026년"])
        sheet.append(["설비비", 10, 15.25])
        sheet.append(["운영비", 20, 30.5])
        sheet.append(["교육비", 40, 50.75])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def table_readings(world, data, evidence):
    from indexer.element_types.bundle import element_ref
    document_id = world.upload(data, name="cross.xlsx").document_id
    world.run()
    _session, content, _ = evaluation(world)
    [table] = [item for item in world.stores.models.list_elements(document_id, 1, element_type="table").items]
    units = {location.source_unit_id for location in table.source_locations}
    locations = [{"source_unit_id": unit} for unit in units]
    return list(content.readings({"element_ref": element_ref(table).to_contract()}, evidence, locations)), table


def test_a_cross_tab_cell_is_read_with_its_row_name_and_its_source_column_header(world):
    readings, _table = table_readings(world, cross_tab_xlsx(False), one(sheet="예산"))
    assert any(matches_terms(["설비비", "2026년", "15.25"], reading) for reading in readings), readings
    assert not any(matches_terms(["설비비", "2026년", "30.5"], reading) for reading in readings)
    assert not any(matches_terms(["운영비", "2025년", "15.25"], reading) for reading in readings)


def test_a_row_header_merged_over_rows_names_each_of_them(world):
    readings, _ = table_readings(world, cross_tab_xlsx(True), one(sheet="예산"))
    for terms in (["설비", "국내", "2026년", "15.25"], ["설비", "해외", "2026년", "30.5"],
                  ["운영", "경비", "2025년", "60"]):
        assert any(matches_terms(terms, reading) for reading in readings), (terms, readings)
    assert not any(matches_terms(["운영", "해외", "30.5"], reading) for reading in readings)


def test_a_grid_tables_cells_are_labelled_like_a_dataset_tables_by_header_cells_and_spans():
    from indexer.evaluation.content import Named, labels
    band = [Named(0, 0, 1, 1, "구분"), Named(0, 1, 1, 2, "2025년"), Named(0, 3, 1, 1, "2026년")]
    named = [Named(1, 0, 2, 1, "설비"), Named(1, 1, 1, 1, "국내")]
    assert labels(1, 2, band, named) == ["2025년", "설비", "국내"]
    assert labels(2, 3, band, named) == ["2026년", "설비"]  # the merged name reaches its second row
    assert labels(3, 3, band, named) == ["2026년"]  # and stops there
    assert labels(0, 2, band, named) == []  # a header cell is read alone


def test_a_refusal_for_the_results_size_is_a_cut_that_is_split_like_the_count_limit(world, monkeypatch):
    from indexer.datasets.errors import QUERY_LIMIT, DatasetQueryError
    content, table, ref = budget_table(world)
    dataset, read = content.datasets.dataset(table), content.datasets.read_cells
    whole = content._cells(ref, table, dataset, (0, 6), (0, 4))

    def refuses_large(ref_, element, dataset_, *, rows=None, columns=None, limit=None):
        if (rows[1] - rows[0] + 1) * (columns[1] - columns[0] + 1) > 3:  # the store refuses results over its size
            raise DatasetQueryError(QUERY_LIMIT, "result too large")
        return read(ref_, element, dataset_, rows=rows, columns=columns)
    monkeypatch.setattr(content.datasets, "read_cells", refuses_large)
    assert content._cells(ref, table, dataset, (0, 6), (0, 4)) == whole
    monkeypatch.setattr(content.datasets, "read_cells", lambda *a, **k: (_ for _ in ()).throw(
        DatasetQueryError(QUERY_LIMIT, "cell over its length limit")))
    with pytest.raises(Unreadable):  # a cell the store cannot return alone: not judged
        content._cells(ref, table, dataset, (0, 0), (0, 0))
    other = DatasetQueryError("QUERY_TIMEOUT", "slow")
    monkeypatch.setattr(content.datasets, "read_cells", lambda *a, **k: (_ for _ in ()).throw(other))
    with pytest.raises(DatasetQueryError):  # any other failure is the store's, and is not hidden as a cut
        content._cells(ref, table, dataset, (0, 0), (0, 0))


def test_the_header_band_is_read_per_columns_and_split_when_cut(world, monkeypatch):
    content, table, _ref = budget_table(world)
    dataset, read = content.datasets.dataset(table), content.datasets.header_band
    whole = content._band(dataset, (0, 4))
    assert [cell.text for cell in whole] == ["부서", "품목", "금액(원)", "수량", "일자"]
    content._bands.clear()

    def cut_over_two_columns(dataset_, columns=None):
        found, cut = read(dataset_, columns)
        return found, cut or (columns[1] - columns[0] + 1 > 2)
    monkeypatch.setattr(content.datasets, "header_band", cut_over_two_columns)
    assert content._band(dataset, (0, 4)) == whole
    content._bands.clear()
    monkeypatch.setattr(content.datasets, "header_band", lambda *a, **k: ([], True))
    with pytest.raises(Unreadable):
        content._band(dataset, (0, 4))


def test_an_unreadable_evidence_is_neither_a_hit_nor_the_end_of_the_evaluation():
    class Unreading:
        def readings(self, *_):
            raise Unreadable("a cell")
    cases = numbered(1)
    call = search_call()
    cases = resolved_cases([{"id": "x", "query": "q", "evidence": [{"document_id": DOC, "page": 1, "row": 1,
                                                                 "contains_line": ["a"]}]}])
    scored, unreadable = score_case(cases[0], call, Unreading())
    assert unreadable == 1 and not scored["hit"] and scored["located_hit"]
    result = run_variant(Fake([call]), cases, 5, variants("lexical", "off")[0], Unreading())
    assert result["unreadable_cases"] == ["x"] and result["cases"][0]["unreadable"] == 1


def test_a_case_with_unreadable_evidence_keeps_its_lower_bound_overall_but_not_the_comparison():
    class Unreading:
        def readings(self, *_):
            raise Unreadable("a cell")
    # two hits and two evidences: each evidence is counted once however many hits it could not be judged against
    case = resolved_cases([{"id": "x", "query": "q", "evidence": [
        {"document_id": DOC, "page": 1, "row": 1, "contains_line": ["a"]},
        {"document_id": DOC, "page": 1, "row": 2, "contains_line": ["b"]}]}])[0]
    call = SearchCall("ok", [{**hit(page_number=1), "rank": 1}, {**hit(page_number=1), "rank": 2}],
                      {"reranked_count": None, "retrieved_count": 2},
                      [{"channel": "lexical", "outcome": "ok"}], 1.0)
    assert score_case(case, call, Unreading())[1] == 2
    lexical = variants("lexical", "off")[0]
    cases = numbered(2) + resolved_cases([{"id": "x", "query": "q", "evidence": [
        {"document_id": DOC, "page": 1, "row": 1, "contains_line": ["a"]}]}])
    first = run_variant(Fake([search_call(dense=None)] * 3), cases, 5, lexical, Unreading())
    second = run_variant(Fake([search_call(dense=None)] * 3), cases, 5, variants("lexical", "on")[0], no_cells)
    assert first["unreadable_cases"] == ["x"] and first["overall"]["count"] == 3  # the lower bound is kept
    result = comparison([first, {**second, "name": "other"}])
    assert result["case_count"] == 2 and [item["id"] for item in result["excluded"]] == ["x"]
    assert result["excluded"][0]["unreadable"] == {"lexical": 1, "other": 0}


def test_a_search_call_that_fails_for_a_dependency_is_a_failed_case_not_the_end(world, monkeypatch):
    from indexer.contract.errors import make_error
    from indexer.tools.common import ToolFailure
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, _content, _ = evaluation(world)
    calls = []
    run = session.agent.deps.executor._dispatch

    def slow_then_fine(call, scope, data):
        calls.append(call)
        if len(calls) == 1:
            raise ToolFailure(make_error("DEPENDENCY_UNAVAILABLE", "down"))
        return run(call, scope, data)
    monkeypatch.setattr(session.agent.deps.executor, "_dispatch", slow_then_fine)
    failed = session.search("장비 예산", 5, channels=("lexical",), rerank=False)
    assert failed.outcome == "error" and failed.hits == [] and execution(variants("lexical", "off")[0], failed)[0] == "failed"
    assert session.search("장비 예산", 5, channels=("lexical",), rerank=False).hits  # the next call is served
    monkeypatch.setattr(session.agent.deps.executor, "_dispatch", lambda *a: (_ for _ in ()).throw(
        ToolFailure(make_error("TOOL_INPUT_INVALID", "bad"))))
    with pytest.raises(EvaluationError):  # a mistake of the setup stops it
        session.search("장비 예산", 5, channels=("lexical",), rerank=False)
    assert document_id


def test_a_dataset_table_whose_dataset_cannot_be_had_is_unreadable_not_read_as_a_grid(world, monkeypatch):
    content, table, ref = budget_table(world)
    location = {"document_id": ref.document_id, "source_unit_id": table.source_locations[0].source_unit_id}
    hit_ = {"element_ref": ref.to_contract()}
    evidence = one(sheet="예산", contains_line=["금액(원)", "300"])
    assert any(matches_terms(evidence.contains_line, reading) for reading in content.readings(hit_, evidence, [location]))
    monkeypatch.setattr(content.datasets, "dataset", lambda element: None)  # the catalog read failed
    with pytest.raises(Unreadable, match="dataset"):  # whatever its size: its small element is not another rule
        list(content.readings(hit_, evidence, [location]))
    case = parse_cases([{"id": "x", "query": "q", "evidence": [{"document_id": ref.document_id, "sheet": "예산",
                                                                  "contains_line": ["300"]}]}])[0]
    case = replace(case, evidence=(replace(case.evidence[0], unit_id=location["source_unit_id"]),))
    call = SearchCall("ok", [{**hit_, "rank": 1, "source_locations": [{**location, "unit_kind": "sheet",
                                                                          "sheet_name": "예산"}]}],
                      {}, [{"channel": "lexical", "outcome": "ok"}], 1.0)
    scored, unreadable = score_case(case, call, content)
    assert unreadable == 1 and not scored["hit"] and scored["located_hit"]  # not judged, never a quiet miss
