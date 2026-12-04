"""`query` (6.5): SQL a model wrote over table datasets (design table-datasets §7, §11).

Every table the input names is resolved under the run's snapshot (the document's visible generation, which is the
snapshot's access decision) and must be a dataset table; the SQL then runs in a query process (`datasets`).
Errors keep their reason for a rewrite (`SQL_INVALID`, `SQL_NOT_ALLOWED`) and never quote cell values.

Pre-provision check (4.9, 6.9): what the result provides — each table element, the header cells of each table
read, and the result view the answer receives (values, rows, similar values of an unmatched condition), as
table-value items of each table's source unit. The rows behind an aggregate are not read for the check (user
decision 2026-12-03): only the result reaches the answer. The evidence names the rows the result depends on
(`source_ranges`, from the lineage) or the whole tables.

When a number of the result has no confirmed unit, or the values of the rows read carry footnote marks, the result
keeps what each table read states around its cells (`table_context`: caption, linked elements such as footnotes,
nearby text, the marks) so the answer can name a unit or a note from the source rather than from the model's
interpretation. That text is part of the result view, so it is checked with it.
"""
import json
from collections.abc import Sequence

from pydantic import ValidationError

from indexer.contract.enums import CheckType, ElementType, RelationType, TextRole
from indexer.contract.model import Element
from indexer.contract.query import (
    UNCONFIRMING_WARNINGS,
    ColumnHeaders,
    ContextText,
    TableContext,
    TableQuery,
    TableQueryResult,
)
from indexer.contract.source_units import EvidenceKind
from indexer.contract.tools import ToolOutcome
from indexer.contract.values import ElementRef, SourceRange
from indexer.datasets.access import MAX_NOTE_ROWS, Cells, DatasetAccess
from indexer.datasets.errors import DatasetQueryError
from indexer.datasets.query import QueryTarget
from indexer.datasets.sql_check import condition_literals
from indexer.search.service import assessment_item
from indexer.security import AssessmentItem, assessment_value, make_item
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    EXCERPT_CHARS,
    Item,
    RunScope,
    ToolFailure,
    ToolRun,
    derived_evidence,
    fail,
    make_evidence,
    performed,
    tool_error,
    unsupported,
)

VIEW_ROWS = 20
# Warnings after which a result is not a confirmed value (6.5, 6.8, 9.4). A query's are its own
# (`contract.query.UNCONFIRMING_WARNINGS`; `unconfirmed_unit` only informs, design table-datasets §9.4); a
# calculation also stays unconfirmed over a formula without a stored result or an operand of unconfirmed unit.
UNCONFIRMED_RESULT_WARNINGS = UNCONFIRMING_WARNINGS | {"formula_not_calculated", "unconfirmed_unit"}


def unconfirmed_warnings(data: dict | None) -> set[str]:
    """The warnings of a saved query or calculation output (or its view content) that keep it unconfirmed."""
    data = data or {}
    found = set(data.get("warnings") or ())
    return found & (UNCONFIRMING_WARNINGS if "sql" in data else UNCONFIRMED_RESULT_WARNINGS)


def parse_query(data: dict) -> TableQuery:
    try:
        return TableQuery.model_validate(data)
    except ValidationError as error:
        raise fail("TOOL_INPUT_INVALID", "the query input does not satisfy the query contract (6.5): "
                   + validation_reasons(error)) from error


def validation_reasons(error: ValidationError) -> str:
    """Field paths and the schema's reasons, never the input values: what the caller (or a model) must fix."""
    return "; ".join(f"{'.'.join(str(part) for part in item['loc']) or '(root)'}: {item['msg']}"
                     for item in error.errors()[:5])[:500]


def direct_refs(query: TableQuery) -> list[ElementRef]:
    return [table.target for table in query.tables]


def header_cells(element: Element) -> Cells:
    data = element.extension.data if element.extension and element.element_type == ElementType.TABLE else {}
    return {(cell["row"], cell["col"]): (cell.get("value") or {}).get("raw") or ""
            for cell in data.get("cells") or () if cell.get("is_header")}


def cells_item(element: Element, location, cells: Cells) -> AssessmentItem:
    """The pre-provision check item of table cells (one table-value item of the table's source unit)."""
    source_range = SourceRange(document_id=element.document_id, source_unit_ids=[location.source_unit_id],
                               source_locations=[location])
    values = [(f"{row},{col}", value) for (row, col), value in sorted(cells.items())]
    return make_item(source_range, EvidenceKind.TABLE_VALUE, assessment_value(EvidenceKind.TABLE_VALUE, cells=values))


def keeps_every_cell(element: Element) -> bool:
    """A small dataset table keeps all its cells, so its own content (`assessment_item`) holds every value."""
    data = element.extension.data if element.extension and element.element_type == ElementType.TABLE else {}
    return any(not cell.get("is_header") for cell in data.get("cells") or ())


def element_check_items(element: Element, datasets: DatasetAccess | None = None) -> list[AssessmentItem]:
    """The check items of a whole element as provided by a ranked hit or a read view: its `assessment_item` and,
    for a large dataset table, its header cells (its content is a generated summary, never checked alone). A
    small table's content already holds its header, so no second item is made (one check, not two)."""
    items = [assessment_item(element)]
    headers = header_cells(element)
    if headers and element.extension and element.extension.data.get("representation") == "dataset" \
            and not keeps_every_cell(element):
        items.append(cells_item(element, element.source_locations[0], headers))
    return items


def _targets(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
             query: TableQuery) -> list[QueryTarget]:
    targets = []
    for table in query.tables:
        ref = table.target.model_copy(update={"range": None})
        if publication.visible_generation(scope.snapshot_id, ref.document_id) != ref.generation:
            raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        if element is None:
            raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
        dataset = datasets.dataset(element)
        if dataset is None:
            raise unsupported("structured queries run on dataset tables only")
        targets.append(QueryTarget(table.alias, ref, element, dataset))
    return targets


def run_query(models: ModelStore, datasets: DatasetAccess, publication: PublicationStore, scope: RunScope,
              tool_call_id: str, query: TableQuery) -> ToolRun:
    targets = _targets(models, datasets, publication, scope, query)
    try:
        result = datasets.query(targets, query.sql, query.interpretation)
    except DatasetQueryError as error:
        raise ToolFailure(tool_error(error.code, error.message)) from error
    read = {use.alias for use in result.tables} or {target.alias for target in targets}
    found = [context for target in targets if target.alias in read
             for context in [_table_context(models, datasets, target, result)] if context is not None]
    if found:
        result = result.model_copy(update={"table_context": found})
    done = performed(CheckType.STRUCTURED_QUERY, conditions=[query.sql], target=[t.ref for t in targets],
                     completed=list(result.checked_ranges), exhaustive=result.exhaustive)
    item = query_item(targets, scope, tool_call_id, result)
    outcome = ToolOutcome.EMPTY if result.row_count == 0 else ToolOutcome.OK
    return ToolRun(outcome, done, result.to_contract(), [item])


CONTEXT_SIBLINGS = 2  # text elements before and after a table given as reference context
CONTEXT_CHARS = 300  # of each context text
CONTEXT_UNIT_NOTES = 5  # footnotes of a table's source units given as reference context
CONTEXT_LINKED_NOTES = 10  # footnotes linked to a table that its context gives


def context_elements(models: ModelStore, element: Element, caption: str | None
                     ) -> list[tuple[str, ContextText, Element]]:
    """Text around a table found without a search, as (`linked` or `nearby`, text, element). `linked`: the elements
    a structural relation ties to it, its caption element (`caption_of`, unless the caption already says it) and
    its footnotes (`footnote_of`, of any part of a table split across pages: its dataset holds them all). `nearby`,
    reference context whose relation to the table is not established: the text elements just before and after it
    among its siblings, then the other footnotes of the source units of its parts (a page footnote of no mark).
    Access and the pre-provision check belong to the caller."""
    def shown(text: str) -> str:
        text = text.strip()
        return text if len(text) <= CONTEXT_CHARS else text[:CONTEXT_CHARS] + "…"

    found: list[tuple[str, ContextText, Element]] = []
    seen = {element.element_id}

    def add(group: str, item: Element | None, **fields) -> None:
        if item is None or item.element_id in seen or not item.text.strip():
            return
        seen.add(item.element_id)
        found.append((group, ContextText(text=shown(item.text), **fields), item))

    caption_id = element.extension.data.get("caption_element_id") if element.extension else None
    caption_element = models.get_element(element.document_id, element.generation, caption_id) if caption_id else None
    if caption_element is not None and caption_element.text.strip() == (caption or "").strip():
        seen.add(caption_element.element_id)  # the caption already says it
    else:
        add("linked", caption_element, relation=RelationType.CAPTION_OF.value)
    relations = models.list_relations(element.document_id, element.generation)
    parts = _parts(element.element_id, relations)
    notes = [relation.source.element_ref for relation in relations
             if relation.relation_type == RelationType.FOOTNOTE_OF and relation.target.element_ref is not None
             and relation.target.element_ref.element_id in parts and relation.source.element_ref]
    linked_notes = [item for item in (models.get_element(ref.document_id, ref.generation, ref.element_id)
                                      for ref in notes) if item is not None]
    for item in sorted(linked_notes, key=lambda item: (item.source_locations[0].source_unit_id, item.order,
                                                       item.element_id))[:CONTEXT_LINKED_NOTES]:
        add("linked", item, relation=RelationType.FOOTNOTE_OF.value)
    siblings = models.list_elements(element.document_id, element.generation,
                                    parent_element_id=element.parent_element_id, limit=10_000).items
    index = next((i for i, item in enumerate(siblings) if item.element_id == element.element_id), None)
    if index is not None:
        around = [("before", item) for item in siblings[max(0, index - CONTEXT_SIBLINGS):index]] + \
            [("after", item) for item in siblings[index + 1:index + 1 + CONTEXT_SIBLINGS]]
        for position, item in around:
            if item.element_type == ElementType.TEXT:
                add("nearby", item, position=position)
    units = [element.source_locations[0].source_unit_id]
    for part in sorted(parts - {element.element_id}):
        other = models.get_element(element.document_id, element.generation, part)
        if other is not None and other.source_locations[0].source_unit_id not in units:
            units.append(other.source_locations[0].source_unit_id)
    added = 0
    for unit in units:
        page = models.list_elements(element.document_id, element.generation, element_type=ElementType.TEXT,
                                    source_unit_id=unit, limit=10_000).items
        for item in page:
            if added >= CONTEXT_UNIT_NOTES:
                return found
            if item.text_role == TextRole.FOOTNOTE and item.element_id not in seen:
                add("nearby", item, position="same_unit")
                added += 1
    return found


def _parts(element_id: str, relations) -> set[str]:
    """The element ids of a table split across pages that `element_id` is part of (`continues`, both ways)."""
    links: dict[str, set[str]] = {}
    for relation in relations:
        if relation.relation_type == RelationType.CONTINUES and relation.source.element_ref \
                and relation.target.element_ref:
            source, target = relation.source.element_ref.element_id, relation.target.element_ref.element_id
            links.setdefault(source, set()).add(target)
            links.setdefault(target, set()).add(source)
    parts, pending = {element_id}, [element_id]
    while pending:
        for other in links.get(pending.pop(), ()):
            if other not in parts:
                parts.add(other)
                pending.append(other)
    return parts


def _read_rows(result: TableQueryResult, alias: str) -> tuple[set[int] | None, bool]:
    """(the source rows of `alias` the result read — None when its lineage names no rows (a table-level result) —,
    whether the lineage named them all). Collected up to just past `MAX_NOTE_ROWS` (`DatasetAccess.notes` cuts
    there)."""
    if result.lineage.level == "table" or result.lineage.rows is None:
        return None, True
    rows: set[int] = set()
    complete = True
    for result_row in result.lineage.rows:
        for item in result_row:
            if item.alias != alias:
                continue
            complete = complete and item.complete
            for span in item.ranges:
                rows.update(range(span.start_row, min(span.end_row, span.start_row + MAX_NOTE_ROWS) + 1))
                if len(rows) > MAX_NOTE_ROWS:
                    return rows, False
    return rows, complete


def _read_columns(target: QueryTarget, result: TableQueryResult):
    """(the dataset columns the SQL names, their source grid columns — None when one has none: a long layout's
    value or column-head column covers many)."""
    use = next((use for use in result.tables if use.alias == target.alias), None)
    named = set(use.columns) if use is not None else set()
    columns = [column for column in target.dataset.columns if column.name in named]
    if not columns or any(not column.src_cols for column in columns):
        return columns, None
    return columns, {col for column in columns for col in column.src_cols}


def _table_context(models: ModelStore, datasets: DatasetAccess, target: QueryTarget,
                   result: TableQueryResult) -> TableContext | None:
    """The context of a table the result read, when the model needs it to read the result: a number of no
    confirmed unit, or footnote marks of the table's values (their meaning is in the footnotes). The marks are
    those of the values of the rows and columns read when the lineage names the rows; otherwise those of the table,
    marked `table`."""
    rows, lineage_complete = _read_rows(result, target.alias)
    columns, cols = _read_columns(target, result)
    try:
        notes, notes_complete = datasets.notes(target.ref, target.element, target.dataset, rows,
                                               cols if rows is not None else None)
    except DatasetQueryError:
        notes, notes_complete = [], False
    if not result.unitless and not notes:
        return None
    found = context_elements(models, target.element, target.dataset.caption)
    headers = [ColumnHeaders(column=column.name, header_path=column.header_path) for column in columns
               if len(column.header_path) > 1]
    if not found and not target.dataset.caption and not notes and not headers:
        return None
    return TableContext(alias=target.alias, caption=target.dataset.caption, headers=headers,
                        linked=[text for group, text, _ in found if group == "linked"],
                        nearby=[text for group, text, _ in found if group == "nearby"],
                        cell_notes=notes, cell_notes_scope="values_read" if rows is not None else "table",
                        cell_notes_complete=notes_complete and lineage_complete)


def amount_text(value, column) -> str:
    return value.amount_text(column.unit) if column.unit_state == "confirmed" else \
        (value.raw if value.raw is not None else "")


def result_rows(output: dict) -> list[list[str]]:
    """Every returned row of a saved query output as the view states its values."""
    result = TableQueryResult.model_validate(output)
    return [[amount_text(value, column) for column, value in zip(result.columns, row, strict=False)]
            for row in result.rows]


def summary(result: TableQueryResult) -> str:
    """The evidence excerpt: the first rows as `name = amount` (amounts in their base unit)."""
    lines = []
    for row in result.rows[:5]:
        lines.append(", ".join(f"{column.name} = {amount_text(value, column)}"
                               for column, value in zip(result.columns, row, strict=False)
                               if not column.name.startswith("_")))
    head = f"{result.row_count}행" + (" (일부)" if result.truncated else "")
    return (head + ": " + " / ".join(lines)) if lines else head


def view(result: TableQueryResult) -> dict:
    content: dict = {
        "sql": result.sql, "interpretation": result.interpretation,
        "columns": [{"name": column.name, "type": column.value_type.value,
                     **({"unit": column.unit} if column.unit else {}),
                     **({"unit_state": column.unit_state} if column.unit_state else {})}
                    for column in result.columns],
        # every returned row (at most 100): what the answer model and calculations can use is what is checked
        "rows": [[amount_text(value, column) for column, value in zip(result.columns, row, strict=False)]
                 for row in result.rows],
        "row_count": result.row_count, "truncated": result.truncated, "lineage": result.lineage.level,
        "warnings": list(result.warnings), "conditions": condition_literals(result.sql)}
    if result.unmatched_values:
        content["unmatched_values"] = result.unmatched_values
    if result.row_headers:
        content["row_headers"] = [item.to_contract() for item in result.row_headers]
    if result.table_context:
        content["table_context"] = [item.to_contract() for item in result.table_context]
    return content


def query_item(targets: Sequence[QueryTarget], scope: RunScope, tool_call_id: str,
               result: TableQueryResult) -> Item:
    by_alias = {target.alias: target for target in targets}
    inputs = []
    for source in result.source_ranges:
        target = next((t for t in targets if t.ref.element_id == source.element_id), None)
        if target is None:
            continue
        inputs.append(make_evidence(
            kind="element", document_ids=[target.element.document_id], element_ref=source,
            snapshot_id=scope.snapshot_id, source_locations=[target.dataset.source_location],
            excerpt=_headers_text(target.element)[:EXCERPT_CHARS], values=[],
            provenance=target.element.provenance, quality_status=target.element.quality_status))
    first = targets[0].element
    values = [value for row in result.rows for value in row if value.value is not None][:50]
    evidence = derived_evidence(
        "query_result", run_id=scope.run_id, tool_call_id=tool_call_id, snapshot_id=scope.snapshot_id,
        inputs=inputs, excerpt=summary(result), values=values, provenance=first.provenance,
        quality_status=first.quality_status,
        source_locations=[target.dataset.source_location for target in by_alias.values()],
        query_plan_hash=result.query_hash, document_ids=sorted({t.element.document_id for t in targets}))
    return Item(evidence=evidence, content=view(result), assess=provided_items(targets, result),
                confidence=first.provenance.confidence)


def _headers_text(element: Element) -> str:
    rows: dict[int, list[str]] = {}
    for (row, _), text in sorted(header_cells(element).items()):
        rows.setdefault(row, []).append(text)
    return "\n".join(" | ".join(values) for values in rows.values())


def provided_items(targets: Sequence[QueryTarget], result: TableQueryResult) -> list[AssessmentItem]:
    """Each table as its search hit was checked (a small table's content, a large table's header cells: the
    column names the result shows) and the result view (module doc); never a large table's rows. Built from the result alone, so a stored result gives
    the same items (`query_check_items`)."""
    shown = json.dumps(view(result), ensure_ascii=False, sort_keys=True, default=str)
    read = {use.alias for use in result.tables} or {target.alias for target in targets}
    items = []
    for target in targets:
        location = target.dataset.source_location
        if keeps_every_cell(target.element):
            # the table as its search hit was checked: the same item, so the check is not made again
            items.append(assessment_item(target.element))
        elif headers := header_cells(target.element):
            items.append(cells_item(target.element, location, headers))
        if target.alias not in read:
            continue
        source_range = SourceRange(document_id=target.element.document_id,
                                   source_unit_ids=[location.source_unit_id], source_locations=[location])
        items.append(make_item(source_range, EvidenceKind.TABLE_VALUE,
                               assessment_value(EvidenceKind.TABLE_VALUE, text=shown)))
    return items


def _stored_targets(models: ModelStore, datasets: DatasetAccess, query: TableQuery) -> list[QueryTarget] | None:
    targets = []
    for table in query.tables:
        ref = table.target.model_copy(update={"range": None})
        element = models.get_element(ref.document_id, ref.generation, ref.element_id)
        dataset = datasets.dataset(element)
        if element is None or dataset is None:
            return None
        targets.append(QueryTarget(table.alias, ref, element, dataset))
    return targets


def query_check_items(models: ModelStore, datasets: DatasetAccess, query: TableQuery, output: dict
                      ) -> list[AssessmentItem] | None:
    """The check items of a saved query result, rebuilt from its immutable output as the first run built them
    (nothing is executed or read again). `None` when a table or its dataset no longer exists."""
    targets = _stored_targets(models, datasets, query)
    if targets is None:
        return None
    return provided_items(targets, TableQueryResult.model_validate(output))


def stored_item(models: ModelStore, datasets: DatasetAccess, scope: RunScope, tool_call_id: str,
                query: TableQuery, output: dict) -> Item | None:
    """The item of a saved query result (resume: nothing is executed again); `None` when it cannot be rebuilt."""
    targets = _stored_targets(models, datasets, query)
    if targets is None:
        return None
    return query_item(targets, scope, tool_call_id, TableQueryResult.model_validate(output))
