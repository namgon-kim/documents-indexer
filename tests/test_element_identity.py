"""Plan F-07 shared identification: SourceUnitId and ElementId (contract 1.1, 2.6, 3.2)."""
import pytest
from indexer.contract.values import BoundingBox
from indexer.element_types.identity import (
    ElementKey,
    SectionKey,
    bbox_position,
    element_ids,
    element_refs,
    source_unit_id,
    text_position,
)

PAGE1, PAGE2 = "page:1", "page:2"
KEYS = [
    SectionKey(title="개요", number_label="1"),
    ElementKey(PAGE1, "text", bbox_position(BoundingBox(x0=0.1, y0=0.2, x1=0.9, y1=0.3)), "body"),
    ElementKey(PAGE2, "table", bbox_position(BoundingBox(x0=0.1, y0=0.4, x1=0.9, y1=0.6))),
    ElementKey(PAGE2, "text", text_position("반복"), "body"),
    ElementKey(PAGE2, "text", text_position("반복"), "body"),
]
INSERTED = ElementKey(PAGE1, "text", bbox_position(BoundingBox(x0=0.1, y0=0.7, x1=0.9, y1=0.8)), "body")


def test_f07_source_unit_id_is_deterministic_and_unique_in_document():
    first = source_unit_id("d1", "page", 1)
    assert first == source_unit_id("d1", "page", 1)
    assert len({first, source_unit_id("d1", "page", 2), source_unit_id("d1", "sheet", 1),
                source_unit_id("d2", "page", 1)}) == 4
    with pytest.raises(ValueError):
        source_unit_id("d1", "page", 0)
    with pytest.raises(ValueError):
        source_unit_id("d1", "folio", 1)


def test_f07_same_keys_give_same_element_ids():
    first = element_ids(KEYS)
    assert first == element_ids(list(KEYS))
    assert len(set(first)) == len(first)  # same-key elements are told apart by occurrence


def test_f07_element_ids_survive_insertion_of_other_elements():
    """2.6: an element made again on reprocessing keeps its id although its list position shifted."""
    old, new = element_ids(KEYS), element_ids([KEYS[0], INSERTED, *KEYS[1:]])
    assert new[0] == old[0] and new[2:] == old[1:]
    assert new[1] not in old


def test_f07_bbox_jitter_below_rounding_keeps_the_id():
    jittered = ElementKey(PAGE1, "text", bbox_position(BoundingBox(x0=0.1001, y0=0.2, x1=0.9, y1=0.3)), "body")
    assert element_ids([jittered]) == element_ids([KEYS[1]])


def test_f07_section_id_uses_parent_path_number_and_title():
    base = element_ids([KEYS[0]])[0]
    assert element_ids([SectionKey(title="요약", number_label="1")])[0] != base
    assert element_ids([SectionKey(title="개요", number_label="2")])[0] != base
    assert element_ids([SectionKey(title="개요", number_label="1", parents=["총칙"])])[0] != base
    with pytest.raises(ValueError):
        ElementKey(PAGE1, "section", text_position("개요")).identity()


def test_f07_region_and_role_are_part_of_the_key():
    key = KEYS[1]
    variants = [ElementKey(PAGE2, key.element_type, key.position, key.text_role),
                ElementKey(PAGE1, key.element_type, key.position, "caption"),
                ElementKey(PAGE1, "figure", key.position)]
    assert len({*element_ids([key]), *(element_ids([variant])[0] for variant in variants)}) == 4


def test_f07_element_refs_carry_generation_and_type():
    refs = element_refs("d1", 2, KEYS)
    assert [ref.element_type for ref in refs] == ["section", "text", "table", "text", "text"]
    assert {ref.generation for ref in refs} == {2}
