"""#61 sixth review (N05-1, N07-1, N09–N11): the assessment policy is kept — a combination within one assessment
target is judged — while the size of a model call stays apart from the size of a target, and completion, failure,
retry and the right to assess (the lease) are tracked per target."""
from tests.test_assessment_review3 import _units
from tests.test_assessment_review5 import _blocks, _cell

# --- N07-1: a row's structure comes from every cell that occupies it ------------------------------------------------


def _merged_table(first_row=0):
    """구분 | 식별번호 header, then A | 111 (the value spans two rows), B (only its row header), C | 222."""
    top = first_row
    return [_cell(top, 0, "구분", True), _cell(top, 1, "식별번호", True),
            _cell(top + 1, 0, "A", True), _cell(top + 1, 1, "111", row_span=2),
            _cell(top + 2, 0, "B", True),
            _cell(top + 3, 0, "C", True), _cell(top + 3, 1, "222")]


def test_n07_1_a_row_filled_by_a_merged_value_from_above_is_a_row_of_values():
    """The reproduction: row B's own cells are headers only, but the merged value above fills the rest of it — it is
    read with the real column headers and never replaces them for the rows below."""
    header, _row_a, row_b, row_c = _units(_blocks(_merged_table())[0])
    assert header == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호"
    assert row_b == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호\n[from above] 1,1: 111\n[row header] 2,0: B"
    assert row_c == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호\n[row header] 3,0: C\n3,1: 222"


def test_n07_1_the_same_rows_read_the_same_across_a_block_boundary():
    """The rows straddling a block boundary (the merged value in one block, the row it reaches into in the next)
    read as they do inside one block."""
    from indexer.security.elements import TABLE_BLOCK_ROWS

    start = TABLE_BLOCK_ROWS - 2  # header at 48, A at 49 (block 0), B at 50 and C at 51 (block 1)
    filler = [_cell(row, 0, f"행{row}") for row in range(start)]
    _first, second = _blocks(filler + _merged_table(start))
    row_b, row_c = _units(second)
    assert row_b == (f"[column header] {start},0: 구분\n[column header] {start},1: 식별번호\n"
                     f"[from above] {start + 1},1: 111\n[row header] {start + 2},0: B")
    assert row_c.startswith(f"[column header] {start},0: 구분\n[column header] {start},1: 식별번호\n")


def test_n07_1_a_header_spanning_rows_still_extends_a_header_band():
    """A header band whose first row holds a header spanning both header rows: the second row is filled by header
    cells only, so it continues the band and both head the values."""
    cells = [_cell(0, 0, "기간", True, row_span=2), _cell(0, 1, "금액", True, col_span=2),
             _cell(1, 1, "원", True), _cell(1, 2, "달러", True),
             _cell(2, 0, "1월"), _cell(2, 1, "100"), _cell(2, 2, "1")]
    *_, values = _units(_blocks(cells)[0])
    assert values.splitlines()[:4] == ["[column header] 0,0: 기간", "[column header] 0,1: 금액",
                                       "[column header] 1,1: 원", "[column header] 1,2: 달러"]
