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
    assert eng._nat_clean_cell("JANコード", "4514 8110") == "45148110"
    print("test_national_helpers_category_and_blank: PASSED")


def test_national_spaced_jan_digits_all_sample_codes():
    """PDF spaces each JAN digit — must assemble continuous 13-digit codes, keep dates."""
    sample_jans = [
        "4514811010012", "4514811010524", "4514811010142", "4514811010470",
        "4514811013785", "4514811013112", "4514811014072", "4514811010258",
        "4514811012580", "4514811012337", "4514811012108", "4514811011255",
        "4514811010029", "4514811010036", "4514811010197", "4514811010289",
        "4514811011460", "4514811010111", "4514811010128", "4514811015895",
        "4514811010104", "4514811013730", "4514811011187", "4514811010678",
        "4514811014058", "4514811014362",
    ]
    lines = [
        _box("品目", 40, 40, 40),
        _box("産地", 120, 40, 40),
        _box("栽培区分", 200, 40, 70),
        _box("規格・入数", 300, 40, 80),
        _box("単価/p", 420, 40, 50),
        _box("単価/CS", 500, 40, 55),
        _box("JANコード", 600, 40, 80),
        _box("備考・今週の産地状況", 820, 40, 160),
        _box("10/28", 1000, 40, 40),
        _box("10/29", 1080, 40, 40),
        _box("10/30", 1160, 40, 40),
        _box("10/31", 1240, 40, 40),
        _box("11/1", 1320, 40, 40),
        _box("11/2", 1400, 40, 40),
        _box("水", 1010, 58, 16),
        _box("木", 1090, 58, 16),
        _box("金", 1170, 58, 16),
        _box("土", 1250, 58, 16),
        _box("日", 1330, 58, 16),
        _box("月", 1410, 58, 16),
    ]
    # Wide-spaced single-digit glyphs: rightmost digits sit near 備考 (live failure).
    for ri, jan in enumerate(sample_jans):
        y = 100 + ri * 22
        lines.append(_box(f"品目{ri}", 40, y, 50))
        lines.append(_box("千葉", 120, y, 40))
        lines.append(_box("有機農産物", 200, y, 70))
        lines.append(_box("100g/10p", 300, y, 60))
        lines.append(_box("165", 420, y, 30))
        lines.append(_box("1650", 500, y, 40))
        for di, ch in enumerate(jan):
            # Span ~560..790 so last digits fall past midpoint toward 備考
            lines.append(_box(ch, 560 + di * 18, y, 12))
        if ri % 3 == 0:
            lines.append(_box("1cs", 1240, y, 28))  # 土
            lines.append(_box("2cs", 1160, y, 28))  # 金
            lines.append(_box("1cs", 1080, y, 28))  # 木

    output = {"paddle": {"lines": lines}}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet is not None
    headers = sheet["rows"][0]
    assert headers[6] == "JANコード"
    got = []
    for row in sheet["rows"][1:]:
        by = dict(zip(headers, row))
        j = by.get("JANコード") or ""
        if j:
            got.append(j)
            assert " " not in j
            assert j.isdigit()
            assert len(j) == 13
    assert got == sample_jans
    # Spot-check 木/金/土 still populated on first product row (week starts 水 in this fixture)
    row0 = dict(zip(headers, next(r for r in sheet["rows"][1:] if r[0] == "品目0")))
    date_hdrs = headers[8:]
    assert row0[date_hdrs[1]] == "1cs"  # 木
    assert row0[date_hdrs[2]] == "2cs"  # 金
    assert row0[date_hdrs[3]] == "1cs"  # 土
    print("test_national_spaced_jan_digits_all_sample_codes: PASSED")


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
    """JAN + 木/金/土 must not be dropped when OCR omits date headers (live bug)."""
    # Live failure mode: header has fixed cols ending at 備考; 1cs and JAN digits
    # sit further right / between CS and 備考. Old code dumped them into 備考 then
    # injected empty date columns.
    lines = [
        _box("品目", 40, 40, 40),
        _box("産地", 120, 40, 40),
        _box("栽培区分", 200, 40, 70),
        _box("規格・入数", 300, 40, 80),
        _box("単価/p", 420, 40, 50),
        _box("単価/CS", 500, 40, 55),
        _box("JANコード", 600, 40, 80),
        _box("備考・今週の産地状況", 780, 40, 160),
        # weekday sub-row only (no M/D in header) — still must create 6 date bands
        _box("月", 980, 58, 16),
        _box("火", 1060, 58, 16),
        _box("水", 1140, 58, 16),
        _box("木", 1220, 58, 16),
        _box("金", 1300, 58, 16),
        _box("土", 1380, 58, 16),
        _box("人参", 40, 130, 50),
        _box("青森", 120, 130, 40),
        _box("有機農産物", 200, 130, 80),
        _box("400g/18p", 300, 130, 70),
        _box("220", 420, 130, 30),
        _box("3960", 500, 130, 40),
        _box("4514", 590, 130, 35),
        _box("8110", 630, 130, 35),
        _box("10111", 670, 130, 40),
        _box("1cs", 1220, 130, 30),  # 木
        _box("2cs", 1300, 130, 30),  # 金
        _box("1cs", 1380, 130, 30),  # 土
    ]
    output = {"paddle": {"lines": lines}}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet is not None
    headers = sheet["rows"][0]
    assert len(headers) == 14
    assert headers[6] == "JANコード"
    row = next(r for r in sheet["rows"][1:] if r[0] == "人参")
    by = dict(zip(headers, row))
    assert by["JANコード"] == "4514811010111"
    date_hdrs = headers[8:]
    assert len(date_hdrs) == 6
    assert by[date_hdrs[3]] == "1cs"
    assert by[date_hdrs[4]] == "2cs"
    assert by[date_hdrs[5]] == "1cs"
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
    test_national_spaced_jan_digits_all_sample_codes()
    test_national_sample_layout_order()
    test_apply_client_formatting_prefers_national_rows()
    print("ALL NATIONAL TESTS PASSED")
