"""ナショナル: user-sample 14-col layout (栽培区分 + 備考 before Mon–Sat, no 変更)."""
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


def _national_sample_lines():
    """14-col sample: 品目…JAN|備考|Mon–Sat (matches user screenshot)."""
    return [
        _box("品目", 40, 40, 40),
        _box("産地", 120, 40, 40),
        _box("栽培区分", 200, 40, 70),
        _box("規格・入数", 300, 40, 80),
        _box("単価/p", 420, 40, 50),
        _box("単価/CS", 500, 40, 55),
        _box("JANコード", 600, 40, 80),
        _box("備考・今週の産地状況", 720, 40, 160),
        _box("9/21", 920, 40, 40),
        _box("9/22", 1000, 40, 40),
        _box("9/23", 1080, 40, 40),
        _box("9/24", 1160, 40, 40),
        _box("9/25", 1240, 40, 40),
        _box("9/26", 1320, 40, 40),
        _box("月", 930, 58, 16),
        _box("火", 1010, 58, 16),
        _box("水", 1090, 58, 16),
        _box("木", 1170, 58, 16),
        _box("金", 1250, 58, 16),
        _box("土", 1330, 58, 16),
        _box("葉菜類", 40, 90, 50),
        _box("ほうれん草", 40, 130, 80),
        _box("千葉・群馬", 120, 130, 70),
        _box("有機農産物", 200, 130, 80),
        _box("200g/10p", 300, 130, 70),
        _box("195", 420, 130, 30),
        _box("1,950", 500, 130, 45),
        _box("4514", 590, 130, 30),
        _box("8110", 620, 130, 30),
        _box("10012", 650, 130, 40),
        _box("1cs", 1000, 130, 30),
        _box("1cs", 1160, 130, 30),
        _box("1cs", 1240, 130, 30),
        _box("水菜", 40, 180, 50),
        _box("千葉・群馬", 120, 180, 70),
        _box("有機農産物", 200, 180, 80),
        _box("150g/10p", 300, 180, 70),
        _box("165", 420, 180, 30),
        _box("1,650", 500, 180, 45),
        _box("4514811010524", 600, 180, 100),
        _box("生育不良により、一時休止です。", 720, 180, 200),
    ]


def test_national_sample_layout_order():
    """Headers must match user sample: 栽培区分 present, 備考 before dates."""
    output = {"paddle": {"lines": _national_sample_lines()}}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers[:8] == list(eng._NAT_FIXED_HEADERS)
    assert "栽培区分" in headers
    note_i = headers.index("備考・今週の産地状況")
    date_is = [i for i, h in enumerate(headers) if eng._nat_is_date_header(h)]
    assert date_is
    assert note_i < min(date_is)  # 備考 BEFORE dates
    assert len(date_is) >= 6
    assert not any("変更" in h for h in headers)

    body = {row[0]: row for row in sheet["rows"][1:]}
    hou = dict(zip(headers, body["ほうれん草"]))
    assert hou["産地"] == "千葉・群馬"
    assert hou["栽培区分"] == "有機農産物"
    assert hou["規格・入数"] == "200g/10p"
    assert hou["単価/p（税別）"] == "195"
    assert hou["単価/CS"] == "1950"
    assert hou["JANコード"] == "4514811010012"
    assert hou["備考・今週の産地状況"] == ""
    # qty under date cols, not under 備考
    assert any(hou.get(h) == "1cs" for h in headers if eng._nat_is_date_header(h))

    miz = dict(zip(headers, body["水菜"]))
    assert "休止" in miz["備考・今週の産地状況"]
    assert miz["規格・入数"] == "150g/10p"
    print("test_national_sample_layout_order: PASSED")


def test_national_helpers_category_and_blank():
    assert eng._nat_is_category("葉菜類")
    assert not eng._nat_is_category("ほうれん草")
    assert eng._nat_date_blank("")
    assert not eng._nat_date_blank("1cs")
    assert eng._nat_clean_cell("JANコード", "4 5 1 4 8 1 1 0 1 0 0 1 2") == "4514811010012"
    print("test_national_helpers_category_and_blank: PASSED")


def test_national_gate_isolated_from_haibukiya():
    assert eng._is_national_client({"code": "national", "name_ja": "ナショナル"})
    assert not eng._is_national_client({"code": "haibukiya", "name_ja": "灰吹屋"})
    assert db._client_is_national({"code": "national", "name_ja": "ナショナル"})
    assert not db._client_is_haibukiya({"code": "national", "name_ja": "ナショナル"})
    print("test_national_gate_isolated_from_haibukiya: PASSED")


def test_national_injects_dates_after_bikou():
    headers = list(eng._NAT_FIXED_HEADERS)
    body = [["水菜", "千葉", "有機農産物", "150g", "165", "1650", "12345678", "休止"]]
    new_h, new_b = eng._nat_inject_missing_date_columns(headers, body)
    note_i = next(i for i, h in enumerate(new_h) if "備考" in h)
    date_is = [i for i, h in enumerate(new_h) if eng._nat_is_date_header(h)]
    assert len(date_is) >= 6
    assert note_i < min(date_is)
    assert len(new_b[0]) == len(new_h)
    print("test_national_injects_dates_after_bikou: PASSED")


def test_national_keeps_jan_and_thu_fri_sat_qty():
    """JAN + 木/金/土 must not be dropped when OCR has weekday twins or split JAN digits."""
    # Headers: M/D + bare weekday twins would previously fill a 6-slot window
    # with Mon..Wed only (9/21,月,9/22,火,9/23,水) and skip 木/金/土.
    headers = [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p", "単価/CS", "JANコード", "備考",
        "9/21", "月", "9/22", "火", "9/23", "水", "9/24", "木", "9/25", "金", "9/26", "土",
    ]
    # JAN split across fragments; qty on 木/金/土
    row = [
        "人参", "青森", "有機農産物", "400g/18p", "220", "3960",
        "4514", "欠品なし",
        "", "", "", "", "", "",
        "1cs", "", "2cs", "", "1cs", "",
    ]
    # Place split JAN digits in col 6 and an orphan fragment before 備考 is wrong —
    # put fragments at JAN index only as "4514" and add "811010111" in a junk col.
    # Rebuild with explicit positions matching headers length.
    row = [""] * len(headers)
    row[0], row[1], row[2], row[3], row[4], row[5] = "人参", "青森", "有機農産物", "400g/18p", "220", "3960"
    row[6] = "4514"
    # orphan digit fragment between CS and 備考 isn't available — put second fragment
    # by using jan cell + recover from a fake unlabeled col: simulate via canonicalize
    # with jan header holding first part and an extra unlabeled mid col.
    headers2 = [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p", "単価/CS", "JANコード", "811010111", "備考",
        "9/21", "9/22", "9/23", "9/24", "9/25", "9/26",
    ]
    row2 = [
        "人参", "青森", "有機農産物", "400g/18p", "220", "3960",
        "4514", "811010111", "",
        "", "", "", "1cs", "2cs", "1cs",
    ]
    out_h, out_b = eng._nat_canonicalize_rows(headers2, [row2])
    assert len(out_h) >= 14
    by = dict(zip(out_h, out_b[0]))
    assert by["JANコード"] == "4514811010111"
    # Last three date slots are 木/金/土
    date_hdrs = [h for h in out_h if eng._nat_is_date_header(h)]
    assert len(date_hdrs) >= 6
    assert by[date_hdrs[3]] == "1cs"  # 木
    assert by[date_hdrs[4]] == "2cs"  # 金
    assert by[date_hdrs[5]] == "1cs"  # 土

    # Weekday-twin headers: pick M/D only so all 6 days survive
    headers3 = [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p", "単価/CS", "JANコード", "備考",
        "9/21", "月", "9/22", "火", "9/23", "水", "9/24", "木", "9/25", "金", "9/26", "土",
    ]
    row3 = [""] * len(headers3)
    row3[0] = "ほうれん草"
    row3[6] = "4514811010012"
    # qty only on 木/金/土 M/D columns (indices of 9/24,9/25,9/26)
    row3[headers3.index("9/24")] = "1cs"
    row3[headers3.index("9/25")] = "2cs"
    row3[headers3.index("9/26")] = "1cs"
    out_h3, out_b3 = eng._nat_canonicalize_rows(headers3, [row3])
    by3 = dict(zip(out_h3, out_b3[0]))
    assert by3["JANコード"] == "4514811010012"
    d3 = [h for h in out_h3 if eng._nat_is_date_header(h)]
    assert len(d3) == 6
    assert by3[d3[3]] == "1cs"
    assert by3[d3[4]] == "2cs"
    assert by3[d3[5]] == "1cs"
    print("test_national_keeps_jan_and_thu_fri_sat_qty: PASSED")


def test_apply_client_formatting_prefers_national_rows():
    output = {"paddle": {"lines": _national_sample_lines()}, "tables": [{}], "custom_sheets": []}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet
    output["custom_sheets"] = [sheet]
    client = {
        "id": 99,
        "code": "national",
        "name_ja": "ナショナル",
        "name_en": "National",
        "header_row": 1,
        "heading_columns": ", ".join(eng._NAT_FIXED_HEADERS),
        "keywords": "ナショナル,national",
    }
    db.apply_client_ocr_formatting(output, client, matched_mode="auto")
    assert output["paddle_extracted_rows"] is output["national_extracted_rows"]
    hdrs = output["custom_sheets"][0]["clientHeaders"]
    assert hdrs[2] == "栽培区分"
    assert "備考" in hdrs[7]
    print("test_apply_client_formatting_prefers_national_rows: PASSED")


if __name__ == "__main__":
    test_national_helpers_category_and_blank()
    test_national_gate_isolated_from_haibukiya()
    test_national_injects_dates_after_bikou()
    test_national_keeps_jan_and_thu_fri_sat_qty()
    test_national_sample_layout_order()
    test_apply_client_formatting_prefers_national_rows()
    print("ALL NATIONAL TESTS PASSED")
