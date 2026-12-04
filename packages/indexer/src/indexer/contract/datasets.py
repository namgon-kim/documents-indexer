"""Table datasets (design table-datasets §6.3; replaces contract 2.5.8 `Dataset`/`DatasetRow`).

A table element of any format is stored as a dataset: two Parquet files (`cells`, the source cells without loss,
and `records`, the interpreted rows SQL reads) and this catalog in PostgreSQL. A dataset belongs to one generation
of its document; its files never change. `content_hash` is the logical content (column definitions and rows in
order), the basis of idempotent writes; a file's `sha256` checks the bytes.
"""
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field

from indexer.contract.base import ContractModel, canonical_hash
from indexer.contract.common import DatasetId, DocumentId, ElementId, Generation
from indexer.contract.errors import Error
from indexer.contract.values import SourceLocation, ValueType

NonNegative = Annotated[int, Field(ge=0)]

DatasetStatus = Literal["preparing", "ready", "failed"]
DatasetLayer = Literal["cells", "records"]
DatasetShape = Literal["records", "cross_tab", "key_value", "irregular"]
DatasetLayout = Literal["records", "long", "key_value", "none"]
StructureState = Literal["source", "inferred", "unresolved"]


class DatasetFile(ContractModel):
    layer: DatasetLayer
    object_key: str
    sha256: str
    bytes: NonNegative
    rows: NonNegative


class DatasetColumnInfo(ContractModel):
    """A column of the records layer. `physical_name` (`c0`, ...) is the Parquet name; `name` is what people and
    SQL see. Numbers are stored as written: `scale` is the unit's multiplier the query view applies."""
    ordinal: NonNegative
    physical_name: str
    name: str
    header_path: list[str] = Field(default_factory=list)
    src_cols: list[NonNegative] = Field(default_factory=list)
    sql_type: str
    value_type: ValueType
    role: str
    kind: Literal["data", "total", "uncertain_total"] = "data"
    unit: str | None = None
    scale: Annotated[Decimal, Field(gt=0)] | None = None
    unit_state: Literal["confirmed", "unconfirmed", "not_applicable"] = "not_applicable"
    unit_scope: str | None = None
    mixed_units: bool = False
    null_count: NonNegative = 0
    unparsed_count: NonNegative = 0
    distinct_count: NonNegative = 0
    top_values: list[str] = Field(default_factory=list)
    overflow: bool = False
    description: str | None = None


class TableDataset(ContractModel):
    dataset_id: DatasetId
    document_id: DocumentId
    generation: Generation
    element_id: ElementId
    status: DatasetStatus
    failure: Error | None = None
    shape: DatasetShape | None = None
    layout: DatasetLayout | None = None
    structure_state: StructureState | None = None
    header_source: Literal["source", "inferred", "none"] | None = None
    caption: str | None = None
    row_count: NonNegative = 0
    column_count: NonNegative = 0
    rules_version: str
    content_hash: str | None = None
    source_location: SourceLocation
    grid_rows: NonNegative = 0
    grid_cols: NonNegative = 0
    hidden_rows: list[NonNegative] = Field(default_factory=list)
    uncertain_total_rows: list[NonNegative] = Field(default_factory=list)
    formula_cells: NonNegative = 0      # cells whose value is a formula's stored result
    note_marks: list[str] = Field(default_factory=list)   # distinct footnote marks (`*`, `주1)`) of its values
    files: list[DatasetFile] = Field(default_factory=list)
    columns: list[DatasetColumnInfo] = Field(default_factory=list)
    created_at: datetime | None = None


class DatasetGeneration(ContractModel):
    """What the extraction of one generation left: every table element has a ready or failed dataset once
    `verified_at` is set (design §10.2, the publication check)."""
    document_id: DocumentId
    generation: Generation
    table_count: NonNegative
    ready_count: NonNegative
    failed_count: NonNegative
    verified_at: datetime | None = None

    @property
    def complete(self) -> bool:
        return self.verified_at is not None and self.ready_count + self.failed_count == self.table_count


def dataset_id_for(document_id: DocumentId, generation: Generation, element_id: ElementId) -> DatasetId:
    """`ds_` and 32 hex digits of the hash of (document, generation, element): stable within a generation."""
    return DatasetId("ds_" + canonical_hash({"document_id": document_id, "generation": generation,
                                             "element_id": element_id}).removeprefix("sha256:")[:32])
