"""What each table element's dataset is built from (design table-datasets §3.1), shared by the extraction, which
builds the datasets, and the upload assessment, which assesses the same cells before them (#61 review R03):

- an XLSX region: its typed cells (`tables.sources.grid_from_xlsx_region`: the shown text and the stored value);
- a streamed XLSX sheet (too large for a grid): its region, which the extraction reads as a stream;
- any other table: the cells of the table element (`tables.sources.grid_from_element`).

A table split across pages (`CONTINUES` relations) becomes one grid on its first part (design table-datasets §4).
Grids are made only when called, so a failure is that table's alone.
"""
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from typing import Any

from indexer.contract.enums import ElementType, RelationType
from indexer.contract.model import TableExtension
from indexer.contract.values import Origin
from indexer.ingestion.formats import LOCAL_FORMATS, TABULAR_TEXT_FORMATS
from indexer.ingestion.parser_output import ParserOutput
from indexer.tables.grid import TableGrid, merge_grids
from indexer.tables.sources import grid_from_element, grid_from_xlsx_region

GridSource = Callable[[], TableGrid]


def table_sources(output: ParserOutput, build) -> dict[str, GridSource | Mapping[str, Any]]:
    """element id → a grid factory, or the region of a streamed XLSX sheet (module doc)."""
    from indexer.ingestion.datasets import region_confirmed

    regions = {(region.get("sheet"), f"{region.get('start')}:{region.get('end')}"): region
               for item in output.elements if isinstance(region := item.get("_xlsx_region"), Mapping)}
    sources: dict[str, GridSource | Mapping[str, Any]] = {}
    for element in build.elements:
        if element.element_type != ElementType.TABLE or element.extension is None:
            continue
        extension = TableExtension.model_validate(element.extension.data)
        if not extension.cells:
            continue
        location = element.source_locations[0] if element.source_locations else None
        # a table the source itself holds is source; one a parser or OCR read — also inside an image of a local format
        # (`routes.native_images`) — is a reading, never the source's own statement
        origin = ("source" if output.format in LOCAL_FORMATS and element.provenance.origin == Origin.SOURCE
                  else "parser")
        region = regions.get((location.sheet_name, location.a1_range)) if location is not None else None
        if region is not None and isinstance(region.get("stream"), Mapping):
            sources[element.element_id] = region
        elif region is not None:
            sources[element.element_id] = partial(grid_from_xlsx_region, region,
                                                  header_confirmed=region_confirmed(region))
        else:
            make = partial(grid_from_element, extension, origin=origin, route="native" if origin == "source" else "layout",
                           provider=build.readers.get(element.element_id) or (
                               output.provider if origin == "source" else output.parser_provider or output.provider),
                           page=location.page_number if location else None)
            sources[element.element_id] = _headerless_unless_marked(make) if output.format in TABULAR_TEXT_FORMATS \
                else make
    return _merge_continuations(build, sources)


def _headerless_unless_marked(make: GridSource) -> GridSource:
    """A delimited file's table: its first record is a header only where the uploader declared it (the reader marks
    those cells); everywhere else the source declares no header row. The rest of the structure is the analysis of
    any table."""
    def grid() -> TableGrid:
        made = make()
        # the uploader's declaration is the source's own statement of its header rows (`header=first_row`: the
        # one the reader marked; otherwise none), and the columns are those of the file
        declared = 1 if any(cell.header for cell in made.cells) else 0
        return replace(made, signals=replace(made.signals, header_rows=declared, source_columns=True))
    return grid


def continuation_chains(build) -> list[list[str]]:
    """Table elements linked by `CONTINUES` (a table split across pages: the later part continues the earlier),
    as chains from the first part."""
    previous = {relation.source.element_ref.element_id: relation.target.element_ref.element_id
                for relation in build.relations if relation.relation_type == RelationType.CONTINUES
                and relation.source.element_ref is not None and relation.target.element_ref is not None}
    following = {target: source for source, target in previous.items()}
    chains = []
    for head in sorted(set(previous.values()) - set(previous)):
        chain = [head]
        while chain[-1] in following and following[chain[-1]] not in chain:
            chain.append(following[chain[-1]])
        chains.append(chain)
    return chains


def _merge_continuations(build, sources: dict) -> dict:
    """A table split across pages becomes one grid on its first part; the other parts keep their grid elements."""
    for chain in continuation_chains(build):
        if not all(isinstance(sources.get(element_id), partial) for element_id in chain):
            continue
        parts = [sources[element_id] for element_id in chain]

        def merged(parts=parts):
            grids = [part() for part in parts]
            return merge_grids([(grid, grid.cells[0].source.get("page") if grid.cells else None) for grid in grids])

        sources[chain[0]] = merged
        for element_id in chain[1:]:
            sources.pop(element_id)
    return sources
