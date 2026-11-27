"""なのはな Excel: 注文No|商品名|規格容量|納入価格|date|C / P|総数."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng

XLSX = ROOT / "uploads" / "e0c70f6c-07f0-424d-8251-7623233c8f3c.xlsx"


def test_nanohana_extract_from_upload():
    if not XLSX.exists():
        print("test_nanohana_extract_from_upload: SKIPPED (no xlsx)")
        return
    out = eng._excel_process(str(XLSX), client_data={"id": 11, "code": "nanohana", "name_ja": "なのはな"})
    rows = out["custom_sheets"][0]["rows"]
    assert rows[0] == ["注文No", "商品名", "規格容量", "納入価格", "date", "C / P", "総数"]
    body = {r[0]: r for r in rows[1:]}
    assert "646" in body
    assert body["646"][1] == "有機じゃが芋"
    assert body["646"][2] == "600g"
    assert body["646"][3] in ("230", "230.0")
    assert body["646"][4] == "11/2"
    assert body["646"][5] == "/ 10"
    assert body["646"][6] == "10"
    assert "199101" in body
    assert body["199101"][1].startswith("長ねぎ")
    assert body["199101"][6] == "14"
    # Empty date bands must not duplicate rows
    assert len(rows) == 1 + 18
    assert out.get("nanohana_extracted_rows")
    assert out["nanohana_extracted_rows"][0]["注文No"] == "646"
    print("test_nanohana_extract_from_upload: PASSED")


if __name__ == "__main__":
    test_nanohana_extract_from_upload()
    print("ALL NANOHANA TESTS PASSED")
