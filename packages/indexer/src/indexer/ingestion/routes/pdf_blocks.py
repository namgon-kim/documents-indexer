"""The blocks a layout model (Docling) finds on the pages of a PDF: where each is, what kind it is and the order they
are read in. Only that is taken from the model; the words are the file's own (`pdf_text`). A model that cannot be run
is not replaced by another way of reading: the error goes to the caller (contract 3.6, PDF 텍스트층의 읽기)."""
import logging
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from indexer.observability import log_event

LOG = logging.getLogger("indexer.ingestion.pdf_blocks")


@dataclass(frozen=True)
class Cell:
    rows: tuple[int, int]  # first row, the row after the last
    columns: tuple[int, int]
    box: tuple[float, float, float, float] | None  # as `Block.box`; None where the model gives no place
    header: bool = False  # a column or row heading


@dataclass(frozen=True)
class Block:
    label: str  # Docling's `DocItemLabel` value
    box: tuple[float, float, float, float]  # left, top, right, bottom in page points, origin at the top left
    cells: tuple[Cell, ...] = ()  # of a table

    def holds(self, x: float, y: float) -> bool:
        left, top, right, bottom = self.box
        return left - 1 <= x <= right + 1 and top - 1 <= y <= bottom + 1

    @property
    def area(self) -> float:
        left, top, right, bottom = self.box
        return (right - left) * (bottom - top)


_LOCK = threading.Lock()  # one model in memory, one conversion at a time


@lru_cache(maxsize=1)
def _converter():
    # imported here: loading the model libraries takes seconds, and only a PDF with text needs them
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions()
    options.do_ocr = False  # pictures are read by the image models (contract 3.6)
    options.do_table_structure = True
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})


def fetch_models(directory: str) -> None:
    """Download the model files `layout_blocks` uses (the image build and CI), for `DOCLING_ARTIFACTS_PATH`."""
    from docling.utils.model_downloader import download_models

    download_models(output_dir=Path(directory), with_layout=True, with_tableformer=True,
                    with_form_field_classifier=False, with_code_formula=False, with_picture_classifier=False,
                    with_rapidocr=False)


def _box(bbox, height: float) -> tuple[float, float, float, float]:
    box = bbox.to_top_left_origin(height)
    return box.l, box.t, box.r, box.b


def _cells(item, height: float) -> tuple[Cell, ...]:
    return tuple(Cell((cell.start_row_offset_idx, cell.end_row_offset_idx),
                      (cell.start_col_offset_idx, cell.end_col_offset_idx),
                      _box(cell.bbox, height) if cell.bbox is not None else None,
                      cell.column_header or cell.row_header)
                 for cell in getattr(getattr(item, "data", None), "table_cells", ()))


def layout_blocks(path: Path) -> dict[int, list[Block]]:
    """{page number: blocks in reading order}. A page the model could not process has none."""
    from docling.datamodel.base_models import ConversionStatus
    from docling_core.types.doc import ContentLayer

    with _LOCK:
        result = _converter().convert(path, raises_on_error=False)
    failed = {error.page_no for error in result.errors}
    # a document that could not be run, or an error that is no page's own, is not a page to leave out
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS) or None in failed:
        raise RuntimeError(f"layout analysis did not complete: {result.status.value} "
                           f"{[error.error_message for error in result.errors]}")
    for number in sorted(failed):
        log_event(LOG, "pdf page layout could not be analysed", logging.WARNING, page=number)
    document = result.document
    pages: dict[int, list[Block]] = {}
    for item, _ in document.iterate_items(included_content_layers={ContentLayer.BODY, ContentLayer.FURNITURE},
                                          traverse_pictures=True):
        for place in getattr(item, "prov", ()):
            height = document.pages[place.page_no].size.height
            pages.setdefault(place.page_no, []).append(
                Block(item.label.value, _box(place.bbox, height), _cells(item, height)))
    return pages
