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
    "greenwald",
    "national",
    "props_japan",
    "rosen",
    "wald_delica",
    "haibukiya",
    "sanchoku",
    "joso",
    "fusui_project",
    "nanohana",
]

EXPECTED_PROFILES = {
    "greenwald": "generic",
    "national": "haibukiya_layout",
    "props_japan": "generic",
    "rosen": "rosen",
    "wald_delica": "wald",
    "haibukiya": "haibukiya_layout",
    "sanchoku": "generic",
    "joso": "joso",
    "fusui_project": "generic",
    "nanohana": "generic",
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
    # greenwald must never be wald
    assert client_ocr.profile_for_code("greenwald") == "generic"
    assert client_ocr.profile_for_code("wald_delica") == "wald"
    print("test_profile_map_matches_dropdown: PASSED")


def test_is_client_helpers_are_code_exact():
    assert eng._is_wald_client({"code": "wald_delica", "name_ja": "ワルドデリカ"})
    assert not eng._is_wald_client({"code": "greenwald", "name_ja": "グリーンワルド"})

    assert eng._is_haibukiya_client({"code": "haibukiya"})
    assert eng._is_haibukiya_client({"code": "national"})
    assert not eng._is_haibukiya_client({"code": "greenwald", "name_ja": "ナショナルっぽい名前"})

    assert eng._is_rosen_client({"code": "rosen"})
    assert not eng._is_rosen_client({"code": "greenwald"})

    assert eng._is_joso_client({"code": "joso"})
    print("test_is_client_helpers_are_code_exact: PASSED")


def test_router_runs_only_matching_profile():
    """Selected generic clients must not receive custom sheets from other extractors."""
    for code in ("greenwald", "props_japan", "sanchoku", "fusui_project", "nanohana"):
        out = _empty_output()
        # Seed text that would tempt every heuristic.
        out["fused_text"] = "灰吹屋 ワルドデリカ 常総生協 ローゼン 品目 JAN 栽培 デリカフーズ 商品名 日曜日"
        out["paddle"]["full_text"] = out["fused_text"]
        eng._attach_client_specific_sheets(out, {"code": code, "name_ja": code})
        assert "wald_extracted_rows" not in out, code
        assert "haibukiya_extracted_rows" not in out, code
        assert "rosen_extracted_rows" not in out, code
        sheets = out.get("custom_sheets") or []
        assert not any("OCR" in str(s.get("name") or "") for s in sheets), (code, sheets)

    # Rosen selected → only Rosen path (empty lines → no sheet, but no other extractors).
    out = _empty_output()
    out["fused_text"] = "ローゼン 灰吹屋 ワルドデリカ"
    eng._attach_client_specific_sheets(out, {"code": "rosen", "name_ja": "ローゼン"})
    assert "haibukiya_extracted_rows" not in out
    assert "wald_extracted_rows" not in out
    print("test_router_runs_only_matching_profile: PASSED")


def test_db_helpers_match_profiles():
    assert db._client_is_wald({"code": "wald_delica"})
    assert not db._client_is_wald({"code": "greenwald"})
    assert db._client_is_haibukiya({"code": "national"})
    assert db._client_is_haibukiya({"code": "haibukiya"})
    assert db._client_is_rosen({"code": "rosen"})
    print("test_db_helpers_match_profiles: PASSED")


def test_should_extract_respects_selected_client():
    # Selected wrong client → False even if text looks like the form.
    text = "灰吹屋 品目 JAN 栽培区分 ワルドデリカ デリカフーズ 商品名 日曜日 ローゼン 入り数 原価"
    assert not eng._should_extract_haibukiya({"code": "rosen"}, text)
    assert not eng._should_extract_wald({"code": "rosen"}, text)
    assert eng._should_extract_haibukiya({"code": "haibukiya"}, text)
    assert eng._should_extract_wald({"code": "wald_delica"}, text)
    assert not eng._should_extract_wald({"code": "greenwald"}, text)
    assert eng._should_extract_rosen({"code": "rosen"}, text)
    assert not eng._should_extract_rosen({"code": "haibukiya"}, text)
    print("test_should_extract_respects_selected_client: PASSED")


if __name__ == "__main__":
    test_profile_map_matches_dropdown()
    test_is_client_helpers_are_code_exact()
    test_router_runs_only_matching_profile()
    test_db_helpers_match_profiles()
    test_should_extract_respects_selected_client()
    print("ALL CLIENT OCR ISOLATION TESTS PASSED")
