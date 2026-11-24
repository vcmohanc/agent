"""ナショナル: Haibukiya-style OCR behaviors on National layout (no 栽培区分 / no 変更)."""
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
    """13-col National layout matching national_azabu_order.xlsx."""
    return [
        _box("品目", 40, 40, 40),
        _box("産地", 120, 40, 40),
        _box("規格・入数", 220, 40, 80),
        _box("単価/p", 340, 40, 50),
        _box("単価/cs", 420, 40, 55),
        _box("JANコード", 520, 40, 80),
        _box("10/19", 640, 40, 45),
        _box("10/20", 720, 40, 45),
        _box("10/21", 800, 40, 45),
        _box("10/22", 880, 40, 45),
        _box("10/23", 960, 40, 45),
        _box("10/24", 1040, 40, 45),
        _box("備考・産地状況", 1140, 40, 140),
        _box("果菜類", 40, 80, 50),
        _box("ズッキーニ", 40, 120, 80),
        _box("長野", 120, 120, 40),
        _box("1本/10p", 220, 120, 70),
        _box("250", 340, 120, 30),
        _box("2,500", 420, 120, 45),
        _box("4514", 510, 120, 30),
        _box("8110", 540, 120, 30),
        _box("10289", 565, 120, 30),
        _box("1cs", 720, 120, 30),
        _box("1cs", 880, 120, 30),
        _box("1cs", 1040, 120, 30),
        _box("レモン", 40, 170, 50),
        _box("熊本", 120, 170, 40),
        _box("2コ/10p", 220, 170, 60),
        _box("245", 340, 170, 30),
        _box("2,450", 420, 170, 45),
        _box("ほうれん草", 40, 220, 70),
        _box("千葉", 120, 220, 40),
        _box("水菜", 720, 220, 40),  # bleed into 火 → blanked
        _box("1cs", 960, 220, 30),
    ]


def test_national_extract_layout_and_cleaning():
    output = {"paddle": {"lines": _national_sample_lines()}}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet is not None
    assert sheet["name"] == "ナショナル麻布 OCR"
    headers = sheet["rows"][0]
    assert headers[0] == "品目"
    assert headers[1] == "産地"
    assert headers[2] == "規格・入数"
    assert "栽培区分" not in headers  # National ≠ Haibukiya
    assert "JAN" in "".join(headers).upper()
    note_i = next(i for i, h in enumerate(headers) if "備考" in h)
    date_is = [i for i, h in enumerate(headers) if eng._nat_is_date_header(h)]
    assert date_is
    assert note_i > max(date_is)  # 備考 last
    assert not any("変更" in h for h in headers)

    body = {row[0]: row for row in sheet["rows"][1:]}
    assert "果菜類" in body
    by_h = dict(zip(headers, body["ズッキーニ"]))
    assert by_h["JANコード"] == "4514811010289"
    assert by_h["単価/cs"] == "2500"
    assert by_h["規格・入数"] == "1本/10p"
    assert by_h["10/20"] == "1cs"
    assert body["ほうれん草"][headers.index("10/20")] == ""
    assert isinstance(output.get("national_extracted_rows"), list)
    print("test_national_extract_layout_and_cleaning: PASSED")


def test_national_helpers_category_and_blank():
    assert eng._nat_is_category("果菜類")
    assert not eng._nat_is_category("ズッキーニ")
    assert eng._nat_date_blank("")
    assert not eng._nat_date_blank("1cs")
    assert eng._nat_clean_cell("JANコード", "4514-8110-10289") == "4514811010289"
    print("test_national_helpers_category_and_blank: PASSED")


def test_national_injects_mon_sat_when_weekdays_jammed():
    """OCR often dumps '(月)(火)(水)(木)(金)(土)' into one cell — expand to 6 cols."""
    headers = ["品目", "産地", "規格・入数", "単価/p", "単価/cs", "JANコード", "備考・産地状況"]
    # Jammed weekdays wrongly sitting in 備考-adjacent cell (before 備考).
    headers_jam = [
        "品目", "産地", "規格・入数", "単価/p", "単価/cs", "JANコード",
        "(月)(火)(水)(木)(金)(土)", "備考・産地状況",
    ]
    body = [["ほうれん草", "千葉", "150g/10p", "165", "825", "4514811010524", "", "欠品"]]
    new_h, new_b = eng._nat_inject_missing_date_columns(headers_jam, body)
    date_cols = [h for h in new_h if eng._nat_is_date_header(h)]
    assert len(date_cols) >= 6
    assert any("備考" in h for h in new_h)
    assert new_h.index([h for h in new_h if "備考" in h][0]) > max(
        i for i, h in enumerate(new_h) if eng._nat_is_date_header(h)
    )
    # Fixed-only headers (no dates at all) also get Mon–Sat injected.
    new_h2, new_b2 = eng._nat_inject_missing_date_columns(headers, [["水菜", "千葉", "150g", "1", "2", "12345678", "x"]])
    assert sum(1 for h in new_h2 if eng._nat_is_date_header(h)) >= 6
    assert len(new_b2[0]) == len(new_h2)
    print("test_national_injects_mon_sat_when_weekdays_jammed: PASSED")


def test_national_gate_isolated_from_haibukiya():
    assert eng._is_national_client({"code": "national", "name_ja": "ナショナル"})
    assert not eng._is_national_client({"code": "haibukiya", "name_ja": "灰吹屋"})
    assert db._client_is_national({"code": "national", "name_ja": "ナショナル"})
    assert not db._client_is_haibukiya({"code": "national", "name_ja": "ナショナル"})
    print("test_national_gate_isolated_from_haibukiya: PASSED")


def test_national_headers_must_not_use_haibukiya_shape():
    """Regression: 栽培区分 / 変更 / 備考-before-dates shifted every National value left."""
    hai_shape = [
        "品目", "産地", "栽培区分", "規格・入数", "単価/p", "単価/cs", "JANコード",
        "備考・今週の産地状況",
        "9/21(月) 変更", "9/21(火) 変更", "9/22(水) 変更",
    ]
    nat_shape = [
        "品目", "産地", "規格・入数", "単価/p", "単価/cs", "JANコード",
        "10/19", "10/20", "10/21", "10/22", "10/23", "10/24",
        "備考・産地状況",
    ]
    assert "栽培区分" in hai_shape and "栽培区分" not in nat_shape
    assert any("変更" in h for h in hai_shape)
    assert not any("変更" in h for h in nat_shape)
    assert hai_shape.index("備考・今週の産地状況") < next(
        i for i, h in enumerate(hai_shape) if "9/" in h
    )
    assert next(i for i, h in enumerate(nat_shape) if "備考" in h) > next(
        i for i, h in enumerate(nat_shape) if "10/" in h
    )
    # Spec under National col 2 (規格), not under Haibukiya col 2 (栽培区分)
    sample = ["ほうれん草", "千葉群馬 有機農産物", "150g/10p", "165", "1650", "4514811010524",
              "", "1cs", "", "", "", "", "生育不良により欠品の可能性あり"]
    assert dict(zip(nat_shape, sample))["規格・入数"] == "150g/10p"
    assert dict(zip(hai_shape[: len(sample)], sample))["栽培区分"] == "150g/10p"  # wrong mapping
    print("test_national_headers_must_not_use_haibukiya_shape: PASSED")


def test_apply_client_formatting_prefers_national_rows():
    lines = _national_sample_lines()
    output = {"paddle": {"lines": lines}, "tables": [{}], "custom_sheets": []}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet
    output["custom_sheets"] = [sheet]
    client = {
        "id": 99,
        "code": "national",
        "name_ja": "ナショナル",
        "name_en": "National",
        "header_row": 1,
        "heading_columns": "品目, 産地, 規格・入数, 単価/p（税別）, 単価/CS, JANコード, 備考・産地状況",
        "keywords": "ナショナル,national",
    }
    db.apply_client_ocr_formatting(output, client, matched_mode="auto")
    assert output["paddle_extracted_rows"] is output["national_extracted_rows"]
    hdrs = output["custom_sheets"][0]["clientHeaders"]
    assert hdrs[0] == "品目"
    assert "栽培区分" not in hdrs
    assert not any("変更" in h for h in hdrs)
    print("test_apply_client_formatting_prefers_national_rows: PASSED")


if __name__ == "__main__":
    test_national_helpers_category_and_blank()
    test_national_gate_isolated_from_haibukiya()
    test_national_headers_must_not_use_haibukiya_shape()
    test_national_injects_mon_sat_when_weekdays_jammed()
    test_national_extract_layout_and_cleaning()
    test_apply_client_formatting_prefers_national_rows()
    print("ALL NATIONAL TESTS PASSED")
