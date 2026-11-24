"""ナショナル: Haibukiya-style OCR/発注書 behavior on a separate client path."""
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
    """National 14-col: 品目…JAN | Mon–Sat qty | 備考 (no 変更 twins)."""
    return [
        _box("品目", 40, 40, 40),
        _box("産地", 120, 40, 40),
        _box("栽培区分", 200, 40, 70),
        _box("規格・入数", 300, 40, 80),
        _box("単価/p", 420, 40, 50),
        _box("単価/CS", 500, 40, 55),
        _box("JANコード", 600, 40, 80),
        _box("10/19", 720, 40, 45),
        _box("10/20", 800, 40, 45),
        _box("10/21", 880, 40, 45),
        _box("10/22", 960, 40, 45),
        _box("10/23", 1040, 40, 45),
        _box("10/24", 1120, 40, 45),
        _box("備考・今週の産地状況", 1220, 40, 160),
        _box("果菜類", 40, 80, 50),
        _box("ズッキーニ", 40, 120, 80),
        _box("長野", 120, 120, 40),
        _box("1本/10p", 300, 120, 70),
        _box("250", 420, 120, 30),
        _box("2,500", 500, 120, 45),
        _box("4514", 590, 120, 30),
        _box("8110", 620, 120, 30),
        _box("10289", 645, 120, 30),
        _box("1cs", 800, 120, 30),
        _box("1cs", 960, 120, 30),
        _box("1cs", 1120, 120, 30),
        _box("レモン", 40, 170, 50),
        _box("熊本", 120, 170, 40),
        _box("2コ/10p", 300, 170, 60),
        _box("245", 420, 170, 30),
        _box("2,450", 500, 170, 45),
        _box("ほうれん草", 40, 220, 70),
        _box("千葉", 120, 220, 40),
        _box("水菜", 800, 220, 40),  # bleed into 火 → blanked
        _box("1cs", 1040, 220, 30),
    ]


def test_national_extract_layout_and_cleaning():
    output = {"paddle": {"lines": _national_sample_lines()}}
    sheet = eng._extract_national_azabu_rows(output)
    assert sheet is not None
    assert sheet["name"] == "ナショナル麻布 OCR"
    headers = sheet["rows"][0]
    assert headers[0] == "品目"
    assert "JAN" in headers[6].upper()
    assert any("10/19" in h or "10/20" in h for h in headers)
    note_i = next(i for i, h in enumerate(headers) if "備考" in h)
    date_is = [i for i, h in enumerate(headers) if eng._nat_is_date_header(h)]
    assert date_is
    assert note_i > max(date_is)  # 備考 last (not Haibukiya order)
    assert not any("変更" in h for h in headers)

    body = {row[0]: row for row in sheet["rows"][1:]}
    assert "果菜類" in body
    by_h = dict(zip(headers, body["ズッキーニ"]))
    assert by_h["JANコード"] == "4514811010289"
    assert by_h["単価/CS"] == "2500"
    assert by_h["10/20"] == "1cs"
    assert body["ほうれん草"][headers.index("10/20")] == ""
    assert isinstance(output.get("national_extracted_rows"), list)
    assert output["national_extracted_rows"]
    print("test_national_extract_layout_and_cleaning: PASSED")


def test_national_helpers_category_and_blank():
    assert eng._nat_is_category("果菜類")
    assert not eng._nat_is_category("ズッキーニ")
    assert eng._nat_date_blank("")
    assert eng._nat_date_blank("休止")
    assert not eng._nat_date_blank("1cs")
    assert eng._nat_clean_cell("JANコード", "4514-8110-10289") == "4514811010289"
    assert eng._nat_clean_cell("単価/CS", "2,500") == "2500"
    print("test_national_helpers_category_and_blank: PASSED")


def test_national_gate_isolated_from_haibukiya():
    assert eng._is_national_client({"code": "national", "name_ja": "ナショナル"})
    assert not eng._is_national_client({"code": "haibukiya", "name_ja": "灰吹屋"})
    assert db._client_is_national({"code": "national", "name_ja": "ナショナル"})
    assert not db._client_is_national({"code": "haibukiya", "name_ja": "灰吹屋"})
    assert not db._client_is_haibukiya({"code": "national", "name_ja": "ナショナル"})
    print("test_national_gate_isolated_from_haibukiya: PASSED")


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
        "heading_columns": "品目, 産地, 栽培区分, 規格・入数, 単価/p（税別）, 単価/CS, JANコード, 備考・今週の産地状況",
        "keywords": "ナショナル,national",
    }
    db.apply_client_ocr_formatting(output, client, matched_mode="auto")
    assert output["paddle_extracted_rows"] is output["national_extracted_rows"]
    assert output["custom_sheets"][0]["clientHeaders"][0] == "品目"

    hai_out = {
        "paddle": {"lines": lines},
        "tables": [{}],
        "custom_sheets": [dict(sheet)],
        "national_extracted_rows": output["national_extracted_rows"],
    }
    db.apply_client_ocr_formatting(
        hai_out,
        {"id": 1, "code": "haibukiya", "name_ja": "灰吹屋", "name_en": "", "header_row": 1,
         "heading_columns": "品目, 産地", "keywords": "灰吹屋"},
        matched_mode="auto",
    )
    assert hai_out.get("paddle_extracted_rows") != hai_out.get("national_extracted_rows")
    print("test_apply_client_formatting_prefers_national_rows: PASSED")


if __name__ == "__main__":
    test_national_helpers_category_and_blank()
    test_national_gate_isolated_from_haibukiya()
    test_national_extract_layout_and_cleaning()
    test_apply_client_formatting_prefers_national_rows()
    print("ALL NATIONAL TESTS PASSED")
