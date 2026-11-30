"""灰吹屋 price sheet: values stay in the printed column, not the generic 6-column map."""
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


def _sample_lines():
    """X positions follow the photographed 灰吹屋 grid."""
    return [
        _box("品目", 100, 50, 50),
        _box("産地", 280, 50, 50),
        _box("栽培区分", 420, 50, 80),
        _box("規格・入数", 590, 50, 90),
        _box("単価/p", 750, 50, 50),
        _box("単価/cs", 850, 50, 60),
        _box("JANコード", 1080, 50, 80),
        _box("備考・今週の産地状況", 1500, 50, 160),
        _box("10/12", 1998, 30, 60),
        _box("10/13", 2178, 30, 60),
        _box("1014", 2358, 30, 60),
        _box("10/15", 2535, 30, 60),
        _box("10/16", 2714, 30, 60),
        _box("1017", 2895, 30, 60),
        _box("月", 2010, 68, 24),
        _box("火", 2190, 68, 24),
        _box("水", 2370, 68, 24),
        _box("木", 2550, 68, 24),
        _box("金", 2730, 68, 24),
        _box("土", 2910, 68, 24),
        _box("葉物類", 40, 100, 80),
        # A spec that looks like a date must stay out of the column list.
        _box("10/5", 600, 48, 40),
        _box("ほうれ", 100, 250, 40),
        _box("ん草", 145, 250, 30),
        _box("200g/5p", 590, 250, 70),
        _box("195", 760, 250, 30),
        _box("975", 860, 250, 40),
        _box("水菜", 100, 180, 50),
        _box("千葉", 280, 180, 40),
        _box("有機農産物", 420, 180, 90),
        _box("150g/5p", 590, 180, 70),
        _box("165", 760, 180, 30),
        _box("825", 860, 180, 40),
        _box("4514", 1080, 180, 40),
        _box("8110", 1130, 180, 40),
        _box("10524", 1180, 180, 50),
        _box("生育不良により欠品の可能性あり", 1480, 180, 280),
        _box("6", 2560, 180, 16),
        _box("1", 2740, 180, 14),
    ]


def test_haibukiya_columns_follow_the_printed_sheet():
    sheet = eng._extract_haibukiya_rows(_sample_lines())
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers[:8] == [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p（税別）", "単価/cs", "JANコード", "備考・今週の産地状況",
    ]
    assert "10/12（月）" in headers
    assert "10/14（水）" in headers
    assert "10/17（土）" in headers
    assert "10/5" not in headers
    assert headers.index("規格・入数") < headers.index("10/12（月）")
    assert "10/" not in "".join(headers[:8])
    body = {row[0]: row for row in sheet["rows"][1:]}
    assert "葉物類" in body
    assert body["ほうれん草"][headers.index("規格・入数")] == "200g/5p"
    assert body["ほうれん草"][headers.index("単価/p（税別）")] == "195"
    assert body["ほうれん草"][headers.index("単価/cs")] == "975"
    mizuna = body["水菜"]
    by_header = dict(zip(headers, mizuna))
    assert by_header["産地"] == "千葉"
    assert by_header["栽培区分"] == "有機農産物"
    assert by_header["規格・入数"] == "150g/5p"
    assert by_header["単価/p（税別）"] == "165"
    assert by_header["単価/cs"] == "825"
    assert by_header["JANコード"] == "4514811010524"
    assert "欠品" in by_header["備考・今週の産地状況"]
    assert by_header["10/15（木）"] == "6"
    assert by_header["10/16（金）"] == "1"
    assert by_header["10/12（月）"] == ""
    assert by_header["単価/p（税別）"] == "165"
    assert by_header["10/13（火）"] == ""
    print("test_haibukiya_columns_follow_the_printed_sheet: PASSED")


def test_haibukiya_splits_when_item_and_origin_headers_are_missed():
    """The live sheet reads 栽培 as 我培 and never reads 品目 or 産地."""
    lines = [
        _box("我培区分", 395, 260, 80),
        _box("規格・入数", 504, 260, 90),
        _box("単価/", 621, 250, 40),
        _box("単価", 687, 250, 40),
        _box("て親別)", 616, 270, 50),
        _box("JANコード", 855, 260, 80),
        _box("考今週の産地状沅", 1184, 260, 160),
        _box("10/12", 1530, 248, 50),
        _box("10/13", 1654, 248, 50),
        _box("10/14", 1781, 248, 50),
        _box("（月）", 1533, 275, 30),
        _box("火", 1667, 275, 24),
        _box("水", 1796, 275, 24),
        _box("ほうれん草", 153, 322, 76),
        _box("千葉群馬", 290, 320, 70),
        _box("有機農産物", 392, 322, 86),
        _box("200g/5p", 521, 322, 70),
        _box("195", 640, 322, 30),
        _box("975", 720, 322, 36),
        _box("生育不良により一時休止です", 1038, 322, 200),
    ]
    sheet = eng._extract_haibukiya_rows(lines)
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers[:8] == [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p（税別）", "単価/cs", "JANコード", "備考・今週の産地状況",
    ]
    assert headers[8].startswith("10/12")
    row = dict(zip(headers, sheet["rows"][1]))
    assert row["品目"] == "ほうれん草"
    assert row["産地"] == "千葉群馬"
    assert row["栽培区分"] == "有機農産物"
    assert row["規格・入数"] == "200g/5p"
    assert row["単価/p（税別）"] == "195"
    assert row["単価/cs"] == "975"
    assert "休止" in row["備考・今週の産地状況"]
    print("test_haibukiya_splits_when_item_and_origin_headers_are_missed: PASSED")


def test_haibukiya_not_applied_to_other_clients():
    output = {"fused_text": "品目 JAN 栽培", "paddle": {"lines": _sample_lines(), "full_text": "品目"}}
    eng._attach_haibukiya_sheet(output, {"code": "worlddelica", "name_ja": "ワールドデリカ"})
    assert "haibukiya_extracted_rows" not in output
    eng._attach_haibukiya_sheet(output, {"code": "haibukiya", "name_ja": "灰吹屋"})
    assert output["custom_sheets"][0]["name"] == "灰吹屋 OCR"
    assert output["haibukiya_extracted_rows"][0]["品目"] == "葉物類"
    print("test_haibukiya_not_applied_to_other_clients: PASSED")


def test_national_uses_haibukiya_layout_sheet_name():
    """ナショナル麻布 shares 灰吹屋 extract; sheet title stays client-specific."""
    assert eng._is_haibukiya_client({"code": "national", "name_ja": "ナショナル麻布"})
    output = {"fused_text": "品目 JAN 栽培", "paddle": {"lines": _sample_lines(), "full_text": "品目"}}
    eng._attach_haibukiya_sheet(output, {"code": "national", "name_ja": "ナショナル麻布"})
    assert output["custom_sheets"][0]["name"] == "ナショナル麻布 OCR"
    assert "haibukiya_extracted_rows" in output
    print("test_national_uses_haibukiya_layout_sheet_name: PASSED")


def test_haibukiya_pdf_text_keeps_printed_columns():
    """Native PDF words + vector grid land in 品目/産地/… not mashed into 規格."""
    pdf = ROOT / "uploads" / "cc2cb9b3-a6c2-458d-9760-fe117e4bcb92.pdf"
    if not pdf.exists():
        print("test_haibukiya_pdf_text_keeps_printed_columns: SKIPPED (sample PDF missing)")
        return
    lines = eng._hai_lines_from_pdf(str(pdf))
    assert len(lines) > 50
    sheet = eng._extract_haibukiya_rows(lines, "", pdf_path=str(pdf))
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers[:8] == [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p（税別）", "単価/cs", "JANコード", "備考・今週の産地状況",
    ]
    assert "10/12（月）" in headers
    assert "10/12（月）変更" in headers
    assert "10/17（土）" in headers
    assert "10/17（土）変更" in headers
    assert "10/24" not in "".join(headers)
    body = {row[0]: dict(zip(headers, row)) for row in sheet["rows"][1:] if row and row[0]}
    assert "葉物類" in body
    assert "葉菜類" in body
    assert "大葉" in body
    spinach = body["ほうれん草"]
    assert spinach["産地"] == "千葉・群馬"
    assert spinach["栽培区分"] == "有機農産物"
    assert "200" in spinach["規格・入数"]
    assert spinach["単価/p（税別）"] == "195"
    assert spinach["単価/cs"] == "975"
    assert spinach["JANコード"] == "4514811010012"
    assert "休止" in spinach["備考・今週の産地状況"]
    big = body["ベビーリーフ（大パック）"]
    assert big["産地"] == "千葉"
    assert big["JANコード"] == "4514811013785"
    assert "同上" in big["備考・今週の産地状況"]
    assert body["大葉"]["品目"] == "大葉"
    print("test_haibukiya_pdf_text_keeps_printed_columns: PASSED")


def test_産地_does_not_match_備考_header():
    from backend import database as db
    assert db._col_match_score("備考・今週の産地状況", "産地") < 0.3
    assert db._col_match_score("産地", "産地") == 1.0
    assert db._col_match_score("備考・今週の産地状況", "備考・今週の産地状況") == 1.0
    print("test_産地_does_not_match_備考_header: PASSED")


def test_date_headers_match_by_weekday_not_digit_soup():
    from backend import database as db
    # Same weekday across weeks — soft match for remap
    assert db._col_match_score("11/9（月）", "10/12（月）") >= 0.85
    assert db._col_match_score("11/9（月）変更", "10/12（月）変更") >= 0.85
    # 変更 vs qty must not collide
    assert db._col_match_score("11/9（月）", "10/12（月）変更") < 0.3
    assert db._col_match_score("11/9（月）変更", "10/12（月）") < 0.3
    # Different weekdays must not match via character overlap
    assert db._col_match_score("11/9（月）", "10/13（火）") < 0.3
    assert db._col_match_score("11/9（月）", "11/9（月）") == 1.0
    print("test_date_headers_match_by_weekday_not_digit_soup: PASSED")


if __name__ == "__main__":
    test_haibukiya_columns_follow_the_printed_sheet()
    test_haibukiya_splits_when_item_and_origin_headers_are_missed()
    test_haibukiya_not_applied_to_other_clients()
    test_national_uses_haibukiya_layout_sheet_name()
    test_haibukiya_pdf_text_keeps_printed_columns()
    test_産地_does_not_match_備考_header()
    test_date_headers_match_by_weekday_not_digit_soup()
    print("ALL HAIBUKIYA TESTS PASSED")
