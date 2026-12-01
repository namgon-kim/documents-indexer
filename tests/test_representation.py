"""Search representations (contract 5.1, 2.7 `represent`; plan P-06) and the lexical ranking rules (P-10)."""
from indexer.contract.capabilities import RepresentationKind
from indexer.contract.model import Element
from indexer.element_types import default_registry
from indexer.element_types.represent import CHUNK_CHARS, represent_elements
from indexer.embedding_input import byte_size
from indexer.search.embedding import embedding_parts, input_hash
from indexer.search.fusion import reciprocal_rank_fusion
from indexer.search.lexical_index import LexicalEntry, MemoryLexicalIndex
from indexer.search.lexical_rules import canonical_identifier, identifiers, lexical_search
from indexer.store.base import MemoryDatabase

PROVENANCE = {"origin": "source", "confidence": None}


def element(element_id, text, *, document_id="d1", element_type="text", parent=None, order=0, role="body",
            extension=None, page=1):
    data = {"element_id": element_id, "document_id": document_id, "generation": 1, "element_type": element_type,
            "parent_element_id": parent, "order": order, "text": text,
            "source_locations": [{"document_id": document_id, "source_unit_id": "u1", "unit_kind": "page",
                                  "page_number": page}],
            "region_ids": [], "provenance": PROVENANCE, "quality_status": "accepted"}
    if element_type == "text":
        data["text_role"] = role
    if extension:
        data["extension"] = extension
    return Element.model_validate(data)


SECTION = {"type": "section", "version": "1.0.0", "data": {"level": 1, "title": "1장 개요"}}


def _elements(document_id="d1", body="본문 내용입니다."):
    return [element("s1", "1장 개요", document_id=document_id, element_type="section", extension=SECTION),
            element("t1", body, document_id=document_id, parent="s1"),
            element("t2", "목차 1장 2장", document_id=document_id, parent="s1", order=1, role="table_of_contents"),
            element("t3", "- 3 -", document_id=document_id, parent="s1", order=2, role="page_number")]


def _represent(elements):
    return represent_elements(elements, default_registry().get)


def test_representation_ids_are_deterministic_and_change_with_any_immutable_field():
    first, again = _represent(_elements()), _represent(_elements())
    assert [item.representation_id for item in first] == [item.representation_id for item in again]
    other_document = _represent(_elements(document_id="d2"))
    assert not {item.representation_id for item in first} & {item.representation_id for item in other_document}
    changed = _represent(_elements(body="본문 내용이 바뀌었습니다."))
    assert {item.representation_id for item in first} != {item.representation_id for item in changed}
    by_element = {item.element_ids[0]: item for item in first}
    assert by_element["t1"].text == "1장 개요\n본문 내용입니다." and by_element["t1"].section_element_id == "s1"
    assert by_element["t2"].excluded_from_fact_search and "t3" not in by_element  # TOC kept, furniture not
    assert by_element["t1"].content_hash != {item.element_ids[0]: item for item in changed}["t1"].content_hash


def test_long_text_is_split_into_meaning_units_with_overlap():
    body = " ".join(f"문장{index}은 교육혁신 전략의 일부이다." for index in range(400))
    reps = [item for item in _represent([element("t1", body)]) if item.kind == RepresentationKind.BLOCK_CHUNK]
    assert len(reps) > 2 and all(len(item.text) <= CHUNK_CHARS for item in reps)  # no model input limit applies
    assert reps[0].text.split()[-1] in reps[1].text  # overlap keeps context across chunks


def test_grid_tables_give_a_summary_and_labelled_row_groups():
    cells = []
    for row, values in enumerate([["항목", "금액"], ["장비", "100"], ["인건비", "200"]]):
        for col, text in enumerate(values):
            cells.append({"row": row, "col": col, "row_span": 1, "col_span": 1, "is_header": row == 0,
                          "value": {"raw": text, "value": text, "value_type": "text"}, "provenance": PROVENANCE,
                          "quality_status": "accepted"})
    axes = [{"axis_node_id": f"c0.{col}", "orientation": "column", "level": 0, "label": label,
             "parent_axis_node_id": None, "span": {"start_row": 1, "start_col": col, "end_row": 2, "end_col": col},
             "is_total": False, "provenance": PROVENANCE} for col, label in enumerate(["항목", "금액"])]
    table = element("tb", "항목 | 금액\n장비 | 100\n인건비 | 200", element_type="table", extension={
        "type": "table", "version": "1.0.0", "data": {
            "table_kind": "data", "traits": [], "table_complexity": 0, "row_count": 3, "column_count": 2,
            "fragments": [{"source_unit_id": "u1", "row_range": {"start_row": 0, "end_row": 2}}], "cells": cells,
            "axes": axes, "sum_checks": [], "representation": "grid"}})
    reps = _represent([table])
    kinds = [item.kind for item in reps]
    assert kinds == [RepresentationKind.TABLE_SUMMARY, RepresentationKind.TABLE_ROW]
    assert "열: 항목 | 금액" in reps[0].text and "항목: 장비 | 금액: 100" in reps[1].text


def test_embedding_input_is_split_to_the_space_limit_without_cutting_and_hashed_by_rule():
    [item] = [rep for rep in _represent([element("t1", "가나다 " * 300)]) if rep.kind == RepresentationKind.BLOCK_CHUNK][:1]
    [whole] = embedding_parts(item)  # no limit: the representation whole
    assert whole.text == item.text and whole.input_hash == input_hash(item.text)
    parts = embedding_parts(item, 300)
    assert len(parts) > 1 and all(byte_size(part.text) <= 300 for part in parts)
    assert " ".join(part.text for part in parts) == item.text  # consecutive, nothing cut
    assert [(part.start, part.end) for part in parts] == [(item.text.index(part.text, part.start), part.end)
                                                          for part in parts]
    assert [part.input_hash for part in parts] == [part.input_hash for part in embedding_parts(item, 300)]


def test_identifiers_rrf_and_lexical_ranking_rules():
    assert identifiers("코드 ABC - 123 와 v1.2.3, 3.5") == ["abc-123", "v1.2.3"]
    assert canonical_identifier("ＡＢＣ－１２３") == "abc-123"
    fused = reciprocal_rank_fusion([["a", "b"], ["b", "c"]], 3)
    assert [key for key, _ in fused] == ["b", "a", "c"]
    db = MemoryDatabase()
    index = MemoryLexicalIndex(db)
    index.add([LexicalEntry("r1", "d1", "대학 교육혁신 전략"), LexicalEntry("r2", "d1", "산학협력 ABC-123"),
               LexicalEntry("r3", "d1", "학습지원시스템을 구축합니다")])
    from indexer.search import lexical_index as module

    scoped = module._MemoryScoped(index, ["r1", "r2", "r3"])
    assert lexical_search(scoped, "교육혁신", 5)[0][0] == "r1"
    assert lexical_search(scoped, "ＡＢＣ-123", 5)[0][0] == "r2"  # width-folded identifier
    assert lexical_search(scoped, "학습지원 시스템", 5)[0][0] == "r3"  # Korean partial (trigrams)
    assert lexical_search(module._MemoryScoped(index, ["r2"]), "교육혁신", 5) == []  # outside the scope
