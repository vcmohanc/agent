"""三徳 OCR: keep 商品名/産地/規格 + all date cols + 総計 (incl. 0 cells)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng


def _line(text: str, x0: float, x1: float, y0: float, y1: float) -> dict:
    return {
        "text": text,
        "confidence": 1.0,
        "bbox": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
    }


def _sample_lines() -> list:
    """Synthetic bbox layout matching santoku-original-sample-row.png."""
    hy0, hy1 = 10.0, 30.0
    ry0, ry1 = 40.0, 60.0
    # Fixed + 7 dates + 総計 centers roughly evenly spaced.
    headers = [
        ("商品名", 20, 180),
        ("産地", 200, 260),
        ("規格", 280, 340),
        ("11/02", 360, 410),
        ("11/03", 430, 480),
        ("11/04", 500, 550),
        ("11/05", 570, 620),
        ("11/06", 640, 690),
        ("11/07", 710, 760),
        ("11/08", 780, 830),
        ("総計", 850, 900),
    ]
    lines = [_line(t, x0, x1, hy0, hy1) for t, x0, x1 in headers]
    values = [
        ("ベジコープ　ベビーリーフ", 20, 180),
        ("千葉", 200, 260),
        ("４０ｇ", 280, 340),
        ("1", 360, 410),
        ("0", 430, 480),
        ("0", 500, 550),
        ("1", 570, 620),
        ("0", 640, 690),
        ("0", 710, 760),
        ("0", 780, 830),
        ("2", 850, 900),
    ]
    lines.extend(_line(t, x0, x1, ry0, ry1) for t, x0, x1 in values)
    return lines


def test_santoku_keeps_all_headers_and_zero_cells():
    rows = eng._extract_santoku_rows(_sample_lines())
    assert rows is not None
    assert rows[0] == [
        "商品名", "産地", "規格",
        "11/02", "11/03", "11/04", "11/05", "11/06", "11/07", "11/08",
        "総計",
    ]
    assert len(rows) == 2
    data = rows[1]
    assert data[0] == "ベジコープ　ベビーリーフ"
    assert data[1] == "千葉"
    assert data[2] == "４０ｇ"
    assert data[3:] == ["1", "0", "0", "1", "0", "0", "0", "2"]
    print("test_santoku_keeps_all_headers_and_zero_cells: PASSED")


def test_santoku_not_applied_to_other_clients():
    output = {
        "fused_text": "発注書",
        "paddle": {"full_text": "", "lines": _sample_lines()},
        "custom_sheets": [],
    }
    eng._attach_santoku_sheet(output, {"code": "haibukiya", "name_ja": "灰吹屋"})
    assert "santoku_extracted_rows" not in output
    eng._attach_santoku_sheet(output, {"code": "chiba santoku", "name_ja": "千葉_群馬週間発注書"})
    assert "santoku_extracted_rows" not in output
    eng._attach_santoku_sheet(output, {"code": "santoku", "name_ja": "三徳"})
    assert "santoku_extracted_rows" in output
    assert output["custom_sheets"][0]["name"] == "三徳 OCR"
    assert output["santoku_extracted_rows"][0]["総計"] == "2"
    assert output["santoku_extracted_rows"][0]["11/03"] == "0"
    print("test_santoku_not_applied_to_other_clients: PASSED")


def test_is_santoku_client_excludes_chiba():
    assert eng._is_santoku_client({"code": "santoku", "name_ja": "三徳"})
    assert not eng._is_santoku_client({"code": "chiba santoku", "name_ja": "千葉_群馬週間発注書"})
    assert not eng._is_santoku_client({"code": "haibukiya", "name_ja": "灰吹屋"})
    print("test_is_santoku_client_excludes_chiba: PASSED")


if __name__ == "__main__":
    test_santoku_keeps_all_headers_and_zero_cells()
    test_santoku_not_applied_to_other_clients()
    test_is_santoku_client_excludes_chiba()
    print("ALL SANTOKU TESTS PASSED")
