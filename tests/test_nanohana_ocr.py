"""なのはな Excel: printed 2-row heading (納品日 / date over C／P・総数)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng
from backend.nanohana_excel import write_nanohana_workbook

def _find_nanohana_xlsx():
    uploads = ROOT / "uploads"
    preferred = uploads / "e0c70f6c-07f0-424d-8251-7623233c8f3c.xlsx"
    if preferred.exists():
        return preferred
    # Any recently uploaded nanohana-like workbook.
    for p in sorted(uploads.glob("*.xlsx"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
            ws = wb.active
            blob = " ".join(
                str(c.value or "")
                for row in ws.iter_rows(min_row=1, max_row=20, max_col=10)
                for c in row
            )
            wb.close()
            if "なのはな" in blob or ("商品名" in blob and "規格容量" in blob and "総数" in blob):
                return p
        except Exception:
            continue
    return None


def test_nanohana_extract_from_upload():
    xlsx = _find_nanohana_xlsx()
    if not xlsx:
        print("test_nanohana_extract_from_upload: SKIPPED (no xlsx)")
        return
    out = eng._excel_process(str(xlsx), client_data={"id": 11, "code": "nanohana", "name_ja": "なのはな"})
    sheet = out["custom_sheets"][0]
    rows = sheet["rows"]
    upper, lower = rows[0], rows[1]
    assert upper[0] == "注文No."
    assert upper[1] == "特価"
    assert upper[2] == "商品名"
    assert upper[3] == "納品日"
    assert lower[3:6] == ["規格容量", "納入価格", "入数"]
    assert lower[6:8] == ["C／P", "総数"]
    assert upper[6]  # delivery date label present
    assert sheet["headerIdx"] == 1
    assert sheet.get("nanohana_layout") is True
    assert len(rows) > 2
    # First product row has name + qty under the date band.
    first = rows[2]
    assert first[0] and first[2]
    assert first[6] or first[7]
    print("test_nanohana_extract_from_upload: PASSED")


def test_nanohana_excel_header_design():
    """Exported xlsx must have merges matching the printed form."""
    body = [
        ["646", "", "有機じゃが芋", "600g", "230", "", "/ 10", "10"],
        ["648", "", "有機玉ねぎ", "600g", "230", "", "/ 30", "30"],
    ]
    wb = write_nanohana_workbook(body, dates=["11 / 4 (水)"])
    ws = wb.active
    merges = {str(m) for m in ws.merged_cells.ranges}
    assert "A1:A2" in merges  # 注文No.
    assert "B1:B2" in merges  # 特価
    assert "C1:C2" in merges  # 商品名
    assert "D1:F1" in merges  # 納品日
    assert "G1:H1" in merges  # date over C／P + 総数
    assert ws["A1"].value == "注文No."
    assert ws["B1"].value == "特価"
    assert ws["C1"].value == "商品名"
    assert ws["D1"].value == "納品日"
    assert ws["G1"].value == "11 / 4 (水)"
    assert ws["D2"].value == "規格容量"
    assert ws["E2"].value == "納入価格"
    assert ws["F2"].value == "入数"
    assert ws["G2"].value == "C／P"
    assert ws["H2"].value == "総数"
    assert ws["A1"].alignment.horizontal == "center"
    assert ws["A1"].font.name == "ＭＳ Ｐゴシック"
    assert ws["A3"].value == "646"
    assert ws["C3"].value == "有機じゃが芋"
    print("test_nanohana_excel_header_design: PASSED")


if __name__ == "__main__":
    test_nanohana_extract_from_upload()
    test_nanohana_excel_header_design()
    print("ALL NANOHANA TESTS PASSED")
