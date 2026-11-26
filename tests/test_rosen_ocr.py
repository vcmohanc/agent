"""ローゼン OCR: 商品コード|商品名|規格|数量|単価|dates — JAN split; skip 特売/金額."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng
from backend import client_ocr


def _line(text: str, x0: float, x1: float, y0: float, y1: float) -> dict:
    return {
        "text": text,
        "confidence": 1.0,
        "bbox": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]],
    }


def _sample_lines() -> list:
    """Synthetic layout matching rosen-original-sample-2.png."""
    hy0, hy1 = 10.0, 32.0
    headers = [
        ("商品コード", 20, 90),
        ("商品名", 100, 160),
        ("特売", 230, 270),
        ("入り数", 300, 360),
        ("原価", 380, 430),
        ("総数", 450, 500),
        ("11/5（木）", 530, 590),
        ("11/6（金）", 610, 670),
        ("11/7（土）", 690, 750),
        ("11/8（日）", 770, 830),
        ("11/9（月）", 850, 910),
        ("11/10（火）", 930, 1000),
        ("11/11（水）", 1020, 1090),
    ]
    lines = [_line(t, a, b, hy0, hy1) for t, a, b in headers]

    # Row 1
    lines.append(_line("4922396000128", 20, 140, 45, 58))
    lines.append(_line("千葉", 150, 190, 45, 58))
    lines.append(_line("特別栽培ベビーリーフ40gパック 週間値決め", 20, 250, 60, 76))
    lines.append(_line("1パック", 300, 360, 50, 70))
    lines.append(_line("170.00", 380, 430, 50, 70))
    lines.append(_line("6", 450, 500, 50, 70))
    lines.append(_line("4", 530, 590, 50, 70))
    lines.append(_line("2", 690, 750, 50, 70))

    # Row 2
    lines.append(_line("4922396001705", 20, 140, 95, 108))
    lines.append(_line("千葉", 150, 190, 95, 108))
    lines.append(_line("特別栽培みず菜 週間値決め", 20, 250, 110, 125))
    lines.append(_line("1パック", 300, 360, 100, 120))
    lines.append(_line("170.00", 380, 430, 100, 120))
    lines.append(_line("2", 450, 500, 100, 120))
    lines.append(_line("2", 530, 590, 100, 120))
    return lines


def test_rosen_profile_is_isolated():
    assert client_ocr.profile_for_code("rosen") == "rosen"
    assert client_ocr.profile_for_code("greenwald") == "generic"
    assert client_ocr.profile_for_code("santoku") == "santoku"
    assert eng._is_rosen_client({"code": "rosen"})
    assert not eng._is_rosen_client({"code": "santoku"})
    assert not eng._is_rosen_client({"code": "haibukiya"})
    print("test_rosen_profile_is_isolated: PASSED")


def test_rosen_splits_jan_and_maps_columns():
    rows = eng._extract_rosen_rows(_sample_lines())
    assert rows is not None
    hdr = rows[0]
    assert hdr[:5] == ["商品コード", "商品名", "規格", "数量", "単価"]
    assert "金額" not in hdr
    assert "特売" not in hdr
    assert "11/5（木）" in hdr
    assert "11/11（水）" in hdr
    assert len(rows) >= 3

    r1 = rows[1]
    assert r1[0] == "4922396000128"
    assert "ベビーリーフ" in r1[1]
    assert "千葉" in r1[1]
    assert r1[0] not in r1[1]  # digits-only code, not jammed into name
    assert r1[2] == "1パック"  # 規格
    assert r1[3] == "6"  # 数量 ← 総数
    assert r1[4] == "170.00"  # 単価 ← 原価
    i5 = hdr.index("11/5（木）")
    i6 = hdr.index("11/6（金）")
    i7 = hdr.index("11/7（土）")
    assert r1[i5] == "4"
    assert r1[i6] == ""
    assert r1[i7] == "2"
    assert len(r1) == len(hdr)
    print("test_rosen_splits_jan_and_maps_columns: PASSED")


def test_rosen_not_applied_to_other_clients():
    output = {
        "fused_text": "ローゼン 入り数 原価",
        "paddle": {"full_text": "", "lines": _sample_lines()},
        "custom_sheets": [],
    }
    eng._attach_rosen_sheet(output, {"code": "santoku", "name_ja": "三徳"})
    assert "rosen_extracted_rows" not in output
    eng._attach_rosen_sheet(output, {"code": "greenwald", "name_ja": "グリーンワルド"})
    assert "rosen_extracted_rows" not in output
    eng._attach_rosen_sheet(output, {"code": "rosen", "name_ja": "ローゼン"})
    assert "rosen_extracted_rows" in output
    assert output["custom_sheets"][0]["name"] == "ローゼン OCR"
    row0 = output["rosen_extracted_rows"][0]
    assert row0["商品コード"] == "4922396000128"
    assert row0["規格"] == "1パック"
    assert row0["単価"] == "170.00"
    assert row0["数量"] == "6"
    print("test_rosen_not_applied_to_other_clients: PASSED")


def test_router_rosen_does_not_trigger_others():
    out = {
        "fused_text": "ローゼン 灰吹屋 三徳 ワルドデリカ",
        "paddle": {"full_text": "", "lines": []},
        "custom_sheets": [],
    }
    eng._attach_client_specific_sheets(out, {"code": "rosen", "name_ja": "ローゼン"})
    assert "haibukiya_extracted_rows" not in out
    assert "santoku_extracted_rows" not in out
    assert "wald_extracted_rows" not in out
    print("test_router_rosen_does_not_trigger_others: PASSED")


def test_rosen_split_helper():
    code, name = eng._rosen_split_code_name(
        "4922396000128 特別栽培ベビーリーフ40gパック 週間値決め 千葉"
    )
    assert code == "4922396000128"
    assert "ベビーリーフ" in name
    assert "千葉" in name
    assert "4922396000128" not in name
    print("test_rosen_split_helper: PASSED")


if __name__ == "__main__":
    test_rosen_profile_is_isolated()
    test_rosen_splits_jan_and_maps_columns()
    test_rosen_not_applied_to_other_clients()
    test_router_rosen_does_not_trigger_others()
    test_rosen_split_helper()
    print("ALL ROSEN TESTS PASSED")
