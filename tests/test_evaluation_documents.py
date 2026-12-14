"""Cases resolved against the metadata stored at upload (issue #56 follow-up): what a document's source units say
decides which place a case may name, what the place means, and which cases cannot be found at all. Pure rules on a
described document, then a real CSV, TXT, DOCX and XLSX through ingestion, search and evaluation (memory stores)."""
import unicodedata

import pytest
from indexer.evaluation.cases import CaseError, parse_cases
from indexer.evaluation.documents import (
    CaseProblems,
    DocumentInfo,
    UnitInfo,
    UnresolvableEvidence,
    resolve_evidence,
)
from indexer.evaluation.runner import evaluate, variants

from tests.support.agent import agent_world
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import OTHER, docx_bytes
from tests.test_evaluation import evaluation, one
from tests.test_text_formats import CSV_ROWS, delimited


def info(format_, *units) -> DocumentInfo:
    return DocumentInfo(format_, tuple(UnitInfo(kind, ordinal, label, f"{kind}-{ordinal}")
                                       for kind, ordinal, label in units))


WHOLE = info("csv", ("whole_file", 1, None))
PDF = info("pdf", *[("page", number, str(number)) for number in range(1, 6)])
XLSX = info("xlsx", ("sheet", 1, "예산"), ("sheet", 2, "Notes"))
HWP = info("hwp", ("section", 1, None), ("section", 2, None))
HWPX = info("hwpx", ("section", 1, "Contents/section0.xml"))


def resolved(document: DocumentInfo, **fields):
    return resolve_evidence(one(None, **fields), document)


# --- what a place means, from the document's stored units -------------------------------------------------------


def test_a_whole_file_has_no_place_and_its_evidence_means_its_one_unit():
    for fields in ({}, {"row": 2, "column": 3}, {"a1_range": "B2:C9"}, {"contains_line": ["x"]}):
        assert resolved(WHOLE, **fields).unit_id == "whole_file-1"
    for fields in ({"page": 1}, {"sheet": "s"}, {"slide": 1}, {"section": 1}):
        with pytest.raises(UnresolvableEvidence, match="whole file"):
            resolved(WHOLE, **fields)


def test_a_document_of_several_units_needs_its_place_and_the_place_must_exist():
    assert resolved(PDF, page=3).unit_id == "page-3"
    with pytest.raises(UnresolvableEvidence, match="page 9 does not exist.*1-5"):
        resolved(PDF, page=9)
    with pytest.raises(UnresolvableEvidence, match="name which one"):
        resolved(PDF, row=2)
    with pytest.raises(UnresolvableEvidence, match="no slides"):
        resolved(PDF, slide=1)
    with pytest.raises(UnresolvableEvidence, match="a1_range goes with a sheet"):
        resolved(PDF, page=1, a1_range="A1")
    assert resolved(HWP, section=2).unit_id == "section-2"


def test_a_sheet_is_named_by_its_name_whatever_the_normalization_or_case():
    assert resolved(XLSX, sheet="예산").unit_id == "sheet-1"
    assert resolved(XLSX, sheet=unicodedata.normalize("NFD", "예산")).unit_id == "sheet-1"
    assert resolved(XLSX, sheet=" notes ").unit_id == "sheet-2"
    assert resolved(XLSX, sheet="예산", a1_range="B2").a1_range == "B2"
    with pytest.raises(UnresolvableEvidence, match="no sheet of that name.*Notes"):
        resolved(XLSX, sheet="없는 시트")


def test_a_paragraph_is_for_hwp_sections_only_and_a_unit_list_must_exist():
    assert resolved(HWP, section=1, paragraph=3).paragraph == 3
    with pytest.raises(UnresolvableEvidence, match="HWPX"):
        resolved(HWPX, section=1, paragraph=3)
    assert resolved(HWPX, section=1).unit_id == "section-1"  # an HWPX section itself is found by its unit
    with pytest.raises(UnresolvableEvidence, match="processed again"):
        resolved(info("pdf"), page=1)


def test_resolving_never_changes_what_the_case_says():
    evidence = one(None, sheet="예산", row=2)
    assert resolve_evidence(evidence, XLSX).key() == evidence.key()


# --- through ingestion, search and evaluation ------------------------------------------------------------------


@pytest.fixture
def world(request):
    return agent_world(request, "memory")


def case(document_id, case_id="c", query="장비 예산", **evidence):
    return {"id": case_id, "query": query, "evidence": [{"document_id": document_id, **evidence}]}


def run(world, raw_cases, actor=None):
    session, content, models = evaluation(world, actor)
    report = evaluate(session, parse_cases(raw_cases), 5, variants("lexical", "off"), content, models)
    return {row["id"]: row for row in report["variants"][0]["cases"]}, report, session


def test_a_csv_is_evaluated_by_its_rows_and_columns_without_naming_a_place(world):
    document_id = world.upload(delimited(CSV_ROWS, encoding="cp949"), name="b.csv",
                           source_reading={"header": "first_row"}).document_id
    world.run()
    rows, report, _ = run(world, [
        case(document_id, "cell", row=2, column=2, contains_line=["장비"]),  # 영업 / 장비
        case(document_id, "range", a1_range="B2:B2", contains_line=["장비"]),
        case(document_id, "wrong", row=3, column=2, contains_line=["장비"]),  # 소모품
        case(document_id, "headers", contains_line=["금액(원)", "300"])])
    assert rows["cell"]["hit"] and rows["range"]["hit"] and rows["headers"]["hit"]
    assert not rows["wrong"]["hit"] and rows["wrong"]["located_hit"]  # the table was found, the cell was not
    assert report["unresolved_cases"] == []


def test_a_text_and_a_word_document_are_evaluated_by_their_lines(world):
    text = world.upload("설비비는 1,200원이다.\n\n연구비는 별도이다.".encode("cp949"), name="a.txt").document_id
    word = world.upload(docx_bytes("교육혁신 사업 예산은 1,200원이다."), name="a.docx").document_id
    world.run()
    rows, _, _ = run(world, [case(text, "txt", "설비비 연구비", contains_line=["연구비는 별도"]),
                             case(word, "docx", "교육혁신 예산", contains_line=["교육혁신"]),
                             case(word, "miss", "교육혁신 예산", contains_line=["없는 말"])])
    assert rows["txt"]["hit"] and rows["docx"]["hit"] and not rows["miss"]["hit"] and rows["miss"]["located_hit"]


def test_a_place_the_document_does_not_have_stops_the_evaluation_before_any_search(world):
    csv = world.upload(delimited(CSV_ROWS), name="b.csv").document_id
    sheet = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    session, content, models = evaluation(world)
    cases = parse_cases([case(csv, "a", page=3), case(sheet, "b", sheet="없는 시트"), case(sheet, "c", row=2),
                         case(sheet, "ok", sheet="예산")])
    with pytest.raises(CaseProblems) as caught:
        evaluate(session, cases, 5, variants("lexical", "off"), content, models)
    assert [line.split(":")[0] for line in caught.value.problems] == ["case a, evidence 1", "case b, evidence 1",
                                                                      "case c, evidence 1"]  # all listed at once
    assert isinstance(caught.value, CaseError) and session.calls == 0  # nothing was searched


def test_a_sheet_name_in_another_normalization_still_finds_the_sheet(world):
    document_id = world.upload(budget_xlsx(), name="budget.xlsx").document_id
    world.run()
    rows, _, _ = run(world, [case(document_id, "nfd", sheet=unicodedata.normalize("NFD", "예산"), row=2, column=2,
                                  contains_line=["장비"])])
    assert rows["nfd"]["hit"]


def test_a_document_the_requester_cannot_read_is_not_described_and_cannot_be_found(world):
    other = world.upload(delimited(CSV_ROWS), name="o.csv", actor=OTHER).document_id
    mine = world.upload(delimited(CSV_ROWS), name="m.csv").document_id
    world.run()
    # a place that cannot exist is not reported for it either: nothing about a document that is not readable is told
    rows, report, _ = run(world, [case(other, "theirs", page=9), case(mine, "mine", row=2)])
    assert report["unresolved_cases"] == ["theirs"] and not rows["theirs"]["hit"] and not rows["theirs"]["located_hit"]
    assert other not in str(report["snapshot"]) and other not in str(rows["theirs"]["returned"])
    assert rows["mine"]["located_hit"]
    missing = run(world, [case("00000000-0000-0000-0000-000000000000", "gone")])[1]["unresolved_cases"]
    assert missing == ["gone"]  # a missing document looks the same as one that is not readable
