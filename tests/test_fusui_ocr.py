"""風水プロジェクト order fax: dates + product code, name, spec, qty, price, amount."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng


def _box(text, x, y, w=70, h=16):
    return {
        "text": text,
        "confidence": 0.9,
        "bbox": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def test_fusui_row_uses_printed_columns():
    lines = [
        _box("尭注日：2026年10月29日", 900, 120, 260),
        _box("神品指定日時", 80, 360, 140),
        _box("2026年11月1日(日)", 80, 390, 180),
        _box("商品ニート", 113, 420, 110),
        _box("Ｅ/八入雌", 974, 416, 70),
        _box("1029510171", 96, 465, 130),
        _box("竹機青じモ", 263, 462, 120),
        _box("10Ｐ", 386, 464, 50),
        _box("京機韶証（広島児上華蘭店", 465, 461, 310),
        _box("100", 1139, 458, 46),
        _box("25", 1284, 459, 36),
        _box("12,500", 1387, 458, 80),
        _box("12765", 84, 240, 70),
        _box("TEL:03-6808-0900", 81, 335, 200),
    ]
    fused = "尭注日：2026年10月29日\n神品指定日時\n2026年11月1日(日)\n"
    sheet = eng._extract_fusui_rows(lines, fused_text=fused)
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers == [
        "発注日",
        "商品コード",
        "商品名",
        "規格数量",
        "C/S入数",
        "数量",
        "単価",
        "金額",
    ]
    assert "納品指定日" not in headers
    assert len(sheet["rows"]) == 2
    row = dict(zip(headers, sheet["rows"][1]))
    assert row["発注日"] == "2026年10月29日"
    assert row["商品コード"] == "1029510171"
    assert "青じ" in row["商品名"] or "竹機" in row["商品名"]
    assert "広島" in row["商品名"]
    assert "10" in row["規格数量"]
    assert row["C/S入数"] == ""
    assert row["数量"] == "100"
    assert row["単価"] == "25"
    assert row["金額"] == "12,500"
    print("test_fusui_row_uses_printed_columns: PASSED")


def test_fusui_price_beside_amount_is_not_quantity():
    """11.05 has no 数量. 125 sits next to 金額, and the spec column repeats 10枚P."""
    lines = [
        _box("1029510171", 111, 489, 133),
        _box("有機青じモ", 278, 489, 121),
        _box("10枚F", 406, 489, 67),
        _box("行機認証(広島", 485, 489, 160),
        _box("県", 645, 489, 27),
        _box("出来商店", 676, 490, 102),
        _box("10枚ド", 837, 489, 52),
        _box("125", 1263, 490, 41),
        _box("7,500", 1386, 490, 61),
    ]
    sheet = eng._extract_fusui_rows(lines)
    row = dict(zip(sheet["rows"][0], sheet["rows"][1]))
    assert row["商品コード"] == "1029510171"
    assert "出来商店" in row["商品名"]
    assert "10枚ド" not in row["商品名"]
    assert row["規格数量"] == "10枚ド"
    assert row["数量"] == ""
    assert row["単価"] == "125"
    assert row["金額"] == "7,500"
    print("test_fusui_price_beside_amount_is_not_quantity: PASSED")


def test_fusui_not_applied_to_other_clients():
    output = {
        "fused_text": "風水プロジェクト",
        "paddle": {"full_text": "", "lines": []},
        "custom_sheets": [],
    }
    eng._attach_fusui_sheet(output, {"code": "haibukiya", "name_ja": "灰吹屋"})
    assert "fusui_extracted_rows" not in output
    eng._attach_client_specific_sheets(output, {"code": "worlddelica"})
    assert "fusui_extracted_rows" not in output
    print("test_fusui_not_applied_to_other_clients: PASSED")


def test_fusui_order_date_never_skipped_for_delivery():
    """発注日 must win over nearby 納品指定日 letterhead dates."""
    fused = (
        "尭注日：2026年10月29日\n"
        "神品指定日時\n"
        "純品場所\n"
        "引取にて\n"
        "2026年11月1日(日)\n"
    )
    assert eng._fusui_order_date(fused) == "2026年10月29日"
    lines = [
        _box("尭注日：2026年10月29日", 900, 120, 260),
        _box("神品指定日時", 80, 360, 140),
        _box("2026年11月1日(日)", 80, 390, 180),
        _box("1029510171", 96, 465, 130),
        _box("有機青じモ", 263, 462, 120),
        _box("10Ｐ", 386, 464, 50),
        _box("100", 1139, 458, 46),
        _box("25", 1284, 459, 36),
        _box("12,500", 1387, 458, 80),
    ]
    sheet = eng._extract_fusui_rows(lines, fused_text=fused)
    row = dict(zip(sheet["rows"][0], sheet["rows"][1]))
    assert row["発注日"] == "2026年10月29日"
    assert "納品指定日" not in sheet["rows"][0]
    print("test_fusui_order_date_never_skipped_for_delivery: PASSED")


def test_fusui_hage_chumoku_label_from_csv_lines():
    """OCR '禿注目' + next-line date must fill 発注日 (never left empty)."""
    fused = (
        "禿注目\n"
        "2026年11月7日\n"
        "発往者\n"
        "納品指定日時\n"
        "納品期所\n"
        "2026年11月10日(火)\n"
    )
    assert eng._fusui_order_date(fused) == "2026年11月7日"
    fused2 = "死注日：2026年11月9日\n納品指定日時\n2026年11月12日(木)\n"
    assert eng._fusui_order_date(fused2) == "2026年11月9日"
    print("test_fusui_hage_chumoku_label_from_csv_lines: PASSED")


if __name__ == "__main__":
    test_fusui_row_uses_printed_columns()
    test_fusui_price_beside_amount_is_not_quantity()
    test_fusui_not_applied_to_other_clients()
    test_fusui_order_date_never_skipped_for_delivery()
    test_fusui_hage_chumoku_label_from_csv_lines()
    print("ALL FUSUI TESTS PASSED")
