"""グリーンワルド様 order sheet: dynamic columns, blank ケース数/価格 kept."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng
from backend import database as db


def _box(text, x, y, w=70, h=16):
    return {
        "text": text,
        "confidence": 0.9,
        "bbox": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def _sample_lines():
    """Word boxes mirrored from グリーンワルド様.pdf (scaled layout)."""
    return [
        _box("発注書", 207, 56, 35),
        _box("発注日", 310, 80, 20),
        _box("2026年10月8日", 340, 80, 40),
        _box("店着予定日", 88, 104, 40),
        _box("2026年10月11日", 166, 104, 60),
        _box("商品名", 99, 184, 20),
        _box("規格", 263, 184, 15),
        _box("入数", 287, 184, 15),
        _box("ケース数", 307, 184, 20),
        _box("価格（ＣＳ）", 341, 184, 35),
        _box("合計", 390, 184, 15),
        _box("有機サニーレタス（長野県産）", 73, 192, 70),
        _box("10", 289, 192, 10),
        _box("有機レタス（長野産）", 82, 208, 55),
        _box("12入", 286, 208, 15),
        _box("有機ベビーリーフ（ミックス）（千葉県産）", 71, 216, 75),
        _box("40ｇ", 263, 216, 15),
        _box("10入", 286, 216, 15),
        _box("有機カリーノケール（長野県産）", 71, 352, 75),
        _box("10入", 286, 352, 15),
        _box("2", 315, 352, 8),
        _box("合計（税別）", 90, 504, 35),
        _box("計", 104, 528, 10),
        _box("2", 315, 528, 8),
    ]


def test_greenwald_columns_follow_printed_sheet():
    sheet = eng._extract_greenwald_rows(
        _sample_lines(),
        fused_text="発注書\n発注日 2026年10月8日\n店着予定日 2026年10月11日\n",
    )
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers == ["発注日", "商品名", "規格", "入数", "ケース数", "価格（CS）", "合計"]
    body = sheet["rows"][1:]
    by_name = {r[1]: r for r in body}
    assert "有機サニーレタス（長野県産）" in by_name
    sunny = by_name["有機サニーレタス（長野県産）"]
    assert sunny[0] == "2026年10月8日"
    assert sunny[2] == ""  # 規格 blank
    assert sunny[3] == "10"
    assert sunny[4] == ""  # ケース数 blank
    baby = by_name["有機ベビーリーフ（ミックス）（千葉県産）"]
    assert baby[2] == "40g" or baby[2] == "40ｇ"
    assert baby[3] == "10入"
    kale = by_name["有機カリーノケール（長野県産）"]
    assert kale[3] == "10入"
    assert kale[4] == "2"
    # Footer rows must not become products.
    assert all("合計" not in r[1] and r[1] != "計" for r in body)
    assert len(body) == 4
    # 発注日 must be present on every product row — never skipped.
    assert all(r[0] == "2026年10月8日" for r in body)
    print("test_greenwald_columns_follow_printed_sheet: PASSED")


def test_greenwald_order_date_from_split_lines_and_boxes():
    """Letterhead often OCRs 発注日 and the date onto separate lines/boxes."""
    lines = _sample_lines()
    sheet = eng._extract_greenwald_rows(
        lines,
        fused_text="発注書\n発注日\n2026年10月8日\n店着予定日\n2026年10月11日\n",
    )
    assert sheet is not None
    body = sheet["rows"][1:]
    assert body
    assert all(r[0] == "2026年10月8日" for r in body)

    # Text without inline date — recover from boxes beside 発注日 label.
    sheet2 = eng._extract_greenwald_rows(lines, fused_text="発注書\n商品名 規格 入数\n")
    assert sheet2 is not None
    assert all(r[0] == "2026年10月8日" for r in sheet2["rows"][1:])
    print("test_greenwald_order_date_from_split_lines_and_boxes: PASSED")


def test_greenwald_not_applied_to_other_clients():
    output = {
        "fused_text": "グリーンワルド様 発注書 商品名 規格 入数 ケース数",
        "paddle": {"full_text": "商品名 規格", "lines": _sample_lines()},
        "custom_sheets": [],
    }
    eng._attach_greenwald_sheet(output, {"code": "worlddelica", "name_ja": "ワールドデリカ"})
    assert "greenwald_extracted_rows" not in output
    eng._attach_greenwald_sheet(output, {"code": "greenwald", "name_ja": "グリーンワルド様"})
    assert output.get("greenwald_extracted_rows")
    assert any(s.get("name") == "グリーンワルド OCR" for s in output.get("custom_sheets") or [])
    print("test_greenwald_not_applied_to_other_clients: PASSED")


def test_greenwald_rows_override_generic_alignment():
    output = {
        "fused_text": "発注日 2026年10月8日 グリーンワルド",
        "paddle": {"full_text": "発注日 2026年10月8日", "lines": _sample_lines()},
        "custom_sheets": [],
    }
    eng._attach_greenwald_sheet(output, {"code": "greenwald", "name_ja": "グリーンワルド様"})
    result = {
        "greenwald_extracted_rows": output["greenwald_extracted_rows"],
        "paddle": output["paddle"],
        "tables": [{"data": [["商品名", "入数"], ["有機サニーレタス（長野県産）", "10"]]}],
        "fused_text": output["fused_text"],
        "custom_sheets": output["custom_sheets"],
    }
    client = {
        "id": 99,
        "code": "greenwald",
        "name_ja": "グリーンワルド様",
        "name_en": "Greenwald",
        "header_row": 1,
        "heading_columns": "発注日, 商品名, 規格, 入数, ケース数, 価格（CS）, 合計",
        "skip_patterns": "",
        "keywords": "グリーンワルド",
    }
    out = db.apply_client_ocr_formatting(result, client, matched_mode="manual")
    rows = out["paddle_extracted_rows"]
    names = [r["商品名"] for r in rows]
    assert "有機カリーノケール（長野県産）" in names
    kale = next(r for r in rows if "カリーノケール" in r["商品名"])
    assert kale["ケース数"] == "2"
    assert kale["発注日"] == "2026年10月8日"
    print("test_greenwald_rows_override_generic_alignment: PASSED")


def test_greenwald_isolated_from_worlddelica_router():
    output = {
        "fused_text": "グリーンワルド 商品名 規格 入数 ケース数 価格",
        "paddle": {"full_text": "", "lines": _sample_lines()},
        "custom_sheets": [],
    }
    eng._attach_client_specific_sheets(output, {"code": "worlddelica", "name_ja": "ワールドデリカ"})
    assert "greenwald_extracted_rows" not in output
    eng._attach_client_specific_sheets(output, {"code": "greenwald", "name_ja": "グリーンワルド様"})
    assert "greenwald_extracted_rows" in output
    print("test_greenwald_isolated_from_worlddelica_router: PASSED")


if __name__ == "__main__":
    test_greenwald_columns_follow_printed_sheet()
    test_greenwald_order_date_from_split_lines_and_boxes()
    test_greenwald_not_applied_to_other_clients()
    test_greenwald_rows_override_generic_alignment()
    test_greenwald_isolated_from_worlddelica_router()
    print("ALL GREENWALD TESTS PASSED")
