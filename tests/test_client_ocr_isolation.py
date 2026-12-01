"""Prove each dropdown client's OCR rules do not fire for another client."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import client_ocr
from backend import ocr_engine as eng
from backend import database as db


DROPDOWN_CODES = [
    "national",
    "props_japan",
    "rosen",
    "worlddelica",
    "greenwald",
    "santoku",
    "haibukiya",
    "sanchoku",
    "joso",
    "fusui_project",
    "chiba_auto",
]

EXPECTED_PROFILES = {
    "national": "haibukiya_layout",
    "props_japan": "generic",
    "rosen": "rosen",
    "worlddelica": "wald",
    "greenwald": "greenwald",
    "santoku": "santoku",
    "haibukiya": "haibukiya_layout",
    "sanchoku": "generic",
    "joso": "joso",
    "fusui_project": "fusui",
    "chiba_auto": "chiba_auto",
}


def _empty_output() -> dict:
    return {
        "fused_text": "発注書 テスト",
        "paddle": {"full_text": "発注書 テスト", "lines": []},
        "custom_sheets": [],
    }


def test_profile_map_matches_dropdown():
    for code in DROPDOWN_CODES:
        assert code in client_ocr.CLIENT_OCR_PROFILES, f"missing profile for {code}"
        assert client_ocr.profile_for_code(code) == EXPECTED_PROFILES[code], code
    assert client_ocr.profile_for_code("worlddelica") == "wald"
    assert client_ocr.profile_for_code("greenwald") == "greenwald"
    assert client_ocr.profile_for_code("santoku") == "santoku"
    # Retired ワルドデリカ master must not keep a Wald profile.
    assert "wald_delica" not in client_ocr.CLIENT_OCR_PROFILES
    assert client_ocr.profile_for_code("wald_delica") == "generic"
    assert client_ocr.profile_for_code("chiba santoku") == "generic"
    assert client_ocr.profile_for_code("chiba_auto") == "chiba_auto"
    print("test_profile_map_matches_dropdown: PASSED")


def test_is_client_helpers_are_code_exact():
    assert eng._is_wald_client({"code": "worlddelica", "name_ja": "ワールドデリカ"})
    assert not eng._is_wald_client({"code": "wald_delica", "name_ja": "ワルドデリカ"})
    assert not eng._is_wald_client({"code": "greenwald", "name_ja": "グリーンワルド様"})
    assert not eng._is_wald_client({"code": "national", "name_ja": "ナショナル麻布"})

    assert eng._is_greenwald_client({"code": "greenwald", "name_ja": "グリーンワルド様"})
    assert not eng._is_greenwald_client({"code": "worlddelica"})

    assert eng._is_santoku_client({"code": "santoku", "name_ja": "三徳"})
    assert not eng._is_santoku_client({"code": "chiba santoku", "name_ja": "千葉_群馬週間発注書"})
    assert not eng._is_santoku_client({"code": "chiba_auto", "name_ja": "千葉自動発注書"})
    assert not eng._is_santoku_client({"code": "greenwald"})
    assert eng._is_chiba_auto_client({"code": "chiba_auto", "name_ja": "千葉自動発注書"})
    assert not eng._is_chiba_auto_client({"code": "chiba santoku"})

    assert eng._is_haibukiya_client({"code": "haibukiya"})
    assert eng._is_haibukiya_client({"code": "national"})

    assert eng._is_rosen_client({"code": "rosen"})
    assert not eng._is_rosen_client({"code": "haibukiya"})

    assert eng._is_joso_client({"code": "joso"})
    print("test_is_client_helpers_are_code_exact: PASSED")


def test_router_runs_only_matching_profile():
    """Selected generic clients must not receive custom sheets from other extractors."""
    for code in ("props_japan", "sanchoku", "fusui_project"):
        out = _empty_output()
        # Seed text that would tempt every heuristic.
        out["fused_text"] = "灰吹屋 ワールドデリカ 常総生協 ローゼン 品目 JAN 栽培 デリカフーズ 商品名 日曜日"
        out["paddle"]["full_text"] = out["fused_text"]
        eng._attach_client_specific_sheets(out, {"code": code, "name_ja": code})
        assert "wald_extracted_rows" not in out, code
        assert "greenwald_extracted_rows" not in out, code
        assert "santoku_extracted_rows" not in out, code
        assert "haibukiya_extracted_rows" not in out, code
        assert "rosen_extracted_rows" not in out, code
        sheets = out.get("custom_sheets") or []
        assert not any("OCR" in str(s.get("name") or "") for s in sheets), (code, sheets)

    # Rosen selected → only Rosen path (empty lines → no sheet, but no other extractors).
    out = _empty_output()
    out["fused_text"] = "ローゼン 灰吹屋 ワールドデリカ グリーンワルド 三徳"
    eng._attach_client_specific_sheets(out, {"code": "rosen", "name_ja": "ローゼン"})
    assert "haibukiya_extracted_rows" not in out
    assert "wald_extracted_rows" not in out
    assert "greenwald_extracted_rows" not in out
    assert "santoku_extracted_rows" not in out
    print("test_router_runs_only_matching_profile: PASSED")


def test_db_helpers_match_profiles():
    assert db._client_is_wald({"code": "worlddelica"})
    assert not db._client_is_wald({"code": "wald_delica"})
    assert db._client_is_greenwald({"code": "greenwald"})
    assert not db._client_is_greenwald({"code": "worlddelica"})
    assert db._client_is_santoku({"code": "santoku"})
    assert not db._client_is_santoku({"code": "chiba santoku"})
    assert db._client_is_chiba_auto({"code": "chiba_auto"})
    assert not db._client_is_chiba_auto({"code": "chiba santoku"})
    assert db._client_is_haibukiya({"code": "national"})
    assert db._client_is_haibukiya({"code": "haibukiya"})
    assert db._client_is_rosen({"code": "rosen"})
    print("test_db_helpers_match_profiles: PASSED")


def test_should_extract_respects_selected_client():
    # Selected wrong client → False even if text looks like the form.
    text = "灰吹屋 品目 JAN 栽培区分 ワールドデリカ デリカフーズ 商品名 日曜日 ローゼン 入り数 原価 グリーンワルド ケース数 価格 三徳"
    assert not eng._should_extract_haibukiya({"code": "rosen"}, text)
    assert not eng._should_extract_wald({"code": "rosen"}, text)
    assert not eng._should_extract_greenwald({"code": "rosen"}, text)
    assert not eng._should_extract_santoku({"code": "rosen"}, text)
    assert eng._should_extract_haibukiya({"code": "haibukiya"}, text)
    assert eng._should_extract_wald({"code": "worlddelica"}, text)
    assert not eng._should_extract_wald({"code": "wald_delica"}, text)
    assert eng._should_extract_greenwald({"code": "greenwald"}, text)
    assert not eng._should_extract_greenwald({"code": "worlddelica"}, text)
    assert eng._should_extract_santoku({"code": "santoku"}, text)
    assert not eng._should_extract_santoku({"code": "chiba santoku"}, text)
    assert eng._should_extract_rosen({"code": "rosen"}, text)
    assert not eng._should_extract_rosen({"code": "haibukiya"}, text)
    assert eng._should_extract_chiba_auto({"code": "chiba_auto"}, "千葉自動発注書 品目")
    assert not eng._should_extract_chiba_auto({"code": "santoku"}, "千葉自動発注書 品目")
    print("test_should_extract_respects_selected_client: PASSED")


if __name__ == "__main__":
    test_profile_map_matches_dropdown()
    test_is_client_helpers_are_code_exact()
    test_router_runs_only_matching_profile()
    test_db_helpers_match_profiles()
    test_should_extract_respects_selected_client()
    print("ALL CLIENT OCR ISOLATION TESTS PASSED")
