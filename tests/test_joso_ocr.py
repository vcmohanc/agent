"""常総生協 order fax: OCR No. / 商品名 / 規格 / 納品数 / 単価 / 入数 / 発注数."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng


def _box(text, x, y, w=40, h=14):
    return {
        "text": text,
        "confidence": 0.9,
        "bbox": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def _joso_header_lines(y=400):
    # Mimic fax OCR that splits 商品名 / 規格 into single glyphs.
    return [
        _box("OCRno", 40, y, 50),
        _box("商", 110, y, 14),
        _box("品", 126, y, 14),
        _box("名", 142, y, 14),
        _box("規", 220, y, 14),
        _box("格", 236, y, 14),
        _box("納品数", 300, y, 50),
        _box("単価", 380, y, 40),
        _box("入数", 450, y, 40),
        _box("発注数", 520, y, 50),
    ]


def test_joso_fragmented_header_and_fused_names():
    lines = _joso_header_lines() + [
        _box("78レタス", 40, 430, 90),
        _box("1玉", 220, 430, 30),
        _box("19", 310, 430, 24),
        _box("170", 385, 430, 30),
        _box("19", 530, 430, 24),
        _box("79", 40, 455, 24),
        _box("サニーレタス", 110, 455, 100),
        _box("1玉", 220, 455, 30),
        _box("20", 310, 455, 24),
        _box("155", 385, 455, 30),
        _box("20", 530, 455, 24),
        _box("91大根(900Ｇ", 40, 480, 110),
        _box("前後)", 155, 480, 40),
        _box("1本", 220, 480, 30),
        _box("(900：前後", 255, 480, 70),
        _box("47", 310, 480, 24),
        _box("175", 385, 480, 30),
        _box("1", 460, 480, 16),
        _box("47", 530, 480, 24),
        _box("92大根(カット)", 40, 505, 110),
        _box("172", 210, 505, 28),
        _box("本(500g", 240, 505, 55),
        _box("前後)", 300, 505, 40),
        _box("29", 350, 505, 24),
        _box("125", 400, 505, 30),
        _box("1", 460, 505, 16),
        _box("29", 530, 505, 24),
        _box("納品はＡＭ必着でお願い致します。", 40, 560, 200),
        _box("ＰＭになる場合はご連絡下さい。", 260, 560, 200),
    ]
    fused = "発注日\n2026/11/07\n納期\n2026/11/13 (金)\n"
    sheet = eng._extract_joso_columns({"paddle": {"lines": lines}, "fused_text": fused})
    assert sheet is not None
    assert sheet["rows"][0] == [
        "発注日", "納期", "OCR No.", "商品名", "規格", "納品数", "単価", "入数", "発注数"
    ]
    rows = {r[2]: r for r in sheet["rows"][1:]}
    assert "78" in rows
    assert rows["78"][0] == "2026/11/07"
    assert rows["78"][1].startswith("2026/11/13")
    assert rows["78"][3].startswith("レタス")
    assert "玉" in rows["78"][4]
    assert rows["78"][5] == "19"
    assert rows["78"][6] == "170"
    assert rows["78"][7] == "1"
    assert rows["78"][8] == "19"
    assert rows["79"][3] == "サニーレタス"
    assert rows["91"][3].startswith("大根")
    assert rows["92"][4].startswith("1/2")
    assert rows["92"][5] == "29"
    assert all(str(r[2]).isdigit() for r in sheet["rows"][1:])
    print("test_joso_fragmented_header_and_fused_names: PASSED")


def test_joso_real_paddle_dump():
    dump = ROOT / "results" / "_joso_result_dump.json"
    if not dump.exists():
        print("test_joso_real_paddle_dump: SKIPPED (no dump)")
        return
    res = json.loads(dump.read_text(encoding="utf-8"))
    sheet = eng._extract_joso_columns(res)
    assert sheet is not None
    body = sheet["rows"][1:]
    assert len(body) >= 8
    by_no = {r[2]: r for r in body}
    assert by_no["78"][3].startswith("レタス")
    assert by_no["79"][3] == "サニーレタス"
    assert "ベビー" in by_no["80"][3]
    assert by_no["103"][3].startswith("キャベツ")
    assert by_no["107"][3] == "白菜"
    # Docling garbage must not win after attach
    out = {
        "paddle": res["paddle"],
        "fused_text": res.get("fused_text") or "",
        "custom_sheets": [],
        "tables": res.get("tables") or [],
    }
    assert eng._attach_joso_sheet(out) is True
    assert out["custom_sheets"][0]["name"] == "常総生協 OCR"
    assert out["tables"][0]["source"] == "joso_paddle"
    assert out["joso_extracted_rows"][0]["OCR No."] == "78"
    assert "発注日" in out["joso_extracted_rows"][0]
    assert "納期" in out["joso_extracted_rows"][0]
    print("test_joso_real_paddle_dump: PASSED")


def test_joso_not_applied_to_other_clients():
    output = {
        "fused_text": "常総生協 OCRno 商品名 規格 納品数 単価 入数 発注数",
        "paddle": {"full_text": "", "lines": []},
        "custom_sheets": [],
    }
    eng._attach_client_specific_sheets(output, {"code": "rosen"})
    assert not any("常総" in str(s.get("name") or "") for s in output.get("custom_sheets") or [])
    print("test_joso_not_applied_to_other_clients: PASSED")


def test_joso_dates_from_csv_fused_text():
    fused = (
        "常総生協発注書\n"
        "発注日\n"
        "2026/11/07\n"
        "仕入先別発注連絡表\n"
        "2026/11/13 (金)\n"
    )
    assert eng._joso_order_date(fused) == "2026/11/07"
    assert eng._joso_delivery_date(fused, skip="2026/11/07").startswith("2026/11/13")
    print("test_joso_dates_from_csv_fused_text: PASSED")


if __name__ == "__main__":
    test_joso_fragmented_header_and_fused_names()
    test_joso_real_paddle_dump()
    test_joso_not_applied_to_other_clients()
    test_joso_dates_from_csv_fused_text()
