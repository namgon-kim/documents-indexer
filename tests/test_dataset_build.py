"""Design table-datasets §6.4–§6.5, §10.2–§10.3: a table becomes Parquet layers and a catalog entry; repeated
writes are no-ops, other content conflicts, a table that cannot be built is recorded failed, and the
publication of a generation needs every table's dataset."""
from decimal import Decimal
from functools import partial
from pathlib import Path

import duckdb
import pytest
from indexer.contract.datasets import DatasetGeneration
from indexer.contract.publication import PublicationComponents
from indexer.contract.source_units import SourceUnitKind
from indexer.contract.values import SourceLocation
from indexer.datasets import build as build_module
from indexer.datasets.build import DatasetBuilder
from indexer.store.base import MemoryDatabase
from indexer.store.datasets.memory import MemoryTableDatasetStore
from indexer.store.errors import StoreError, store_error
from indexer.store.objects.filesystem import FileSystemObjectStore
from indexer.store.publication.interface import ComponentCheck

from tests.support.grid import grid_from_html, grid_from_rows

LOCATION = SourceLocation(document_id="doc1", source_unit_id="u1", unit_kind=SourceUnitKind.PAGE, page_number=1)
HTML = ('<table><tr><th>학과</th><th>입학생(명)</th><th>장학금(천원)</th></tr>'
        '<tr><td>토목</td><td>23</td><td>1,200</td></tr><tr><td>건축</td><td>17</td><td>800</td></tr>'
        '<tr><td>합계</td><td>40</td><td>2,000</td></tr></table>')


class Models:
    """The generation write boundary: only the current fencing token may write."""

    def __init__(self, token: int = 1):
        self.token = token

    def _preparing(self, document_id, generation, fencing_token):
        if fencing_token != self.token:
            raise store_error("STALE_WORKER", "fencing token is stale")


@pytest.fixture
def builder(tmp_path: Path):
    store = MemoryTableDatasetStore(MemoryDatabase(), Models())
    return DatasetBuilder(FileSystemObjectStore(tmp_path / "objects"), store), store


def records(builder, dataset):
    [file] = [file for file in dataset.files if file.layer == "records"]
    return duckdb.read_parquet(str(builder.objects.local_path(file.object_key)))


def test_grid_table_becomes_layers_and_a_catalog_entry(builder):
    builder, store = builder
    built = builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser", page=1), 1)
    dataset = built.dataset
    assert dataset.status == "ready" and store.get(dataset.dataset_id).content_hash == dataset.content_hash
    assert (dataset.shape, dataset.layout, dataset.structure_state) == ("records", "records", "source")
    assert dataset.row_count == 3 and dataset.uncertain_total_rows == [] and built.small
    assert {file.layer for file in dataset.files} == {"cells", "records"}
    assert all(file.object_key.startswith("documents/doc1/datasets/1/") for file in dataset.files)
    money = dataset.columns[2]
    assert (money.unit, money.scale, money.sql_type) == ("원", Decimal(1000), "DECIMAL(38,0)")
    rows = records(builder, dataset)
    assert rows.query("rows", "select c0, c1, c2, _kind, _quality from rows order by _row").fetchall() == [
        ("토목", 23, 1200, "data", "degraded"), ("건축", 17, 800, "data", "degraded"),
        ("합계", 40, 2000, "total", "degraded")]


def test_repeated_build_is_a_no_op_and_other_content_conflicts(builder):
    builder, _ = builder
    first = builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1).dataset
    again = builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1).dataset
    assert again.content_hash == first.content_hash
    other = grid_from_rows([["학과", "인원"], ["토목", "1"]])
    with pytest.raises(StoreError) as caught:
        builder.build("doc1", 1, "el1", LOCATION, other, 1)
    assert caught.value.code in {"DATASET_CONFLICT", "OBJECT_IMMUTABLE"}


def test_a_lost_lease_is_not_swallowed(builder):
    builder, _ = builder
    with pytest.raises(StoreError):
        builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 2)


def test_a_table_that_cannot_be_built_is_recorded_failed(builder, monkeypatch):
    builder, store = builder

    def broken(*args, **kwargs):
        raise ArithmeticError("boom")

    monkeypatch.setattr(build_module, "build_layers", broken)
    built = builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1)
    assert built.dataset.status == "failed" and built.dataset.failure.code == "TABLE_DATASET_FAILED"
    assert "boom" not in built.dataset.failure.message
    assert store.get(built.dataset.dataset_id).status == "failed"


def test_publication_needs_every_table_dataset():
    components = PublicationComponents(elements=True, datasets=True, relations=False,
                                       capabilities=False, evidence_coverage=False, search_channels=[],
                                       lineage=False)
    incomplete = ComponentCheck(True, 0, 0, 0, (), datasets_complete=False)
    assert "the generation's table datasets are not complete" in incomplete.problems(components)
    assert not ComponentCheck(True, 0, 0, 0, (), datasets_complete=True).problems(components)
    summary = DatasetGeneration(document_id="doc1", generation=1, table_count=2, ready_count=1, failed_count=0)
    assert not summary.complete


def test_continuation_chains_merge_into_their_first_table():
    from types import SimpleNamespace

    from indexer.contract.enums import RelationType
    from indexer.ingestion.table_sources import _merge_continuations, continuation_chains

    def link(source, target):
        return SimpleNamespace(relation_type=RelationType.CONTINUES,
                               source=SimpleNamespace(element_ref=SimpleNamespace(element_id=source)),
                               target=SimpleNamespace(element_ref=SimpleNamespace(element_id=target)))

    build = SimpleNamespace(relations=[link("b", "a"), link("c", "b")])
    assert continuation_chains(build) == [["a", "b", "c"]]
    part = partial(grid_from_html, "<table><tr><th>학과</th></tr><tr><td>토목</td></tr></table>", origin="parser")
    sources = _merge_continuations(build, {"a": part, "b": part, "c": part, "d": part})
    merged = sources["a"]()
    assert set(sources) == {"a", "d"} and merged.rows == 4 and len(merged.fragments) == 3


def test_datasets_of_abandoned_generations_are_cleaned(builder, tmp_path):
    from datetime import UTC, datetime, timedelta
    from io import BytesIO
    from types import SimpleNamespace

    from indexer.ingestion.workers.datasets_cleanup import cleanup_datasets

    builder, store = builder
    now = datetime(2026, 12, 4, tzinfo=UTC)
    old, newer = builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1), None
    builder.objects.put("documents/doc1/datasets/1/ds_orphan/cells.parquet", BytesIO(b"x"))  # uploaded, never cataloged
    builder.objects.put("documents/doc1/datasets/3/ds_lost/cells.parquet", BytesIO(b"x"))  # a crash before any row
    newer = builder.build("doc1", 2, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1)
    records = {1: SimpleNamespace(status="preparing", created_at=now - timedelta(hours=2)),
               2: SimpleNamespace(status="sealed", created_at=now),
               3: SimpleNamespace(status="preparing", created_at=now - timedelta(hours=2))}
    models = SimpleNamespace(get_generation=lambda document_id, generation: records[generation],
                             generation_state=lambda document_id: SimpleNamespace(latest_generation=4))
    runtime = SimpleNamespace(stores=SimpleNamespace(table_datasets=store, models=models, objects=builder.objects),
                              settings=SimpleNamespace(lease_ttl=timedelta(minutes=10)), clock=lambda: now)
    assert cleanup_datasets(runtime) == 2
    assert store.list_generation("doc1", 1) == [] and builder.objects.list_keys("documents/doc1/datasets/1") == []
    assert builder.objects.list_keys("documents/doc1/datasets/3") == []
    assert store.get(newer.dataset.dataset_id).status == "ready" and old.dataset.dataset_id != newer.dataset.dataset_id
    assert cleanup_datasets(runtime) == 0  # nothing left; a sealed generation is kept


def test_a_dependency_failure_is_not_recorded_as_the_tables_own(builder, monkeypatch):
    builder, _ = builder

    def lost(*args, **kwargs):
        raise ConnectionError("lost")

    monkeypatch.setattr(builder, "_upload", lost)
    with pytest.raises(ConnectionError):
        builder.build("doc1", 1, "el1", LOCATION, grid_from_html(HTML, origin="parser"), 1)
