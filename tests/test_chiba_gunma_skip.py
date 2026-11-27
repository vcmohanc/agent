"""千葉_群馬: rows with 休止 in date/qty cells must be dropped."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import ocr_engine as eng


def test_chiba_gunma_should_skip_kyushi():
    assert eng._chiba_gunma_should_skip_row(["大根", "千葉", "CS", "休止", "", "0"]) is True
    assert eng._chiba_gunma_should_skip_row(["有機ケール", "群馬", "", "30", "休止", "20"]) is True
    assert eng._chiba_gunma_should_skip_row(["箱休止", "", "", "", "", ""]) is True
    assert eng._chiba_gunma_should_skip_row(["赤からし水菜", "千葉", "PC", "10", "10", "50"]) is False
    print("test_chiba_gunma_should_skip_kyushi: PASSED")


def test_chiba_gunma_docling_drops_kyushi_rows():
    output = {
        "tables": [{
            "data": [
                ["商品名", "産地", "規格", "11/9（月）", "11/10（火）", "11/11（水）", "総計"],
                ["大根", "千葉", "CS", "休止", "", "", "0"],
                ["赤からし水菜", "千葉", "PC", "10", "10", "10", "30"],
                ["ほうれん草", "群馬", "PC", "休止", "休止", "", "0"],
            ]
        }]
    }
    rows = eng._chiba_gunma_from_docling(output)
    assert rows is not None
    names = [r[0] for r in rows[1:]]
    assert "赤からし水菜" in names
    assert "大根" not in names
    assert "ほうれん草" not in names
    print("test_chiba_gunma_docling_drops_kyushi_rows: PASSED")


if __name__ == "__main__":
    test_chiba_gunma_should_skip_kyushi()
    test_chiba_gunma_docling_drops_kyushi_rows()
    print("ALL CHIBA_GUNMA SKIP TESTS PASSED")
