"""A synthetic XLSX data sheet (an Excel table with a declared total row and a hidden row)."""
import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.worksheet.table import Table

ROWS = [["부서", "품목", "금액(원)", "수량", "일자"],
        ["영업", "장비", 100, 2, datetime(2026, 1, 5)],
        ["영업", "소모품", 50, 5, datetime(2026, 2, 1)],
        ["개발", "장비", 300, 1, datetime(2026, 3, 10)],
        ["개발", "교육", None, 3, datetime(2026, 1, 20)],
        ["지원", "장비", 70, 4, datetime(2026, 4, 1)],
        ["합계", None, 520, 15, None]]


def budget_xlsx() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "예산"
    for row in ROWS:
        sheet.append(row)
    sheet.row_dimensions[6].hidden = True
    sheet.add_table(Table(displayName="Budget", ref="A1:E7", totalsRowCount=1))
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()
