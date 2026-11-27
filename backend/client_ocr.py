"""
Per-client OCR routing — exact `code` only when a client is selected.

Dropdown codes (UI):
  greenwald, national, props_japan, rosen, wald_delica, haibukiya,
  sanchoku, joso, fusui_project

Profiles:
  haibukiya_layout — haibukiya + national (shared 品目…備考 + date/変更 sheet)
  wald             — wald_delica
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
    "wald_delica": "wald",
    "worlddelica": "wald",  # alias only; not in dropdown
    "rosen": "rosen",
    "joso": "joso",
    "jososeikyo": "joso",
    # Explicit generic — listed so tests/docs stay complete.
    "greenwald": "generic",
    "props_japan": "generic",
    "sanchoku": "generic",
    "fusui_project": "fusui",
    "chiba santoku": "chiba_gunma",
    "chiba_gunma":   "chiba_gunma",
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
