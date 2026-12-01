"""
Per-client OCR routing — exact `code` only when a client is selected.

Dropdown codes (UI):
  national, props_japan, rosen, worlddelica, greenwald, santoku,
  haibukiya, sanchoku, joso, fusui_project, chiba_auto

Profiles:
  haibukiya_layout — haibukiya + national (shared 品目…備考 + date/変更 sheet)
  wald             — worlddelica
  greenwald        — greenwald (商品名|規格|入数|ケース数|価格CS|合計)
  santoku          — santoku (商品名|産地|規格|MM/DD…|総計)
  chiba_auto       — chiba_auto (品目|単位|MM/DD weekdays|総計) — 千葉自動発注書
  rosen            — rosen (商品コード|商品名|入り数|原価|総数|dates; skip 特売/金額)
  joso             — joso
  fusui            — fusui_project (商品コード|商品名|規格数量|C/S入数|数量|単価|金額)
  generic          — everyone else (no custom extractor)

Never invent layouts for generic clients. Fuzzy name matching is only used
when no client code is selected (legacy unassigned scans).
"""
from __future__ import annotations

from typing import Optional

# Exact UI / DB codes → extractor profile key.
CLIENT_OCR_PROFILES: dict[str, str] = {
    "haibukiya": "haibukiya_layout",
    "national": "haibukiya_layout",
    "national_azabu": "haibukiya_layout",
    "worlddelica": "wald",  # ワールドデリカ weekly-sheet OCR
    "greenwald": "greenwald",  # グリーンワルド様 order sheet
    "santoku": "santoku",  # 三徳 weekly sheet
    "chiba_auto": "chiba_auto",  # 千葉自動発注書 (品目|単位|dates|総計)
    "rosen": "rosen",
    "joso": "joso",
    "jososeikyo": "joso",
    # Explicit generic — listed so tests/docs stay complete.
    "props_japan": "generic",
    "sanchoku": "generic",
    "fusui_project": "fusui",
    "nanohana": "nanohana",
}

KNOWN_CLIENT_CODES = frozenset(CLIENT_OCR_PROFILES.keys())


def normalize_client_code(client_data: Optional[dict]) -> str:
    if not isinstance(client_data, dict):
        return ""
    return str(client_data.get("code") or "").lower().strip()


def client_ocr_profile(client_data: Optional[dict]) -> str:
    """
    Return extractor profile for a selected client.
    Empty client → "" (caller may use text heuristics).
    Unknown code → "generic".
    """
    code = normalize_client_code(client_data)
    if not code:
        return ""
    return CLIENT_OCR_PROFILES.get(code, "generic")


def profile_for_code(code: str) -> str:
    c = (code or "").lower().strip()
    if not c:
        return ""
    return CLIENT_OCR_PROFILES.get(c, "generic")
