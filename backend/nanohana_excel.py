"""なのはな Excel header — reproduce printed 2-row layout (merges, borders, widths)."""
from __future__ import annotations

from typing import Iterable, Optional

from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter

# Printed form proportions (from source 発注書).
_COL_WIDTHS = {
    "A": 8.25,   # 注文No.
    "B": 4.625,  # 特価
    "C": 24.625, # 商品名
    "D": 11.125, # 規格容量
    "E": 9.0,    # 納入価格
    "F": 4.625,  # 入数
    "G": 8.5,    # C／P
    "H": 6.5,    # 総数
}
_ROW_HEIGHT = 21.95
_FONT_NAME = "ＭＳ Ｐゴシック"
_FONT_SIZE = 11

_THIN = Side(style="thin", color="000000")
_DASHED = Side(style="dashed", color="000000")
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _font() -> Font:
    return Font(name=_FONT_NAME, size=_FONT_SIZE, color="000000", bold=False)


def _border(left=None, right=None, top=None, bottom=None) -> Border:
    return Border(left=left, right=right, top=top, bottom=bottom)


def nanohana_header_cols(n_dates: int = 1) -> int:
    """Fixed 6 + 2 per delivery date."""
    return 6 + max(1, n_dates) * 2


def write_nanohana_header(ws, dates: Iterable[str], start_row: int = 1) -> int:
    """Write the 2-row printed header. Returns the data start row (1-based).

    Layout (one date):
      R1: 注文No. | 特価 | 商品名 | 納品日 (merge×3) | {date} (merge×2)
      R2: (v-merge) | (v) | (v)   | 規格容量|納入価格|入数 | C／P | 総数
    """
    dates = [str(d).strip() for d in dates if str(d).strip()]
    if not dates:
        dates = [""]

    r1, r2 = start_row, start_row + 1
    n_dates = len(dates)
    n_cols = 6 + n_dates * 2

    # Column widths (extend for extra dates).
    for letter, width in _COL_WIDTHS.items():
        ws.column_dimensions[letter].width = width
    for di in range(1, n_dates):
        g = get_column_letter(7 + di * 2)
        h = get_column_letter(8 + di * 2)
        ws.column_dimensions[g].width = _COL_WIDTHS["G"]
        ws.column_dimensions[h].width = _COL_WIDTHS["H"]

    ws.row_dimensions[r1].height = _ROW_HEIGHT
    ws.row_dimensions[r2].height = _ROW_HEIGHT

    # --- Values ---
    ws.cell(r1, 1, "注文No.")
    ws.cell(r1, 2, "特価")
    ws.cell(r1, 3, "商品名")
    ws.cell(r1, 4, "納品日")
    for di, date_label in enumerate(dates):
        ws.cell(r1, 7 + di * 2, date_label or "")

    ws.cell(r2, 4, "規格容量")
    ws.cell(r2, 5, "納入価格")
    ws.cell(r2, 6, "入数")
    for di in range(n_dates):
        ws.cell(r2, 7 + di * 2, "C／P")
        ws.cell(r2, 8 + di * 2, "総数")

    # --- Merges ---
    ws.merge_cells(start_row=r1, start_column=1, end_row=r2, end_column=1)  # 注文No.
    ws.merge_cells(start_row=r1, start_column=2, end_row=r2, end_column=2)  # 特価
    ws.merge_cells(start_row=r1, start_column=3, end_row=r2, end_column=3)  # 商品名
    ws.merge_cells(start_row=r1, start_column=4, end_row=r1, end_column=6)  # 納品日
    for di in range(n_dates):
        c0 = 7 + di * 2
        ws.merge_cells(start_row=r1, start_column=c0, end_row=r1, end_column=c0 + 1)

    # --- Fonts / alignment ---
    for ri in (r1, r2):
        for ci in range(1, n_cols + 1):
            cell = ws.cell(ri, ci)
            cell.font = _font()
            cell.alignment = _CENTER

    # --- Borders (match printed form: thin outer / dashed inner) ---
    # Row 1 (upper)
    ws.cell(r1, 1).border = _border(left=_THIN, right=_DASHED, top=_THIN, bottom=None)
    ws.cell(r1, 2).border = _border(left=_DASHED, right=_DASHED, top=_THIN, bottom=None)
    ws.cell(r1, 3).border = _border(left=_DASHED, right=_DASHED, top=_THIN, bottom=None)
    # 納品日 merge D-F
    ws.cell(r1, 4).border = _border(left=_DASHED, right=_THIN, top=_THIN, bottom=_DASHED)
    ws.cell(r1, 5).border = _border(left=None, right=None, top=_THIN, bottom=_DASHED)
    ws.cell(r1, 6).border = _border(left=None, right=_THIN, top=_THIN, bottom=_DASHED)
    for di in range(n_dates):
        c0 = 7 + di * 2
        left = _THIN
        right = _THIN if di == n_dates - 1 else _DASHED
        ws.cell(r1, c0).border = _border(left=left, right=_DASHED, top=_THIN, bottom=_DASHED)
        ws.cell(r1, c0 + 1).border = _border(left=None, right=right, top=_THIN, bottom=_DASHED)

    # Row 2 (lower) — left cols inherit vertical merge; still set bottom/side
    ws.cell(r2, 1).border = _border(left=_THIN, right=_DASHED, top=None, bottom=_THIN)
    ws.cell(r2, 2).border = _border(left=_DASHED, right=_DASHED, top=None, bottom=_THIN)
    ws.cell(r2, 3).border = _border(left=_DASHED, right=_DASHED, top=None, bottom=_THIN)
    ws.cell(r2, 4).border = _border(left=_DASHED, right=_DASHED, top=_DASHED, bottom=_THIN)
    ws.cell(r2, 5).border = _border(left=_DASHED, right=_DASHED, top=_DASHED, bottom=_THIN)
    ws.cell(r2, 6).border = _border(left=_DASHED, right=_THIN, top=_DASHED, bottom=_THIN)
    for di in range(n_dates):
        c0 = 7 + di * 2
        right = _THIN if di == n_dates - 1 else _DASHED
        ws.cell(r2, c0).border = _border(left=_THIN, right=_DASHED, top=_DASHED, bottom=_THIN)
        ws.cell(r2, c0 + 1).border = _border(left=_DASHED, right=right, top=_DASHED, bottom=_THIN)

    return start_row + 2


def write_nanohana_workbook(body_rows: list, dates: Optional[list] = None):
    """Build a workbook with one 発注書 sheet using the printed header design.

    body_rows: list of [注文No, 特価, 商品名, 規格容量, 納入価格, 入数, C／P, 総数, ...]
    dates: labels for each date band (e.g. ['11 / 4 (水)'])
    """
    import openpyxl

    dates = list(dates or [])
    if not dates:
        # Infer band count from first body row.
        n_bands = max(1, (len(body_rows[0]) - 6) // 2) if body_rows else 1
        dates = [""] * n_bands

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "発注書"

    data_start = write_nanohana_header(ws, dates, start_row=1)
    n_cols = 6 + len(dates) * 2

    for offset, row in enumerate(body_rows):
        ri = data_start + offset
        ws.row_dimensions[ri].height = _ROW_HEIGHT
        cells = list(row) + [""] * max(0, n_cols - len(row))
        for ci in range(n_cols):
            cell = ws.cell(ri, ci + 1, cells[ci] if ci < len(cells) else "")
            cell.font = _font()
            cell.alignment = _CENTER
            # Data borders: thin outer, dashed inner (simplified).
            left = _THIN if ci == 0 else _DASHED
            right = _THIN if ci == n_cols - 1 else _DASHED
            cell.border = _border(left=left, right=right, top=_DASHED, bottom=_DASHED)

    # Bottom edge solid.
    last = data_start + len(body_rows) - 1
    if body_rows:
        for ci in range(1, n_cols + 1):
            b = ws.cell(last, ci).border
            ws.cell(last, ci).border = _border(
                left=b.left, right=b.right, top=b.top, bottom=_THIN
            )

    return wb
