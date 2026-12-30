"""`security.elements.table_rows` (#61 review N03, N07, R09): the text a model reads a table as — one text per row,
with the column headers in force and the cells that reach into it."""
from indexer.security.elements import TableCell, table_rows


def _cell(row, col, text, header=False, *, row_span=1, col_span=1, raw=None):
    return TableCell(row, col, row_span, col_span, text, raw, header)


def test_every_row_is_read_with_the_header_of_its_columns():
    cells = [_cell(0, 0, "계좌번호", True)] + [_cell(row, 0, f"{row:013d}") for row in range(1, 60)]
    header, *rows = table_rows(cells)
    assert header == "[column header] 0,0: 계좌번호"
    assert rows == [f"[column header] 0,0: 계좌번호\n{row},0: {row:013d}" for row in range(1, 60)]


def test_the_headers_in_force_are_the_nearest_band_never_every_header_seen():
    """A second header band (a table whose columns change, a header repeated per page) replaces the first."""
    cells = [_cell(0, 0, "성명", True), _cell(0, 1, "주민번호", True)]
    cells += [_cell(row, col, f"v{row}") for row in range(1, 30) for col in (0, 1)]
    cells += [_cell(30, 0, "품목", True), _cell(30, 1, "수량", True)]
    cells += [_cell(row, col, f"w{row}") for row in range(31, 35) for col in (0, 1)]
    for text in table_rows(cells)[31:]:
        assert "성명" not in text and "주민번호" not in text and "[column header] 30,0: 품목" in text


def test_a_wide_row_carries_the_headers_of_every_column_and_its_row_header():
    cells = [_cell(0, 0, "구분", True)] + [_cell(0, col, f"{col}열 " + "머리글" * 20, True) for col in range(1, 9)]
    for row in range(1, 4):
        cells += [_cell(row, 0, f"행{row}", True)] + [_cell(row, col, f"값{row}-{col}") for col in range(1, 9)]
    for text in table_rows(cells)[1:]:
        lines = text.splitlines()
        values = [line for line in lines if not line.startswith("[")]
        assert len(values) == 8
        for line in values:
            row, col = (int(value) for value in line.split(":")[0].split(","))
            assert any(header.startswith(f"[column header] 0,{col}:") for header in lines)
            assert f"[row header] {row},0: 행{row}" in lines


def test_a_merged_header_applies_to_every_column_it_covers():
    cells = [_cell(0, 0, "연락처", True, col_span=2), _cell(1, 0, "010"), _cell(1, 1, "1234")]
    assert table_rows(cells)[1] == "[column header] 0,0: 연락처\n1,0: 010\n1,1: 1234"


def test_a_header_row_is_one_text_and_heads_only_the_columns_of_a_row():
    cells = [_cell(0, col, f"{col}번 " + "긴머리글 " * 20, True) for col in range(4)] + [_cell(1, 0, "값")]
    header, row = table_rows(cells)
    assert all(f"{col}번" in header for col in range(4))
    assert row.startswith("[column header] 0,0: 0번") and "1번" not in row and row.endswith("1,0: 값")


def test_a_header_is_read_with_the_value_stored_with_it():
    cells = [_cell(0, 0, "표시 머리글", True, raw="RAW_COLUMN"), _cell(1, 0, "행 머리글", True, raw="RAW_ROW"),
             _cell(1, 1, "값")]
    row = table_rows(cells)[1]
    assert "RAW_COLUMN" in row and "RAW_ROW" in row


def test_a_value_spanning_columns_is_read_with_the_header_of_every_column_it_covers():
    cells = [_cell(0, 0, "구분", True), _cell(0, 1, "성명", True), _cell(0, 2, "주민번호", True), _cell(0, 3, "비고", True)]
    cells += [_cell(1, 0, "1"), _cell(1, 1, "홍길동 9001011234567", col_span=2), _cell(1, 3, "-")]
    row = table_rows(cells)[1]
    assert "[column header] 0,1: 성명" in row and "[column header] 0,2: 주민번호" in row


def test_a_row_header_spanning_rows_is_read_with_every_row_it_covers():
    cells = [_cell(0, 0, "부서", True), _cell(0, 1, "연락처", True)]
    cells += [_cell(1, 0, "인사팀", True, row_span=3), _cell(1, 1, "010-1")]
    cells += [_cell(2, 1, "010-2"), _cell(3, 1, "010-3"), _cell(4, 0, "총무팀", True), _cell(4, 1, "010-4")]
    rows = table_rows(cells)
    for row in (2, 3):
        assert rows[row] == f"[column header] 0,0: 부서\n[column header] 0,1: 연락처\n" \
                            f"[row header] 1,0: 인사팀\n{row},1: 010-{row}"
    assert "인사팀" not in rows[4]


def test_a_row_filled_by_a_merged_value_from_above_is_a_row_of_values():
    """Row B's own cells are headers only, but the merged value above fills the rest of it: it is read with the
    real column headers and never replaces them for the rows below."""
    cells = [_cell(0, 0, "구분", True), _cell(0, 1, "식별번호", True),
             _cell(1, 0, "A", True), _cell(1, 1, "111", row_span=2),
             _cell(2, 0, "B", True),
             _cell(3, 0, "C", True), _cell(3, 1, "222")]
    header, _row_a, row_b, row_c = table_rows(cells)
    assert header == "[column header] 0,0: 구분\n[column header] 0,1: 식별번호"
    assert row_b == f"{header}\n[from above] 1,1: 111\n[row header] 2,0: B"
    assert row_c == f"{header}\n[row header] 3,0: C\n3,1: 222"


def test_a_header_spanning_rows_still_extends_a_header_band():
    cells = [_cell(0, 0, "기간", True, row_span=2), _cell(0, 1, "금액", True, col_span=2),
             _cell(1, 1, "원", True), _cell(1, 2, "달러", True),
             _cell(2, 0, "1월"), _cell(2, 1, "100"), _cell(2, 2, "1")]
    assert table_rows(cells)[-1].splitlines()[:4] == [
        "[column header] 0,0: 기간", "[column header] 0,1: 금액", "[column header] 1,1: 원", "[column header] 1,2: 달러"]
