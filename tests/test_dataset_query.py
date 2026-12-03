"""XLSX data sheets as datasets and `DatasetStore.execute` (contract 2.5.8, 4.5, 6.5; plan P-17) on memory and
PostgreSQL (SQL) stores, through the real ingestion path."""
from decimal import Decimal

import pytest
from indexer.contract.query import QueryPlan
from indexer.element_types.bundle import element_ref
from indexer.store.errors import StoreError

from tests.support.contract_suite import implementations
from tests.support.dataset_files import ROWS as DATA_ROWS
from tests.support.dataset_files import budget_xlsx
from tests.support.ingestion import context
from tests.support.search import exact, search_world

world = implementations(memory=lambda request: search_world(request, "memory"),
                        postgres=lambda request: search_world(request, "postgres"))

ROWS = DATA_ROWS


def xlsx_bytes() -> bytes:
    return budget_xlsx()


@pytest.fixture
def loaded(world):
    document_id = world.upload(xlsx_bytes(), name="budget.xlsx").document_id
    world.run()
    tables = world.stores.models.list_elements(document_id, 1, element_type="table").items
    [table] = [item for item in tables if item.extension and item.extension.data.get("representation") == "dataset"]
    snapshot = world.ingestion.search.capture_snapshot(context())
    return world, element_ref(table), snapshot, table


def run(world, snapshot, target, **plan):
    return world.stores.datasets.execute(snapshot.snapshot_id, QueryPlan.model_validate(
        {"target": target.to_contract(), **plan}))


def col(name):
    return {"column_name": name}


def test_dataset_is_loaded_once_with_typed_values_totals_and_hidden_rows(loaded):
    world, target, _snapshot, table = loaded
    dataset_id = table.extension.data["dataset_id"]
    record = world.stores.datasets.get_dataset(dataset_id)
    assert record.status == "ready" and record.dataset.row_count == 6 and record.loaded_rows == 6
    columns = {column.name: column for column in record.dataset.columns}
    assert columns["금액(원)"].unit == "원" and columns["수량"].unit is None
    rows = world.stores.datasets.list_rows(dataset_id)
    assert [row.row_kind for row in rows] == ["data"] * 5 + ["total"] and rows[4].hidden
    assert rows[0].values[2].value == Decimal(100) and rows[0].values[2].unit_state == "confirmed"
    with pytest.raises(StoreError) as caught:  # ready datasets do not change (retries hit this, not new rows)
        world.stores.datasets.append_rows(dataset_id, "rows:0-5", rows, 1)
    assert caught.value.code in {"DATASET_NOT_PREPARING", "STALE_WORKER"}
    assert "금액(원)" in table.text
    manifest = world.stores.publication.list_for_document(target.document_id)[-1]
    assert manifest.components.datasets
    kinds = {item.kind.value for item in world.stores.publication.get_representations(
        [member.representation_id for member in world.stores.publication.list_memberships(manifest.publication_id)]
    ).values()}
    assert {"table_summary", "dataset_schema"} <= kinds


def test_counts_sums_filters_groups_and_units(loaded):
    world, target, snapshot, _ = loaded
    count = run(world, snapshot, target, operation="count")
    assert count.value.value == 5 and count.excluded_counts == {"total_row": 1, "hidden_row": 0, "filter": 0}
    visible = run(world, snapshot, target, operation="count", include_hidden_rows=False)
    assert visible.value.value == 4 and visible.excluded_counts["hidden_row"] == 1
    total = run(world, snapshot, target, operation="sum", column=col("금액(원)"))
    assert total.value.value == 520 and total.missing_count == 1 and total.included_count == 4
    assert (total.unit.unit, total.unit.scale, total.unit.unit_state) == ("원", 1, "confirmed")
    sales = run(world, snapshot, target, operation="sum", column=col("금액(원)"), filters=[
        {"column": col("부서"), "operator": "eq", "value": {"raw": "영업", "value": "영업", "value_type": "text"},
         "blanks": "exclude"}])
    assert sales.value.value == 150 and sales.matched_count == 2 and sales.excluded_counts["filter"] == 3
    big = run(world, snapshot, target, operation="count", filters=[
        {"column": col("금액(원)"), "operator": "gte", "value": {"raw": "100", "value": "100",
                                                              "value_type": "integer"}, "blanks": "include"}])
    assert big.value.value == 3  # 100, 300 and the blank row (blanks included)
    average = run(world, snapshot, target, operation="average", column=col("금액(원)"))
    assert average.value.value == 130
    groups = run(world, snapshot, target, operation="sum", column=col("금액(원)"), group_by=col("부서"))
    assert {group.key.value: group.value.value for group in groups.groups} == {"영업": 150, "개발": 300, "지원": 70}
    quantity = run(world, snapshot, target, operation="sum", column=col("수량"))  # no unit in the header
    assert quantity.value.value == 15 and quantity.unit.unit_state == "unconfirmed"  # summed as written, no unit
    assert quantity.warnings == ["unconfirmed_unit"]
    with pytest.raises(StoreError) as caught:  # converting needs the unit the column does not state
        run(world, snapshot, target, operation="sum", column=col("수량"),
            target_unit={"unit": "원", "scale": "1000"})
    assert caught.value.code == "QUERY_AMBIGUOUS"
    kept = run(world, snapshot, target, operation="count", column=col("수량"))
    assert kept.value.value == 5
    converted = run(world, snapshot, target, operation="sum", column=col("금액(원)"),
                    target_unit={"unit": "원", "scale": "10"})
    assert converted.value.value == 52 and converted.unit.scale == 10
    assert total.plan_hash == run(world, snapshot, target, operation="sum", column=col("금액(원)")).plan_hash


def test_numbers_without_a_stated_unit_compare_as_written(loaded):
    """6.5 (user decision 2026-12-03): a column that states no unit is filtered and grouped as written."""
    world, target, snapshot, _ = loaded

    def over(number):
        return [{"column": col("수량"), "operator": "gt", "blanks": "exclude",
                 "value": {"raw": str(number), "value": str(number), "value_type": "decimal"}}]

    positive = run(world, snapshot, target, operation="count", filters=over(0), group_by=col("부서"))
    assert {group.key.value: group.value.value for group in positive.groups} == {"영업": 2, "개발": 2, "지원": 1}
    assert run(world, snapshot, target, operation="count", filters=over(2)).value.value == 3
    by_quantity = run(world, snapshot, target, operation="count", group_by=col("수량"))
    assert {int(group.key.value): group.row_count for group in by_quantity.groups} == {1: 1, 2: 1, 3: 1, 4: 1, 5: 1}
    assert not positive.warnings and not by_quantity.warnings


def test_distribution_dates_rows_and_cursor(loaded):
    world, target, snapshot, _ = loaded
    items = run(world, snapshot, target, operation="distribution", column=col("품목"), limit=2)
    assert next((bucket.value.value, bucket.count) for bucket in items.buckets) == ("장비", 3)
    assert items.omitted_count == 1 and items.continuation.has_more
    rest = run(world, snapshot, target, operation="distribution", column=col("품목"), limit=2,
               cursor=items.continuation.next_cursor)
    assert len(rest.buckets) == 1 and not rest.continuation.has_more
    dates = run(world, snapshot, target, operation="date_range", column=col("일자"))
    assert dates.range.min.value.startswith("2026-01-05") and dates.range.max.value.startswith("2026-04-01")
    page = run(world, snapshot, target, operation="rows", sort=[{"column": col("금액(원)"), "direction": "desc"}],
               limit=2)
    assert [row.values[2].value for row in page.rows] == [300, 100] and page.continuation.has_more
    following = run(world, snapshot, target, operation="rows", limit=2,
                    sort=[{"column": col("금액(원)"), "direction": "desc"}], cursor=page.continuation.next_cursor)
    assert [row.values[2].value for row in following.rows] == [70, 50]
    last = run(world, snapshot, target, operation="rows", limit=2,
               sort=[{"column": col("금액(원)"), "direction": "desc"}], cursor=following.continuation.next_cursor)
    assert next(row.values[2].value for row in last.rows) is None and not last.continuation.has_more  # blanks last
    assert page.source_ranges and page.source_ranges[0].range.row_range.start_row == 1  # table row 1: below the header row
    with pytest.raises(StoreError) as caught:
        run(world, snapshot, target, operation="rows", limit=3, cursor=page.continuation.next_cursor)
    assert caught.value.code == "CURSOR_INVALID"


def test_plans_that_cannot_run_are_refused(loaded):
    world, target, snapshot, _ = loaded
    with pytest.raises(StoreError) as caught:
        run(world, snapshot, target, operation="sum", column={"column_name": "금액(원)", "source_column": "A"})
    assert caught.value.code == "QUERY_AMBIGUOUS"
    with pytest.raises(StoreError) as caught:
        run(world, snapshot, target.model_copy(update={"generation": 2}), operation="count")
    assert caught.value.code == "DOCUMENT_NOT_FOUND"
    with pytest.raises(StoreError) as caught:
        run(world, snapshot, target, operation="count", join={
            "target": target.to_contract(), "cardinality": "one_to_one",
            "keys": [{"left": col("부서"), "right": col("부서"), "type": "text"}]})
    assert caught.value.code == "CAPABILITY_UNAVAILABLE"
    found = world.ingestion.search.search(exact(snapshot, ["금액"], target="text", match="substring"))
    assert found.exact_coverage.matched_element_count >= 1
