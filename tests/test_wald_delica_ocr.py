"""ワルドデリカ weekly sheet: merged dates and blank quantities stay in the OCR rows."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import database as db
from backend import ocr_engine as eng


def _box(text, x, y, w=140, h=16):
    return {
        "text": text,
        "confidence": 0.99,
        "bbox": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def _sample_output():
    """Layout matches the scanned weekly grid: date band, then product lines."""
    lines = [
        # Header labels are centered in each column. "商品名" is spaced across the wide column.
        _box("商", 250, 20, 24),
        _box("品", 330, 20, 24),
        _box("名", 410, 20, 24),
        _box("数量", 560, 20, 40),
        _box("単位", 660, 20, 40),
        _box("備考", 820, 20, 40),
        _box("10/18", 30, 60, 50),
        _box("日曜日", 30, 78, 60),
        # Product name is left-aligned, so it starts left of the centered header.
        _box("有機サニーレタス15入", 150, 100, 200),
        _box("2", 565, 100, 20),
        _box("箱", 665, 100, 30),
        _box("10月19日", 780, 100, 70),
        _box("デリカフーズ着", 870, 100, 110),
        _box("10/19", 30, 150, 50),
        _box("月曜日", 30, 168, 60),
        _box("群馬県産有機カリーノケール5入", 150, 190, 240),
        _box("20", 565, 190, 30),
        _box("箱", 665, 190, 30),
        _box("山武", 820, 190, 40),
        _box("群馬県産有機ステッキオ", 150, 220, 200),
        _box("50", 565, 220, 30),
        _box("パック", 665, 220, 50),
        _box("川崎DC", 820, 220, 70),
        _box("群馬県産有機カタローニャ", 150, 250, 200),
        _box("50", 565, 250, 30),
        _box("パック", 665, 250, 50),
        _box("川崎DC", 820, 250, 70),
        _box("箱", 665, 280, 30),
        _box("10/22", 30, 340, 50),
        _box("木曜日", 30, 358, 60),
        # "10入" sits near the quantity column but belongs to the product name.
        _box("北海道産有機玉ねぎお得用1kg", 150, 380, 250),
        _box("10入", 470, 380, 40),
        _box("箱", 665, 380, 30),
        _box("群馬県産有機カリーノケール5入", 150, 410, 240),
        _box("箱", 665, 410, 30),
    ]
    return {
        "fused_text": "商品名 数量 単位 備考 10/18 日曜日 デリカフーズ着",
        "paddle": {"lines": lines, "full_text": "商品名 デリカフーズ 日曜日"},
    }


def test_wald_keeps_blank_qty_and_merged_dates():
    output = _sample_output()
    client = {"code": "worlddelica", "name_ja": "ワールドデリカ"}
    eng._attach_wald_delica_sheet(output, client)

    sheet = output["custom_sheets"][0]
    assert sheet["rows"][0] == ["納品日", "商品名", "数量", "単位", "備考"]
    body = sheet["rows"][1:]
    by_name = {row[1]: row for row in body}

    lettuce = by_name["有機サニーレタス15入"]
    assert lettuce[0] == "10/18 日曜日"
    assert lettuce[2] == "2"
    assert lettuce[3] == "箱"
    assert "デリカフーズ着" in lettuce[4]
    assert lettuce[0] != "10/19"

    monday_kale = next(r for r in body if r[1].startswith("群馬県産有機カリーノケール") and r[2] == "20")
    assert monday_kale[0] == "10/19 月曜日"
    assert monday_kale[4] == "山武"
    assert by_name["群馬県産有機ステッキオ"][0] == "10/19 月曜日"
    assert by_name["群馬県産有機カタローニャ"][4] == "川崎DC"

    onion = by_name["北海道産有機玉ねぎお得用1kg 10入"]
    assert onion[0] == "10/22 木曜日"
    assert onion[2] == ""
    assert onion[3] == "箱"
    assert lettuce[1] == "有機サニーレタス15入"
    assert "10月19日" in lettuce[4]
    assert "10/19" not in lettuce[0]

    thursday_kale = next(r for r in body if r[1].startswith("群馬県産有機カリーノケール") and r[0].startswith("10/22"))
    assert thursday_kale[2] == ""

    # Empty template slot (単位 only) is not an order line.
    assert all(not (r[1] == "" and r[2] == "" and r[4] == "") for r in body)
    assert len(body) == 6
    print("test_wald_keeps_blank_qty_and_merged_dates: PASSED")


def test_wald_date_column_when_headers_are_missed():
    """Real Paddle boxes from 10.10W: the header words were not read."""
    def b(text, x, y, w, h=18):
        return _box(text, x, y, w, h)

    lines = [
        b("10/18", 81, 552, 64),
        b("日曜日", 87, 593, 49),
        b("有機サニーレタス15入", 167, 590, 164),
        b("箱", 546, 589, 19),
        b("10月19日", 586, 589, 69),
        b("デリカフ一ズ着", 701, 588, 104),
        b("群馬県産有機力リーノケール5入", 165, 614, 238),
        b("20", 469, 611, 26),
        b("箱", 546, 614, 21),
        b("山武", 624, 614, 34),
        b("10/19", 81, 628, 64),
        b("群馬県産有機ステッキオ", 167, 642, 180),
        b("パック", 534, 640, 46),
        b("川崎DC", 614, 634, 58),
        b("月曜日", 89, 669, 48),
        b("群馬県産有機カタロ一ニヤ", 165, 668, 197),
        b("50", 469, 664, 24),
        b("パツク", 527, 662, 47),
        b("I崎DC", 616, 665, 54),
        b("10/20", 81, 704, 65),
        b("火曜日", 89, 745, 48),
        b("10/21", 83, 777, 60),
        b("水曜日", 89, 821, 50),
        b("有機サニ一レタス15入", 167, 817, 164),
        b("2", 475, 818, 14),
        b("箱", 549, 817, 15),
        b("10月22日", 588, 814, 69),
        b("デリカフーズ着", 700, 813, 107),
        b("10/22", 83, 853, 65),
        b("北海道産有機玉ねぎお得用1kE", 165, 842, 223),
        b("10入", 397, 845, 38),
        b("箱", 546, 839, 19),
        b("群馬県産有機力リーノケール5入", 167, 867, 239),
        b("箱", 548, 864, 19),
        b("木曜日", 87, 894, 53),
        b("10/23", 83, 929, 65),
        b("金曜日", 90, 973, 49),
        b("10/24", 84, 1008, 62),
        b("土曜日", 87, 1048, 53),
        b("デリカフーズ納品先", 171, 1070, 146),
    ]
    sheet = eng._extract_wald_by_date_column(lines)
    assert sheet is not None
    body = sheet["rows"][1:]
    assert [r[1] for r in body] == [
        "有機サニーレタス15入",
        "群馬県産有機カリーノケール5入",
        "群馬県産有機ステッキオ",
        "群馬県産有機カタローニャ",
        "有機サニ一レタス15入",
        "北海道産有機玉ねぎお得用1kg 10入",
        "群馬県産有機カリーノケール5入",
    ]
    assert body[0][0] == "10/18 日曜日"
    assert body[0][2] == ""
    assert body[0][3] == "箱"
    assert "デリカフ" in body[0][4] and "10月19日" in body[0][4]
    assert body[1][0] == "10/19 月曜日"
    assert body[1][2:] == ["20", "箱", "山武"]
    assert body[2][0] == "10/19 月曜日"
    assert body[2][2:] == ["", "パック", "川崎DC"]
    assert body[3][2:] == ["50", "パック", "川崎DC"]
    assert body[4][0] == "10/21 水曜日"
    assert body[4][2:] == ["2", "箱", "10月22日 デリカフーズ着"]
    assert body[5][0] == "10/22 木曜日"
    assert body[5][2] == ""
    assert "10入" in body[5][1]
    assert body[6][0] == "10/22 木曜日"
    assert body[6][2] == ""
    assert all("納品先" not in r[1] for r in body)
    print("test_wald_date_column_when_headers_are_missed: PASSED")


def test_wald_keeps_handwritten_qty_without_a_product_name():
    """A handwritten 数量 or 備考 is an order cell even when 商品名 was not read."""
    def b(text, x, y, w=40, h=18):
        return _box(text, x, y, w, h)

    lines = [
        b("10/18", 81, 552, 64),
        b("10/19", 81, 628, 64),
        b("10/20", 81, 704, 64),
        b("10/21", 81, 777, 64),
        b("20", 469, 640, 26),
        b("箱", 546, 640, 21),
        b("山武", 624, 670, 34),
        b("箱", 546, 800, 21),
    ]
    sheet = eng._extract_wald_by_date_column(lines)
    assert sheet is not None
    body = sheet["rows"][1:]
    assert any(row[2] == "20" and row[3] == "箱" for row in body)
    assert any("山武" in row[4] for row in body)
    print("test_wald_keeps_handwritten_qty_without_a_product_name: PASSED")


def test_wald_not_applied_to_other_clients():
    output = _sample_output()
    eng._attach_wald_delica_sheet(output, {"code": "national", "name_ja": "ナショナル"})
    assert "custom_sheets" not in output
    assert "wald_extracted_rows" not in output
    print("test_wald_not_applied_to_other_clients: PASSED")


def test_worlddelica_gets_same_wald_ocr():
    output = _sample_output()
    client = {"code": "worlddelica", "name_ja": "ワールドデリカ"}
    eng._attach_wald_delica_sheet(output, client)
    assert any(s.get("name") == "ワルドデリカ OCR" for s in output.get("custom_sheets") or [])
    assert output.get("wald_extracted_rows")
    result = {
        "wald_extracted_rows": output["wald_extracted_rows"],
        "paddle": output["paddle"],
        "tables": [{"data": [["商品名", "数量"], ["有機サニーレタス15入", "2"]]}],
        "fused_text": output["fused_text"],
    }
    out = db.apply_client_ocr_formatting(
        result,
        {
            "id": 99,
            "code": "worlddelica",
            "name_ja": "ワールドデリカ",
            "name_en": "World Delica",
            "header_row": 1,
            "heading_columns": "納品日, 商品名, 数量, 単位, 備考",
            "skip_patterns": "",
            "keywords": "ワールドデリカ",
        },
        matched_mode="manual",
    )
    names = [r["商品名"] for r in out["paddle_extracted_rows"]]
    assert "北海道産有機玉ねぎお得用1kg 10入" in names
    print("test_worlddelica_gets_same_wald_ocr: PASSED")


def test_wald_rows_override_generic_alignment():
    output = _sample_output()
    eng._attach_wald_delica_sheet(output, {"code": "worlddelica", "name_ja": "ワールドデリカ"})
    result = {
        "wald_extracted_rows": output["wald_extracted_rows"],
        "paddle": output["paddle"],
        "tables": [{"data": [["商品名", "数量"], ["有機サニーレタス15入", "2"]]}],
        "fused_text": output["fused_text"],
    }
    client = {
        "id": 3813,
        "code": "worlddelica",
        "name_ja": "ワールドデリカ",
        "name_en": "World Delica",
        "header_row": 1,
        "heading_columns": "納品日, 商品名, 数量, 単位, 備考",
        "skip_patterns": "デリカフーズ,山武",
        "keywords": "ワールドデリカ",
    }
    out = db.apply_client_ocr_formatting(result, client, matched_mode="manual")
    rows = out["paddle_extracted_rows"]
    names = [r["商品名"] for r in rows]
    assert "北海道産有機玉ねぎお得用1kg 10入" in names
    onion = next(r for r in rows if "玉ねぎ" in r["商品名"])
    assert onion["数量"] == ""
    assert onion["納品日"] == "10/22 木曜日"
    assert any("デリカフーズ" in r["備考"] for r in rows)
    assert any(r["備考"] == "山武" for r in rows)
    print("test_wald_rows_override_generic_alignment: PASSED")


if __name__ == "__main__":
    test_wald_keeps_blank_qty_and_merged_dates()
    test_wald_date_column_when_headers_are_missed()
    test_wald_keeps_handwritten_qty_without_a_product_name()
    test_wald_not_applied_to_other_clients()
    test_worlddelica_gets_same_wald_ocr()
    test_wald_rows_override_generic_alignment()
    print("ALL WALD DELICA TESTS PASSED")
