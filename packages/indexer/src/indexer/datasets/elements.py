"""The table element of a dataset (design §6.5; contract 2.5.2).

Every table with a ready dataset gets `representation = "dataset"` and its `dataset_id`. A small table (≤ 200 rows
and ≤ 5,000 cells) keeps all its cells and its row text, so reading and quoting it need no Parquet file; a large
table keeps its header cells and a summary text (caption, shape, size, columns). `hidden_rows` and
`uncertain_total_rows` are grid rows. A table whose dataset failed keeps its grid element.
"""
from indexer.contract.datasets import TableDataset
from indexer.contract.model import Element, TableCheckItem, TableExtension, TableFragment
from indexer.contract.values import RowRange
from indexer.datasets.build import BuiltTable
from indexer.tables.layers import ALL_VALUES

VALUE_CHARS = 1500  # value list of one column in a large table's summary
_SHAPES = {"records": "행 목록", "cross_tab": "교차표", "key_value": "항목-값", "irregular": "비정형"}


def summary_text(dataset: TableDataset, title: str | None) -> str:
    head = f"{title or dataset.caption or '표'}: {dataset.row_count}행 × {dataset.column_count}열"
    if dataset.shape:
        head += f" ({_SHAPES.get(dataset.shape, dataset.shape)})"
    lines = [head]
    for column in dataset.columns:
        detail = column.value_type.value
        if column.unit:
            detail += f", {column.unit}" + (f" ×{column.scale:f}" if column.scale else "")
        lines.append(f"{column.name} ({detail})")
    # the values of text columns with few distinct values (departments, categories, states): a large table keeps
    # no row text, so this is how a question naming such a value finds the table
    for column in dataset.columns:
        if column.sql_type != "VARCHAR" or not column.top_values or not 0 < column.distinct_count <= ALL_VALUES:
            continue
        values, used = [], 0
        for value in column.top_values:
            if used + len(value) > VALUE_CHARS:
                break
            values.append(value)
            used += len(value) + 2
        more = column.distinct_count - len(values)
        lines.append(f"{column.name} 값: {', '.join(values)}" + (f" 외 {more}개" if more > 0 else ""))
    return "\n".join(lines)


def dataset_element(element: Element, built: BuiltTable, *, check_items: list[TableCheckItem],
                    title: str | None = None, fragments: list[TableFragment] | None = None) -> Element:
    """`check_items`: the check items of the table's whole content (`TableExtension.check_items`), made by the
    caller from the cells the dataset was built from (`security.elements`)."""
    dataset = built.dataset
    if dataset.status != "ready" or element.extension is None:
        return element
    old = TableExtension.model_validate(element.extension.data)
    rows = max(old.row_count, dataset.grid_rows)
    columns = max(old.column_count, dataset.grid_cols)
    cells = list(old.cells) if built.small else [cell for cell in old.cells if cell.is_header]
    fragments = fragments or [fragment if index or len(old.fragments) > 1 else
                 TableFragment(**(fragment.to_contract() | {"row_range": RowRange(start_row=0,
                                                                                  end_row=max(rows - 1, 0))}))
                 for index, fragment in enumerate(old.fragments)]
    extension = old.model_copy(update={
        "row_count": rows, "column_count": columns, "cells": cells, "fragments": fragments, "sum_checks": [],
        "representation": "dataset", "dataset_id": dataset.dataset_id,
        "dataset_structure": dataset.structure_state, "check_items": check_items,
        "hidden_rows": dataset.hidden_rows or None, "uncertain_total_rows": dataset.uncertain_total_rows or None})
    TableExtension.model_validate(extension.to_contract())
    text = element.text if built.small else summary_text(dataset, title)
    data = element.to_contract() | {"text": text, "extension": {
        "type": element.extension.type, "version": element.extension.version, "data": extension.to_contract()}}
    return Element.model_validate(data)
