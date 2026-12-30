"""Contract 0.4: a request input refuses an unknown `element_type` wherever it names an element, while a stored
record or a received response keeps it as a string."""
import pytest
from indexer.contract.base import ContractModel
from indexer.contract.query import TableQuery
from indexer.contract.search import SearchFilter, SearchRequest
from indexer.contract.tools import CalculateInput, GetRelationsInput, ReadInput, SearchInput
from indexer.contract.values import RequestInput, TypedValue
from indexer.tools.executor import _INPUTS
from pydantic import BaseModel, ValidationError


def ref(element_type: str) -> dict:
    return {"document_id": "d1", "generation": 1, "element_id": "e1", "element_type": element_type}


def value(element_type: str) -> dict:
    return {"raw": "1", "value": "1", "value_type": "integer", "unit": "원", "unit_source": {
        "scope": "column_header", "element_ref": ref(element_type),
        "provenance": {"origin": "source", "confidence": None}}}


INPUTS = {
    "read element_ref": (ReadInput, lambda t: {"mode": "view", "element_ref": ref(t)}),
    "read element_refs": (ReadInput, lambda t: {"mode": "elements", "element_refs": [ref(t)]}),
    "read scan_conditions": (ReadInput, lambda t: {"mode": "scan", "scan_scope": [ref("table")], "scan_conditions": [
        {"field": "amount", "operator": "eq", "value": value(t)}]}),
    "get_relations from": (GetRelationsInput, lambda t: {"from": {"element_ref": ref(t)}, "direction": "both"}),
    "calculate operand": (CalculateInput, lambda t: {"operation": "sum", "operands": [
        {"source": {"evidence_id": "v1"}, "value": value(t)}]}),
    "search filter": (SearchInput, lambda t: {"mode": "ranked", "query": "q", "limit": 1,
                                              "filter": {"section_refs": [ref(t)]}}),
    "query table": (TableQuery, lambda t: {"tables": [{"alias": "a", "target": ref(t)}], "sql": "select 1",
                                           "interpretation": "i"}),
}


@pytest.mark.parametrize("name", INPUTS)
def test_a_request_input_refuses_an_unknown_element_type_at_any_depth(name):
    model, build = INPUTS[name]
    model.model_validate(build("table"))
    with pytest.raises(ValidationError, match="unknown element_type: hologram"):
        model.model_validate(build("hologram"))


@pytest.mark.parametrize("model", [*_INPUTS.values(), TableQuery, SearchRequest, SearchFilter])
def test_every_request_input_model_is_one(model: type[BaseModel]):
    assert issubclass(model, RequestInput) and issubclass(model, ContractModel)


def test_a_stored_record_keeps_an_unknown_element_type():
    stored = TypedValue.model_validate(value("hologram"))
    assert stored.unit_source.element_ref.element_type == "hologram"
