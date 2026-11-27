"""千葉自動発注書 (format B): 品目 | 単位 | 月 | 火 | 水 | 木 | 金 | 土."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng

PDF = ROOT / "results" / "_chiba_fmt2.pdf"
SRC = Path(r"C:\Users\user\Downloads\oder\oder\産直行\千葉自動発注書 (1).pdf")


def _ensure_pdf():
    if PDF.exists():
        return PDF
    if SRC.exists():
        PDF.write_bytes(SRC.read_bytes())
        return PDF
    return None


def test_chiba_jido_columns_from_pdf():
    pdf = _ensure_pdf()
    if not pdf:
        print("test_chiba_jido_columns_from_pdf: SKIPPED (no pdf)")
        return
    lines = eng._hai_lines_from_pdf(str(pdf))
    assert eng._looks_like_chiba_jido(lines, "千葉自動発注書")
    rows = eng._extract_chiba_jido_rows(lines)
    assert rows is not None
    assert rows[0] == ["品目", "単位", "月", "火", "水", "木", "金", "土"]
    body = {r[0]: r for r in rows[1:]}
    # 休止 rows dropped
    assert "大根" not in body
    assert "スイスチャード" not in body
    assert "ほうれん草" not in body
    assert "キャベツ" not in body
    # Hotel blank sub-rows dropped
    assert not any("ホテル" in name for name in body)
    # Active order rows
    mizuna = body["赤からし水菜"]
    assert mizuna[1] == "PC"
    assert mizuna[2:] == ["10", "10", "", "10", "10", "10"]
    koedo = body["小江戸菜"]
    assert koedo[1] == "PC"
    assert koedo[2:] == ["15", "15", "", "15", "15", "15"]
    print("test_chiba_jido_columns_from_pdf: PASSED")


def test_chiba_jido_attach_does_not_use_format_a():
    pdf = _ensure_pdf()
    if not pdf:
        print("test_chiba_jido_attach_does_not_use_format_a: SKIPPED (no pdf)")
        return
    lines = eng._hai_lines_from_pdf(str(pdf))
    out = {
        "fused_text": "千葉自動発注書 葛西産直ファーム",
        "paddle": {"full_text": "", "lines": lines},
        "_hai_pdf": str(pdf),
        "custom_sheets": [],
    }
    eng._attach_chiba_gunma_sheet(out, {"code": "chiba santoku", "name_ja": "千葉_群馬週間発注書"})
    assert out.get("chiba_gunma_extracted_rows")
    assert out["custom_sheets"][0]["rows"][0] == ["品目", "単位", "月", "火", "水", "木", "金", "土"]
    assert out["custom_sheets"][0]["name"] == "千葉自動発注書 OCR"
    # Must not invent 産地/規格 header row
    assert out["custom_sheets"][0]["rows"][0][0] != "商品名"
    print("test_chiba_jido_attach_does_not_use_format_a: PASSED")


def test_format_a_detector_rejects_jido_false_positive():
    # Format A sample text should not look like jido.
    assert not eng._looks_like_chiba_jido([], "商品名 産地 規格 11/9（日） 総計 ピノファーム")
    print("test_format_a_detector_rejects_jido_false_positive: PASSED")


if __name__ == "__main__":
    test_chiba_jido_columns_from_pdf()
    test_chiba_jido_attach_does_not_use_format_a()
    test_format_a_detector_rejects_jido_false_positive()
    print("ALL CHIBA JIDO TESTS PASSED")
