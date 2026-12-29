"""XLSX region separation, layered headers, display values, filters, joins and reprocessing."""

from datetime import datetime, timedelta
from zipfile import ZipFile

import pytest
from indexer.contracts import IndexerError
from indexer.office_inspection import SheetLimits, inspect_office
from indexer.parsing.native_documents import NativeExtractor, reset_xlsx_review
from indexer.parsing.xlsx_format import render
from indexer.xlsx_structure import SheetProposal, validate
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.table import Table

DOCUMENT = 'bb58ab7a-806e-4130-818b-f78eda55d3ac'
VERSION = '7db28131-ad86-4c34-8a8c-6dcd2f16d23e'


def native(path, review=None):
    result = NativeExtractor(xlsx_review=review).extract(path, 'xlsx')
    return {'parser_result': result.raw, 'elements': result.elements}


def region(start, end, kind='table', headers=(), **changes):
    return {'start': start, 'end': end, 'kind': kind, 'headers': list(headers),
            'title': None, 'uncertain': False, **changes}


def bold_row(sheet, row, values, column=1):
    for offset, value in enumerate(values):
        cell = sheet.cell(row, column + offset, value)
        cell.font = Font(bold=True)


def spans(raw):
    return [(item['start'], item['end'], item['kind']) for item in raw['xlsx_sheets'][0]['regions']]


def patch_sheet(path, target, change):
    with ZipFile(path) as source, ZipFile(target, 'w') as destination:
        for item in source.infolist():
            value = source.read(item)
            if item.filename == 'xl/worksheets/sheet1.xml':
                value = change(value)
            destination.writestr(item, value)


# X1 — independent tables


def test_tables_of_different_widths_and_positions_are_separate_regions(tmp_path):
    path = tmp_path / 'blocks.xlsx'
    book = Workbook()
    sheet = book.active
    bold_row(sheet, 1, ['이름', '부서', '점수'])
    for row, values in enumerate([('가', '개발', 10), ('나', '기획', 20), ('다', '운영', 30), ('라', '개발', 40)], 2):
        for col, value in enumerate(values, 1):
            sheet.cell(row, col, value)
    bold_row(sheet, 8, ['코드', '항목', '수량', '단가', '비고'])
    for row in range(9, 13):
        for col, value in enumerate([f'C{row}', '부품', row, row * 100, '정상'], 1):
            sheet.cell(row, col, value)
    bold_row(sheet, 1, ['월', '매출'], column=7)
    for row in range(2, 5):
        sheet.cell(row, 7, f'{row}월')
        sheet.cell(row, 8, row * 10)
    book.save(path)
    raw = native(path)['parser_result']
    assert spans(raw) == [('A1', 'C5', 'table'), ('G1', 'H4', 'table'), ('A8', 'E12', 'table')]
    regions = raw['xlsx_sheets'][0]['regions']
    assert all(item['status'] == 'unverified' for item in regions)
    assert regions[2]['headers'] == ['A8', 'B8', 'C8', 'D8', 'E8']


def test_blank_rows_inside_one_table_and_a_title_above_it_stay_together(tmp_path):
    path = tmp_path / 'one-table.xlsx'
    book = Workbook()
    sheet = book.active
    sheet['A1'] = '매출 현황'
    sheet['A1'].font = Font(bold=True)
    bold_row(sheet, 3, ['지점', '금액', '건수'])
    for row, values in {4: ('서울', 10, 1), 5: ('부산', 20, 2), 7: ('대구', 30, 3), 8: ('광주', 40, 4)}.items():
        for col, value in enumerate(values, 1):
            sheet.cell(row, col, value)
    book.save(path)
    raw = native(path)['parser_result']
    assert spans(raw) == [('A1', 'C8', 'table')]
    table = raw['xlsx_sheets'][0]['regions'][0]
    assert table['title'] == 'A1' and table['headers'] == ['A3', 'B3', 'C3']


def test_a_new_header_after_a_blank_row_starts_a_new_table(tmp_path):
    path = tmp_path / 'stacked.xlsx'
    book = Workbook()
    sheet = book.active
    for start in (1, 5):
        bold_row(sheet, start, ['항목', '값'])
        sheet.cell(start + 1, 1, '가')
        sheet.cell(start + 1, 2, start)
        sheet.cell(start + 2, 1, '나')
        sheet.cell(start + 2, 2, start + 1)
    book.save(path)
    raw = native(path)['parser_result']
    assert spans(raw) == [('A1', 'B3', 'table'), ('A5', 'B7', 'table')]
    assert {'axis': 'row', 'after': 3, 'reason': 'separate_block'} in raw['xlsx_sheets'][0]['boundary_candidates']


# X2 — inferred context in chunks




# X4 — layered and merged headers, merged group labels


def layered_workbook(path):
    book = Workbook()
    sheet = book.active
    sheet['A1'], sheet['B1'], sheet['B2'], sheet['C2'] = '구분', '2023', '상반기', '하반기'
    sheet.merge_cells('A1:A2')
    sheet.merge_cells('B1:C1')
    sheet['A3'], sheet['B3'], sheet['C3'], sheet['B4'], sheet['C4'] = '서울', 10, 20, 30, 40
    sheet.merge_cells('A3:A4')
    sheet['A5'], sheet['B5'], sheet['C5'] = '부산', 5, 6
    book.save(path)




def test_layered_headers_are_inferred_from_merges_and_rejected_when_columns_share_a_leaf(tmp_path):
    path = tmp_path / 'layered.xlsx'
    layered_workbook(path)
    data = native(path)['parser_result']['xlsx_sheets'][0]
    inferred = data['regions'][0]
    assert inferred['headers'] == ['A1', 'B1', 'B2', 'C2'] and inferred['status'] == 'unverified'
    with pytest.raises(ValueError, match='각 열에 하나씩'):
        validate(data, SheetProposal.model_validate({'regions': [region('A1', 'C5', headers=('A1', 'B1'))],
                                                     'excluded': {}}), 'user')
    with pytest.raises(ValueError, match='헤더 행'):
        validate(data, SheetProposal.model_validate({'regions': [region('A1', 'C5', headers=('A1', 'B1', 'B2'))],
                                                     'excluded': {}}), 'user')


# X5 — display values


def test_display_values_follow_common_excel_formats_without_changing_values(tmp_path):
    path = tmp_path / 'formats.xlsx'
    book = Workbook()
    sheet = book.active
    entries = [('A1', 0.253, '0.0%'), ('B1', 1234567.891, '#,##0.00'), ('C1', datetime(2024, 3, 1), 'mm-dd-yy'),
               ('D1', timedelta(hours=26, minutes=5), '[h]:mm'), ('E1', -1500, '#,##0;(#,##0)'),
               ('F1', 0.1 + 0.2, 'General'), ('G1', 45, '"₩"#,##0'),
               ('H1', datetime(2024, 3, 1, 14, 5), 'yyyy"년" m"월" d"일" h:mm AM/PM'), ('I1', 12345, '0.00E+00')]
    for key, value, mask in entries:
        sheet[key] = value
        sheet[key].number_format = mask
    book.save(path)
    cells = {cell['address']: cell for cell in native(path)['parser_result']['xlsx_sheets'][0]['cells']}
    assert {key: cells[key]['display_text'] for key in cells} == {
        'A1': '25.3%', 'B1': '1,234,567.89', 'C1': '2024-03-01', 'D1': '26:05', 'E1': '(1,500)', 'F1': '0.3',
        'G1': '₩45', 'H1': '2024년 3월 1일 2:05 PM', 'I1': '12345'}
    assert cells['A1']['value'] == 0.253 and cells['A1']['value_category'] == 'percent_fraction'
    assert cells['D1']['value_type'] == 'duration' and cells['D1']['value_category'] == 'duration_seconds'
    assert cells['I1']['display_kind'] == 'unsupported_format' and cells['I1']['value'] == 12345
    assert render(5, 'integer', '000-0000') == ('000-0005', 'formatted', '000-0000')
    assert render(0.5, 'number', '#.##')[0] == '.5'




# X6 — filters


def status_table(path):
    book = Workbook()
    sheet = book.active
    sheet.append(['상태', '금액', '지역'])
    for row in [('완료', 0.1 + 0.2, '서울'), (None, 0.3, '서울 '), ('진행', 1, 'Seoul'), ('완료', 2, '부산')]:
        sheet.append(row)
    sheet.add_table(Table(displayName='Status', ref='A1:C5'))
    book.save(path)
    return native(path)['parser_result']




# X7 — join aggregates


def join_tables(path):
    book = Workbook()
    departments = book.active
    departments.title = 'Departments'
    departments.append(['부서', '예산'])
    departments.append(['D1', 100])
    departments.append(['D2', 50])
    departments.add_table(Table(displayName='Departments', ref='A1:B3'))
    employees = book.create_sheet('Employees')
    employees.append(['부서', '이름'])
    for row in [('D1', '가'), ('D1', '나'), ('D2', '다')]:
        employees.append(row)
    employees.add_table(Table(displayName='Employees', ref='A1:B4'))
    book.save(path)
    return native(path)['parser_result']






# X9-3 — totals rows






# X3 and X9-2 — size limits and formatting-only cells


def test_oversized_sheets_are_rejected_before_loading_the_workbook(tmp_path, monkeypatch):
    from indexer.parsing import native_documents

    path = tmp_path / 'large.xlsx'
    book = Workbook()
    sheet = book.active
    for row in range(1, 5002):
        sheet.cell(row, 1, row)
    book.save(path)

    def unexpected(*_args, **_kwargs):
        raise AssertionError('the workbook must not be loaded')

    monkeypatch.setattr(native_documents, 'load_workbook', unexpected)
    with pytest.raises(IndexerError) as error:
        NativeExtractor().extract(path, 'xlsx')
    assert error.value.code == 'NATIVE_TABLE_LIMIT' and error.value.status == 413


def test_formatting_only_cells_are_compressed_and_bounded(tmp_path):
    path = tmp_path / 'styled.xlsx'
    book = Workbook()
    sheet = book.active
    sheet['A1'] = '값'
    fill = PatternFill('solid', fgColor='FFEEEEEE')
    for row in range(2, 22):
        for col in range(2, 12):
            sheet.cell(row, col).fill = fill
    book.save(path)
    data = native(path)['parser_result']['xlsx_sheets'][0]
    assert [cell['address'] for cell in data['cells']] == ['A1'] and data['bounds'] == [1, 1, 1, 1]
    assert data['style_only_cells'] == 200
    assert [(item['start'], item['end']) for item in data['style_ranges']] == [('B2', 'K21')]
    with pytest.raises(IndexerError):
        inspect_office(path, native_cells=True, limits=SheetLimits(cell_elements=50))


# X9-1 — optional cell references


def test_cells_without_references_follow_their_row_position(tmp_path):
    path, patched = tmp_path / 'source.xlsx', tmp_path / 'patched.xlsx'
    book = Workbook()
    sheet = book.active
    sheet['A1'], sheet['C1'], sheet['D1'] = '첫째', '셋째', '넷째'
    sheet['A2'] = 7
    book.save(path)
    patch_sheet(path, patched, lambda data: data.replace(b'<c r="A1"', b'<c').replace(b'<c r="D1"', b'<c')
                .replace(b'<c r="A2"', b'<c'))
    cells = {cell['address']: cell['display_text'] for cell in native(patched)['parser_result']['xlsx_sheets'][0]['cells']}
    assert cells == {'A1': '첫째', 'C1': '셋째', 'D1': '넷째', 'A2': '7'}
    contradiction = tmp_path / 'contradiction.xlsx'
    patch_sheet(path, contradiction, lambda data: data.replace(b'<c r="C1"', b'<c r="C2"'))
    with pytest.raises(IndexerError, match='문서 내부 구조'):
        inspect_office(contradiction)


# X8 — reviews across reprocessing


def test_stale_reviews_do_not_fail_reparsing_and_can_be_reset(tmp_path):
    path = tmp_path / 'review.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.append(['ID', '값'])
    sheet.append([1, 2])
    book.save(path)
    stale = {'Sheet': {'regions': [region('A1', 'A2')], 'excluded': {}},
             'Gone': {'regions': [region('A1', 'A1', 'text')], 'excluded': {}}}
    state = native(path, stale)
    raw = state['parser_result']
    data = raw['xlsx_sheets'][0]
    assert raw['xlsx_review_state']['Sheet']['status'] == 'stale' and raw['xlsx_review_state']['Gone']['status'] == 'stale'
    assert data['stale_review']['regions'][0]['end'] == 'A2' and data.get('analysis_status') != 'reviewed'
    assert any('이전 구조 검토' in warning for warning in raw['warnings'])

    valid = {'Sheet': {'regions': [region('A1', 'B2', headers=('A1', 'B1'))], 'excluded': {}}}
    reviewed = native(path, valid)
    raw, elements = reviewed['parser_result'], reviewed['elements']
    assert raw['xlsx_review_state']['Sheet']['status'] == 'applied'
    reset_raw, reset_elements = reset_xlsx_review(raw, elements, ['Sheet'])
    sheet_data = reset_raw['xlsx_sheets'][0]
    assert sheet_data['analysis_status'] == 'review_reset' and 'Sheet' not in reset_raw['xlsx_review_state']
    assert all(item['verification'] != 'user_verified' for item in sheet_data['regions'])
    assert any(item.get('_xlsx_region') for item in reset_elements)


@pytest.mark.parametrize("limits, message", [
    (SheetLimits(cell_elements=2), "시트 크기가 직접 추출 범위를 넘습니다. 시트를 나눠 다시 올려 주세요."),
    (SheetLimits(workbook_cell_elements=4), "통합 문서 전체의 셀 수가 직접 추출 범위를 넘습니다. 파일을 나눠 다시 올려 주세요."),
], ids=["sheet", "workbook"])
def test_a_cell_limit_says_whether_to_split_the_sheet_or_the_file(tmp_path, limits, message):
    book = Workbook()
    for sheet in (book.active, book.create_sheet()):  # three cells each: within a sheet's four, past the book's four
        sheet.append([1, 2, 3])
    path = tmp_path / "two.xlsx"
    book.save(path)
    with pytest.raises(IndexerError) as error:
        inspect_office(path, native_cells=True, limits=limits)
    assert error.value.message == message
