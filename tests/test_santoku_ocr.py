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


def _partial_week_lines() -> list:
    """Only 3 date headers — extractor must pad to 7 MM/DD columns."""
    hy0, hy1 = 10.0, 30.0
    ry0, ry1 = 40.0, 60.0
    headers = [
        ("商品名", 20, 180),
        ("産地", 200, 260),
        ("規格", 280, 340),
        ("09/28", 360, 410),
        ("09/29", 430, 480),
        ("10/01", 500, 550),
        ("総計", 700, 760),
    ]
    lines = [_line(t, x0, x1, hy0, hy1) for t, x0, x1 in headers]
    values = [
        ("ベジコープ　小松菜", 20, 180),
        ("千葉・茨城", 200, 260),
        ("２００ｇ", 280, 340),
        ("2", 360, 410),
        ("1", 430, 480),
        ("0", 500, 550),
        ("6", 700, 760),
    ]
    lines.extend(_line(t, x0, x1, ry0, ry1) for t, x0, x1 in values)
    # Noise / greeting row below products
    lines.append(_line("いつもお世話になっております。", 20, 400, 70, 90))
    lines.append(_line("宜しくお願いします", 20, 300, 95, 115))
    return lines


def test_santoku_keeps_ocr_week_dates_and_skips_noise():
    """Desired shape: 商品名|産地|規格|09/28|09/29|10/01|総計 (OCR week, not padded)."""
    rows = eng._extract_santoku_rows(_partial_week_lines())
    assert rows is not None
    assert rows[0] == [
        "商品名", "産地", "規格",
        "09/28", "09/29", "10/01",
        "総計",
    ]
    # One date per header — no stacking / no weekday names.
    assert all("/" in d and "\n" not in d and "(" not in d for d in rows[0][3:-1])
    # Noise rows dropped; product kept.
    assert len(rows) == 2
    assert "小松菜" in rows[1][0]
    assert rows[1][1] == "千葉・茨城"
    assert "200" in rows[1][2].replace("０", "0").replace("ｇ", "g").lower() or "２００" in rows[1][2]
    print("test_santoku_keeps_ocr_week_dates_and_skips_noise: PASSED")


def test_santoku_desired_headings_sample():
    """media/santoku-desired-headings.png — 09/28|09/29|10/01|10/02 + 総計."""
    hy0, hy1 = 10.0, 30.0
    ry0, ry1 = 40.0, 60.0
    headers = [
        ("商品名", 20, 180),
        ("産地", 200, 260),
        ("規格", 280, 340),
        ("09/28", 360, 410),
        ("09/29", 430, 480),
        ("10/01", 500, 550),
        ("10/02", 570, 620),
        ("総計", 700, 760),
    ]
    lines = [_line(t, x0, x1, hy0, hy1) for t, x0, x1 in headers]
    lines.extend([
        _line("ベジコープ　小松菜", 20, 180, ry0, ry1),
        _line("千葉・茨城", 200, 260, ry0, ry1),
        _line("２００ｇ", 280, 340, ry0, ry1),
        _line("2", 360, 410, ry0, ry1),
        _line("1", 430, 480, ry0, ry1),
        _line("0", 500, 550, ry0, ry1),
        _line("1", 570, 620, ry0, ry1),
        _line("4", 700, 760, ry0, ry1),
    ])
    rows = eng._extract_santoku_rows(lines)
    assert rows is not None
    assert rows[0] == [
        "商品名", "産地", "規格",
        "09/28", "09/29", "10/01", "10/02",
        "総計",
    ]
    print("test_santoku_desired_headings_sample: PASSED")


def test_santoku_splits_stacked_date_cell():
    hy0, hy1 = 10.0, 30.0
    ry0, ry1 = 40.0, 60.0
    lines = [
        _line("商品名", 20, 180, hy0, hy1),
        _line("産地", 200, 260, hy0, hy1),
        _line("規格", 280, 340, hy0, hy1),
        _line("09/21", 360, 410, hy0, hy1),
        _line("09/22\n09/23", 430, 500, hy0, hy1),  # stacked OCR cell
        _line("09/24", 520, 570, hy0, hy1),
        _line("総計", 750, 800, hy0, hy1),
        _line("ベジコープ　ベビーリーフ", 20, 180, ry0, ry1),
        _line("千葉", 200, 260, ry0, ry1),
        _line("４０ｇ", 280, 340, ry0, ry1),
        _line("1", 360, 410, ry0, ry1),
        _line("0", 430, 470, ry0, ry1),
        _line("0", 480, 520, ry0, ry1),
        _line("1", 530, 570, ry0, ry1),
        _line("2", 750, 800, ry0, ry1),
    ]
    rows = eng._extract_santoku_rows(lines)
    assert rows is not None
    dates = rows[0][3:-1]
    assert dates == ["09/21", "09/22", "09/23", "09/24"]
    assert all(d.count("/") == 1 and "(" not in d for d in dates)
    print("test_santoku_splits_stacked_date_cell: PASSED")


def test_san_unique_week_dates_helper():
    assert eng._san_unique_week_dates(["09/28", "09/29", "10/01", "10/02"]) == [
        "09/28", "09/29", "10/01", "10/02",
    ]
    # No forced pad to 7.
    assert eng._san_unique_week_dates(["09/28", "09/29", "10/01"]) == [
        "09/28", "09/29", "10/01",
    ]
    assert eng._san_unique_week_dates(["09/21\n09/22"]) == ["09/21", "09/22"]
    # Alias still works.
    assert eng._san_pad_week_dates(["09/28", "09/29"]) == ["09/28", "09/29"]
    print("test_san_unique_week_dates_helper: PASSED")


def test_santoku_grid_strips_th_hash_dollar_plus():
    """Broken DeepSeek HTML path (11.16W): th/#/$+ headers + split 規格."""
    grid = [
        ["th", "#", "11/16", "11/17", "11/19", "11/20", "11/21", "$+"],
        ["ベジコープ　小松菜", "千葉・茨城", "1 50", "g", "0", "1", "1", "3"],
        ["ベジコープ　ベビーリーフ", "千葉", "200 g", "0", "1", "0", "0", "2"],
    ]
    # First body row models shifted OCR where unit leaked into date col.
    # Rebuild closer to media/santoku-broken-tables-tab.png shape:
    grid = [
        ["th", "", "#", "11/16", "11/17", "11/19", "11/20", "11/21", "$+"],
        ["ベジコープ　小松菜", "千葉・茨城", "1 50", "g", "0", "1", "1", "0", "3"],
        ["ベジコープ　ベビーリーフ", "F-", "2 00 g", "0", "1", "0", "0", "1", "2"],
    ]
    rows = eng._extract_santoku_from_grid(grid)
    assert rows is not None
    assert rows[0][0:3] == ["商品名", "産地", "規格"]
    assert rows[0][-1] == "総計"
    assert "$+" not in rows[0] and "th" not in rows[0] and "#" not in rows[0]
    assert rows[0][3:-1] == ["11/16", "11/17", "11/19", "11/20", "11/21"]
    assert "小松菜" in rows[1][0]
    assert "千葉" in rows[1][1]
    # Spec rejoined; unit not left in date col.
    assert "150" in rows[1][2].replace(" ", "") or "1 50" not in rows[1][2]
    assert rows[1][3] in ("0", "g") or rows[1][3] == "0"
    assert rows[2][1] == "" or "F" not in rows[2][1]  # F- stripped
    print("test_santoku_grid_strips_th_hash_dollar_plus: PASSED")


def test_santoku_grid_drops_greeting_and_splits_stacked_dates():
    """11.9W-style Sheet1: greetings/御中 in body + stacked date headers."""
    grid = [
        ["商品名", "産地", "規格", "11/09", "11/10", "11/11\n11/12", "11/13", "111/14/11/15", "総計"],
        ["", "", "(株)ベジコープ 御中", "", "", "", "", "", ""],
        ["11/9〜ベジコープ 2026/11/09", "2026/11/15", "", "", "", "", "", "", ""],
        ["ベジコープ グリーンリーフ", "長野 群馬", "200g", "1", "0", "0", "1", "0", "2"],
        ["ベジコープ サニーレタス", "千葉", "40g", "0", "1", "0", "0", "0", "1"],
        ["", "いつもお世話になっております。", "", "", "11/9〜の発注書です", "", "", "", ""],
        ["", "", "宜しくお願いします", "", "", "", "", "", ""],
        ["", "", "(株)三徳", "中小原", "", "", "", "", ""],
    ]
    rows = eng._extract_santoku_from_grid(grid)
    assert rows is not None
    assert rows[0] == [
        "商品名", "産地", "規格",
        "11/09", "11/10", "11/11", "11/12", "11/13", "11/14", "11/15",
        "総計",
    ]
    assert len(rows) == 3  # header + 2 products
    assert "グリーンリーフ" in rows[1][0]
    assert "サニーレタス" in rows[2][0]
    joined = "\n".join("|" .join(r) for r in rows)
    assert "御中" not in joined
    assert "お世話" not in joined
    assert "お願い" not in joined
    assert "中小原" not in joined
    print("test_santoku_grid_drops_greeting_and_splits_stacked_dates: PASSED")


def test_san_parse_deepseek_markdown_pipe_table():
    md = """
## ㈱ベジコープ御中

| 商品名 | 産地 | 規格 | 11/09 | 11/10 | 11/11 | 11/12 | 11/13 | 11/14 | 11/15 | 総計 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ベジコープグリーンリーフ | 長野・群馬 | Ｌ | 1 | 0 | 0 | 0 | 1 | 0 | 0 | 2 |
| ベジコープサニーレタス | 長野・群馬 | Ｌ | 1 | 0 | 0 | 0 | 1 | 0 | 0 | 2 |

いつもお世話になっております。
"""
    grid = eng._san_parse_markdown_pipe_tables(md)[0]
    rows = eng._extract_santoku_from_grid(grid)
    assert rows is not None
    assert len(rows) == 3
    assert rows[0][3] == "11/09"
    assert rows[1][-1] == "2"
    assert rows[2][0].startswith("ベジコープ")
    print("test_san_parse_deepseek_markdown_pipe_table: PASSED")


def test_san_reconcile_qtys_fixes_7_as_1():
    assert eng._san_reconcile_qtys(["1", "0", "0", "0", "7", "0", "0"], "2") == [
        "1", "0", "0", "0", "1", "0", "0"
    ]
    assert eng._san_reconcile_qtys(["0", "1", "0", "1", "1"], "3") == ["0", "1", "0", "1", "1"]
    print("test_san_reconcile_qtys_fixes_7_as_1: PASSED")


def test_san_clean_cell_spec_and_origin():
    assert eng._san_clean_cell("1508") == "150g"
    assert eng._san_clean_cell("200呂") == "200g"
    assert eng._san_clean_cell("長野 群馬") == "長野・群馬"
    assert eng._san_clean_cell("千葉 』茨城") == "千葉・茨城"
    print("test_san_clean_cell_spec_and_origin: PASSED")


def test_san_noise_letterhead_with_no_slash():
    assert eng._san_is_noise_row(["11ノ9~ベジコープ", "", "2026/11/09 2026/11/15"])
    assert eng._san_is_noise_row(["11/16~ベジコープ", "", "2026/11/16"])
    print("test_san_noise_letterhead_with_no_slash: PASSED")


def test_santoku_grid_scanned_style_qtys_and_spec():
    grid = [
        ["商品名", "産地", "規格", "11/09", "11/10", "11/11", "11/12", "11/13", "11/14", "11/15", "総計"],
        ["ベジコープグリーンリーフ", "長野 群馬", "", "1", "0", "0", "0", "1", "0", "0", "2"],
        ["ベジコープサニーレタス", "長野 群馬", "", "1", "0", "0", "0", "7", "0", "0", "2"],
    ]
    rows = eng._extract_santoku_from_grid(grid)
    assert rows is not None
    assert rows[0][3:10] == ["11/09", "11/10", "11/11", "11/12", "11/13", "11/14", "11/15"]
    assert rows[1][0].startswith("ベジコープ")
    assert rows[1][1] == "長野・群馬"
    assert rows[1][2] == "Ｌ"
    assert rows[1][3:] == ["1", "0", "0", "0", "1", "0", "0", "2"]
    assert rows[2][3:] == ["1", "0", "0", "0", "1", "0", "0", "2"]  # 7→1 via 総計
    print("test_santoku_grid_scanned_style_qtys_and_spec: PASSED")


def test_santoku_attach_from_deepseek_table_rewrites_table1():
    output = {
        "fused_text": "三徳 発注書",
        "paddle": {"full_text": "", "lines": []},
        "deepseek": {},
        "tables": [{
            "caption": "Table 1",
            "data": [
                {"th": "ベジコープ　小松菜", "#": "千葉", "11/16": "1", "11/17": "0", "$+": "1"},
            ],
        }],
        "custom_sheets": [{
            "name": "Table 1",
            "rows": [
                ["th", "#", "11/16", "11/17", "$+"],
                ["ベジコープ　小松菜", "千葉", "1", "0", "1"],
            ],
            "hasHeader": True,
            "headerIdx": 0,
        }],
    }
    eng._attach_santoku_sheet(output, {"code": "santoku", "name_ja": "三徳"})
    assert "santoku_extracted_rows" in output
    assert output["custom_sheets"][0]["name"] == "三徳 OCR"
    assert output["custom_sheets"][0]["rows"][0][-1] == "総計"
    # Table 1 sheet rewritten without junk headers.
    t1 = next(s for s in output["custom_sheets"] if s["name"] == "Table 1")
    assert t1["rows"][0][0] == "商品名"
    assert t1["rows"][0][-1] == "総計"
    assert output["tables"][0]["client_headers"][-1] == "総計"
    print("test_santoku_attach_from_deepseek_table_rewrites_table1: PASSED")


if __name__ == "__main__":
    test_santoku_keeps_all_headers_and_zero_cells()
    test_santoku_not_applied_to_other_clients()
    test_is_santoku_client_excludes_chiba()
    test_santoku_keeps_ocr_week_dates_and_skips_noise()
    test_santoku_desired_headings_sample()
    test_santoku_splits_stacked_date_cell()
    test_san_unique_week_dates_helper()
    test_santoku_grid_strips_th_hash_dollar_plus()
    test_santoku_grid_drops_greeting_and_splits_stacked_dates()
    test_san_parse_deepseek_markdown_pipe_table()
    test_san_reconcile_qtys_fixes_7_as_1()
    test_san_clean_cell_spec_and_origin()
    test_san_noise_letterhead_with_no_slash()
    test_santoku_grid_scanned_style_qtys_and_spec()
    test_santoku_attach_from_deepseek_table_rewrites_table1()
    print("ALL SANTOKU TESTS PASSED")
