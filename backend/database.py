"""
MySQL database layer for the OCR web app.
Database: ocrdatabasedb (localhost)

Tables created automatically on startup:
  - ocr_clients     : master list of clients/companies (seeded on init)
  - ocr_jobs        : one row per OCR job, stores metadata + fused text + client_id FK
  - ocr_job_engines : per-engine sub-results (paddle / docling / deepseek)
  - ocr_tables      : extracted tables from Docling
  - order_items_*   : one permanent product-line table per client (decoupled from ocr_jobs deletion)
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional

import mysql.connector
from mysql.connector import pooling

from backend import order_items as order_items_mod

logger = logging.getLogger(__name__)

# Known insecure default used only for local/dev when ADMIN_PASSWORD is unset.
_INSECURE_DEFAULT_ADMIN_PASSWORD = "Narita@2026!"


class ConfigurationError(RuntimeError):
    """Fatal misconfiguration that must abort process startup (do not swallow)."""


# Master client list seeded into `ocr_clients`
CLIENTS_SEED = [
    {
        "code": "national",
        "name_ja": "ナショナル麻布",
        "name_en": "National Azabu",
        "keywords": "ナショナル麻布株式会社,ナショナル麻布,ナショナル,national azabu,national_azabu,national",
    },
    {
        "code": "props_japan",
        "name_ja": "プロップスジャパン",
        "name_en": "Props Japan",
        "keywords": "プロップスジャパン,プロップス,props japan,propsjapan,props_japan",
    },
    {
        "code": "rosen",
        "name_ja": "ローゼン",
        "name_en": "Rosen",
        "keywords": "ローゼン,口ーゼン,相鉄ローゼン,相鉄口ーゼン,rosen,sotetsu",
    },
    {
        "code": "worlddelica",
        "name_ja": "ワールドデリカ",
        "name_en": "World Delica",
        "keywords": "ワールドデリカ,株式会社ワールドデリカ,world delica,worlddelica",
    },
    {
        "code": "greenwald",
        "name_ja": "グリーンワルド様",
        "name_en": "Greenwald",
        "keywords": "グリーンワルド様,グリーンワルド,greenwald,g-world,価格（CS）,ケース数",
    },
    {
        "code": "santoku",
        "name_ja": "三徳",
        "name_en": "Santoku",
        "keywords": "三徳,株式会社三徳,㈱三徳,santoku",
    },
    {
        "code": "haibukiya",
        "name_ja": "灰吹屋",
        "name_en": "Haibukiya",
        "keywords": "灰吹屋,haibukiya",
    },
    {
        "code": "sanchoku",
        "name_ja": "産直",
        "name_en": "Sanchoku",
        "keywords": "産直,sanchoku",
    },
    {
        "code": "joso",
        "name_ja": "常総",
        "name_en": "Joso",
        "keywords": "常総,常総生協,joso",
    },
    {
        "code": "fusui_project",
        "name_ja": "風水プロジェクト",
        "name_en": "Fusui Project",
        "keywords": "風水プロジェクト,風水,fusui project,fusuiproject,fusui_project,fusui",
    },
    {
        "code": "nanohana",
        "name_ja": "なのはな生活協同組合",
        "name_en": "Nanohana Coop",
        "keywords": "なのはな,菜の花,nanohana,なのはな生活協同組合",
    },
    {
        "code": "chiba_auto",
        "name_ja": "千葉自動発注書",
        "name_en": "Chiba Auto Order",
        "keywords": "千葉自動発注書,千葉成田センター,葛西産直ファーム,chiba_auto,chiba auto",
    },
]

# Each seeded client gets a dedicated order_items_<code> product-line table.
ORDER_ITEMS_SEED_CODES = [c["code"] for c in CLIENTS_SEED]

# ---------------------------------------------------------------------------
# Config — override via environment variables or .env
# ---------------------------------------------------------------------------
DB_CONFIG = {
    "host":     os.getenv("MYSQL_HOST",     "127.0.0.1"),
    "port":     int(os.getenv("MYSQL_PORT", "3306")),
    "user":     os.getenv("MYSQL_USER",     "root"),
    "password": os.getenv("MYSQL_PASSWORD", ""),
    "database": os.getenv("MYSQL_DATABASE", "ocrdatabasedb"),
    "charset":  "utf8mb4",
    "use_unicode": True,
    "autocommit": False,
    "ssl_disabled": os.getenv("MYSQL_SSL_DISABLED", "true").lower() in ("1", "true", "yes"),
    "connection_timeout": 5,
}

# ---------------------------------------------------------------------------
# Connection pool (created once at startup; retried lazily on first use)
# ---------------------------------------------------------------------------
_pool: Optional[pooling.MySQLConnectionPool] = None
_last_connect_attempt: float = 0.0
_RECONNECT_COOLDOWN = 15.0  # seconds between auto-reconnect attempts


def init_db() -> bool:
    """
    Create connection pool + ensure the target database and all tables exist.
    Returns True on success, False if MySQL is unreachable (app still works
    without DB — results stay in memory only).
    """
    global _pool
    try:
        # 1. Connect WITHOUT specifying the database to create it if missing
        bootstrap_cfg = {k: v for k, v in DB_CONFIG.items() if k != "database"}
        con = mysql.connector.connect(**bootstrap_cfg)
        cur = con.cursor()
        cur.execute(
            f"CREATE DATABASE IF NOT EXISTS `{DB_CONFIG['database']}` "
            f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        con.commit()
        cur.close()
        con.close()

        # 2. Create the pool against the real database
        _pool = pooling.MySQLConnectionPool(
            pool_name="ocr_pool",
            pool_size=5,
            pool_reset_session=True,
            **DB_CONFIG,
        )

        # 3. Create tables + migrate
        _create_tables()
        _migrate()
        logger.info("MySQL connected → database '%s'", DB_CONFIG["database"])
        return True

    except ConfigurationError:
        _pool = None
        raise
    except Exception as exc:
        logger.warning("MySQL unavailable — running without persistence: %s", exc)
        _pool = None
        return False


@contextmanager
def _get_connection():
    """Yield a pooled connection; roll back on error, always return to pool."""
    if _pool is None:
        raise RuntimeError("Database pool not initialised")
    con = _pool.get_connection()
    try:
        con.ping(reconnect=True, attempts=3, delay=1)
    except Exception as exc:
        logger.debug("Database ping reconnect check failed: %s", exc)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def is_connected() -> bool:
    global _last_connect_attempt
    if _pool is not None:
        return True
    # Lazy reconnect: try once every _RECONNECT_COOLDOWN seconds
    if time.time() - _last_connect_attempt >= _RECONNECT_COOLDOWN:
        _last_connect_attempt = time.time()
        init_db()
    return _pool is not None


# ---------------------------------------------------------------------------
# DDL — table creation
# ---------------------------------------------------------------------------

def _create_tables():
    ddl = [
        # Clients / customers master table
        """
        CREATE TABLE IF NOT EXISTS ocr_clients (
            id              INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            code            VARCHAR(64)  NOT NULL UNIQUE,
            name_ja         VARCHAR(128) NOT NULL,
            name_en         VARCHAR(128) NOT NULL,
            keywords        TEXT         NULL,
            header_row      INT UNSIGNED NULL DEFAULT 1,
            heading_columns TEXT         NULL,
            created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Main jobs table
        """
        CREATE TABLE IF NOT EXISTS ocr_jobs (
            id               INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            job_id           VARCHAR(36)   NOT NULL UNIQUE,
            filename         VARCHAR(512)  NOT NULL,
            engine_requested VARCHAR(64)   NOT NULL DEFAULT 'all',
            client_id        INT UNSIGNED  NULL,
            status           ENUM('queued','processing','done','error') NOT NULL DEFAULT 'queued',
            primary_engine   VARCHAR(64)   NULL,
            fused_text       LONGTEXT      NULL,
            confidence_avg   FLOAT         NULL,
            processing_time_s FLOAT        NULL,
            page_count       INT UNSIGNED  NULL,
            result_json      LONGTEXT      NULL,
            error_message    TEXT          NULL,
            created_at       DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at       DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
                                           ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_status  (status),
            INDEX idx_created (created_at),
            INDEX idx_client  (client_id),
            CONSTRAINT fk_job_client FOREIGN KEY (client_id)
                REFERENCES ocr_clients (id) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Per-engine sub-results
        """
        CREATE TABLE IF NOT EXISTS ocr_job_engines (
            id         INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            job_id     VARCHAR(36)  NOT NULL,
            engine     VARCHAR(32)  NOT NULL,
            full_text  LONGTEXT     NULL,
            markdown   LONGTEXT     NULL,
            line_count INT          NULL,
            confidence_avg FLOAT    NULL,
            raw_json   JSON         NULL,
            created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_job (job_id),
            CONSTRAINT fk_engine_job FOREIGN KEY (job_id)
                REFERENCES ocr_jobs (job_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Tables extracted by Docling
        """
        CREATE TABLE IF NOT EXISTS ocr_tables (
            id         INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            job_id     VARCHAR(36)  NOT NULL,
            tbl_index  INT          NOT NULL DEFAULT 0,
            caption    TEXT         NULL,
            markdown   LONGTEXT     NULL,
            shape_rows INT          NULL,
            shape_cols INT          NULL,
            data_json  JSON         NULL,
            created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_job (job_id),
            CONSTRAINT fk_table_job FOREIGN KEY (job_id)
                REFERENCES ocr_jobs (job_id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Authentication: Users table
        """
        CREATE TABLE IF NOT EXISTS ocr_users (
            id              INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            username        VARCHAR(64)  NOT NULL UNIQUE,
            display_name    VARCHAR(128) NOT NULL DEFAULT '',
            role            ENUM('admin','user') NOT NULL DEFAULT 'user',
            password_hash   VARCHAR(255) NOT NULL,
            is_active       TINYINT(1)   NOT NULL DEFAULT 1,
            failed_attempts INT UNSIGNED NOT NULL DEFAULT 0,
            locked_until    DATETIME     NULL,
            last_login_at   DATETIME     NULL,
            created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_username (username)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Authentication: Server-side Sessions table (stores SHA-256 hash of cookie token)
        """
        CREATE TABLE IF NOT EXISTS ocr_sessions (
            id         INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            token_hash CHAR(64)     NOT NULL UNIQUE,
            user_id    INT UNSIGNED NOT NULL,
            ip_address VARCHAR(64)  NULL,
            user_agent VARCHAR(255) NULL,
            expires_at DATETIME     NOT NULL,
            created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_token_hash (token_hash),
            INDEX idx_expires    (expires_at),
            CONSTRAINT fk_session_user FOREIGN KEY (user_id)
                REFERENCES ocr_users (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
        # Dynamic runtime & security settings (everything except MySQL bootstrap credentials)
        """
        CREATE TABLE IF NOT EXISTS ocr_settings (
            setting_key   VARCHAR(100) PRIMARY KEY,
            setting_value TEXT         NOT NULL,
            value_type    VARCHAR(20)  NOT NULL DEFAULT 'string',
            category      VARCHAR(50)  NOT NULL DEFAULT 'general',
            description   VARCHAR(255) NOT NULL DEFAULT '',
            is_secret     TINYINT(1)   NOT NULL DEFAULT 0,
            updated_by    VARCHAR(100) NOT NULL DEFAULT 'system',
            updated_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """,
    ]
    with _get_connection() as con:
        cur = con.cursor()
        for stmt in ddl:
            cur.execute(stmt)
        _seed_default_admin(cur)
        _seed_default_settings(cur)
        cur.close()


# ---------------------------------------------------------------------------
# Client lookup & auto-detection
# ---------------------------------------------------------------------------

def _normalize_text(s: str) -> str:
    """Normalize full-width/half-width characters and lowercase for matching."""
    return unicodedata.normalize("NFKC", s or "").lower()


def _strip_spaces(s: str) -> str:
    """Strip whitespace, underscores, and hyphens from normalized string for flexible matching."""
    return re.sub(r"[\s_\-]+", "", _normalize_text(s))


def _parse_keywords_list(raw_kw_str: str) -> list[str]:
    """Parse comma/newline/tab-separated keywords, trimming whitespace."""
    if not raw_kw_str:
        return []
    parts = re.split(r"[,、\n\r\t;]+", str(raw_kw_str))
    result = []
    seen = set()
    for p in parts:
        token = p.strip()
        if token and token not in seen:
            seen.add(token)
            result.append(token)
    return result


# ---------------------------------------------------------------------------
# Client-aware structured extraction helpers
# ---------------------------------------------------------------------------

def _nc(s) -> str:
    """Normalize cell text: full→half width, lowercase, strip spaces."""
    return unicodedata.normalize("NFKC", str(s or "")).strip().lower()


_DATE_HDR_RE = re.compile(
    r"(\d{1,2})\s*[\/\.月\-]\s*(\d{1,2})\s*日?\s*[（(]?\s*([月火水木金土日])?[）)]?\s*(変更)?"
)


def _date_header_parts(text: str) -> Optional[tuple]:
    """Return (month, day, dow, is_change) when text looks like a delivery-date header."""
    s = _nc(text)
    if not s:
        return None
    m = _DATE_HDR_RE.fullmatch(s)
    if not m:
        # bare （月） / （月）変更
        m2 = re.fullmatch(r"[（(]?([月火水木金土日])[）)]?(変更)?", s)
        if m2:
            return (None, None, m2.group(1), bool(m2.group(2)))
        return None
    return (
        int(m.group(1)),
        int(m.group(2)),
        m.group(3),
        bool(m.group(4)),
    )


def _col_match_score(cell_text: str, col_name: str) -> float:
    """Return 0–1 similarity between a cell text and a column name.

    Short labels such as 産地 must not steal longer headers that merely
    contain them (備考・今週の産地状況). Different calendar weeks
    (11/9（月） vs 10/12（月）) must not match via character-set overlap.
    """
    nc = _nc(cell_text)
    ncol = _nc(col_name)
    if not nc or not ncol:
        return 0.0
    if nc == ncol:
        return 1.0

    # Delivery-date headers: match by weekday + 変更, never by digit soup.
    d_cell = _date_header_parts(cell_text)
    d_col = _date_header_parts(col_name)
    if d_cell and d_col:
        if d_cell[3] != d_col[3]:
            return 0.0
        if d_cell[0] and d_col[0] and d_cell[1] and d_col[1]:
            if d_cell[0] == d_col[0] and d_cell[1] == d_col[1]:
                return 1.0 if (d_cell[2] or "") == (d_col[2] or "") else 0.95
        if d_cell[2] and d_col[2] and d_cell[2] == d_col[2]:
            return 0.9  # same weekday in a different week
        return 0.0

    if ncol in nc or nc in ncol:
        shorter, longer = (ncol, nc) if len(ncol) <= len(nc) else (nc, ncol)
        # Require the shorter token to cover a meaningful share of the longer one.
        if len(shorter) <= 2 and shorter not in (longer[: len(shorter)], longer[-len(shorter) :]):
            return 0.0
        ratio = len(shorter) / max(len(longer), 1)
        if ratio < 0.45:
            return 0.25
        return 0.75
    # Character-set overlap — skip when either side is a date header
    if d_cell or d_col:
        return 0.0
    nc_set = set(nc)
    ncol_set = set(ncol)
    overlap = len(nc_set & ncol_set)
    if overlap == 0 or len(ncol_set) < 2:
        return 0.0
    return min(overlap / len(ncol_set), 1.0) * 0.5


def _row_header_score(row_cells: list, heading_cols: list) -> float:
    """Score 0–1: fraction of heading_cols that have a matching cell in this row."""
    if not row_cells or not heading_cols:
        return 0.0
    matched = sum(
        1 for col in heading_cols
        if max((_col_match_score(cell, col) for cell in row_cells), default=0.0) >= 0.5
    )
    return matched / len(heading_cols)


def _find_header_row_index(rows: list, heading_cols: list, hint_idx: int = 0) -> int:
    """
    Return the 0-based row index that best matches heading_cols using fuzzy scoring.
    Searches a window around hint_idx first, then falls back to the full table.
    Returns -1 when no row scores ≥ 0.3.
    """
    if not rows or not heading_cols:
        return -1

    def _score(i):
        row = rows[i]
        if not isinstance(row, (list, tuple)):
            return 0.0
        return _row_header_score([str(c) for c in row if c is not None], heading_cols)

    best_score, best_idx = 0.0, -1
    # Prioritise rows near the hint
    window = list(range(max(0, hint_idx - 2), min(len(rows), hint_idx + 12)))
    remaining = [i for i in range(len(rows)) if i not in window]
    for i in window + remaining:
        s = _score(i)
        if s > best_score:
            best_score, best_idx = s, i
    return best_idx if best_score >= 0.3 else -1


def _build_col_mapping(actual_header: list, client_cols: list) -> dict:
    """
    Map each index in actual_header to the best-matching client column name.
    Returns {actual_col_index: client_col_name}.
    """
    used: set[str] = set()
    col_map: dict[int, str] = {}
    for ci, cell in enumerate(actual_header):
        best_score, best_col = 0.0, None
        for client_col in client_cols:
            if client_col in used:
                continue
            score = _col_match_score(str(cell), client_col)
            if score > best_score:
                best_score, best_col = score, client_col
        if best_score >= 0.3 and best_col:
            col_map[ci] = best_col
            used.add(best_col)
        else:
            col_map[ci] = str(cell) if str(cell).strip() else f"列{ci + 1}"
    return col_map


def _extract_aligned_data_from_rows(
    rows_2d: list,
    client_cols: list,
    header_row_hint: int = 0,
) -> tuple[int, list[dict]]:
    """
    Find the header row in rows_2d using client_cols, then extract subsequent
    data rows as list[dict] keyed by client column names.
    Returns (header_row_index_found, extracted_rows).  header_row_index == -1 means not found.
    """
    if not rows_2d or not client_cols:
        return -1, []

    header_idx = _find_header_row_index(rows_2d, client_cols, header_row_hint)
    if header_idx < 0:
        return -1, []

    actual_header = [str(c) for c in rows_2d[header_idx] if c is not None]
    col_map = _build_col_mapping(actual_header, client_cols)

    extracted: list[dict] = []
    for row in rows_2d[header_idx + 1:]:
        if not isinstance(row, (list, tuple)):
            continue
        cells = [str(c) if c is not None else "" for c in row]
        row_dict: dict[str, str] = {}
        for ci, val in enumerate(cells):
            if not val.strip():
                continue
            col_name = col_map.get(ci, f"列{ci + 1}")
            # Merge with any value already assigned (can happen with merged cells)
            existing = row_dict.get(col_name, "")
            row_dict[col_name] = (existing + " " + val).strip() if existing else val.strip()
        if any(v for v in row_dict.values()):
            extracted.append(row_dict)

    return header_idx, extracted


def _extract_aligned_data_from_paddle_lines(
    lines: list,
    client_cols: list,
    header_row_hint: int = 0,
) -> list[dict]:
    """
    Use PaddleOCR bounding-box data to cluster text into rows, detect the header
    row by matching against client_cols, then assign data cells to columns using
    X-position proximity.  Returns list[dict] keyed by client column names.
    """
    if not lines or not client_cols:
        return []

    # --- Y-centre clustering into logical rows ---------------------------
    def _yc(line):
        pts = line.get("bbox") or []
        if not pts:
            return 0.0
        ys = [p[1] for p in pts]
        return (min(ys) + max(ys)) / 2.0

    def _xleft(line):
        pts = line.get("bbox") or []
        if not pts:
            return 0.0
        return min(p[0] for p in pts)

    sorted_lines = sorted(lines, key=_yc)
    row_groups: list[list] = []
    threshold = 15.0
    for line in sorted_lines:
        y = _yc(line)
        placed = False
        for group in row_groups:
            if abs(y - _yc(group[0])) <= threshold:
                group.append(line)
                placed = True
                break
        if not placed:
            row_groups.append([line])

    # Sort each group left-to-right
    for grp in row_groups:
        grp.sort(key=_xleft)

    text_rows = [[l["text"] for l in grp] for grp in row_groups]

    # --- Find header row -------------------------------------------------
    header_idx = _find_header_row_index(text_rows, client_cols, header_row_hint)
    if header_idx < 0:
        return []

    header_lines = row_groups[header_idx]
    header_x_lefts = [_xleft(l) for l in header_lines]
    header_texts = [l["text"] for l in header_lines]

    # Map header cells → client column names
    col_map = _build_col_mapping(header_texts, client_cols)

    # --- Extract data rows using X-proximity to header positions --------
    extracted: list[dict] = []
    for grp in row_groups[header_idx + 1:]:
        row_dict: dict[str, str] = {}
        for data_line in grp:
            x = _xleft(data_line)
            # Find the nearest header cell by X-distance
            best_hi, best_dist = 0, float("inf")
            for hi, hx in enumerate(header_x_lefts):
                dist = abs(x - hx)
                if dist < best_dist:
                    best_dist, best_hi = dist, hi
            col_name = col_map.get(best_hi, f"列{best_hi + 1}")
            existing = row_dict.get(col_name, "")
            val = data_line["text"].strip()
            if val:
                row_dict[col_name] = (existing + " " + val).strip() if existing else val
        if any(v for v in row_dict.values()):
            extracted.append(row_dict)

    return extracted


def _keyword_matches(norm_haystack: str, norm_kw: str) -> bool:
    """Match keyword in normalized text; use boundaries for ASCII-only keywords."""
    if not norm_kw or not norm_haystack:
        return False
    if re.fullmatch(r"[a-z0-9 _-]+", norm_kw):
        pattern = r"(?<![a-z0-9])" + re.escape(norm_kw) + r"(?![a-z0-9])"
        return re.search(pattern, norm_haystack) is not None
    return norm_kw in norm_haystack


def list_clients(with_counts: bool = True) -> list:
    """Return all rows from ocr_clients (optionally with done job counts)."""
    if not is_connected():
        return []
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            if with_counts:
                cur.execute(
                    """
                    SELECT c.id, c.code, c.name_ja, c.name_en, c.keywords, c.header_row, c.heading_columns, c.skip_patterns, c.created_at,
                           COUNT(j.id) AS total_jobs,
                           SUM(j.status = 'done') AS done_jobs
                      FROM ocr_clients c
                      LEFT JOIN ocr_jobs j ON j.client_id = c.id
                     GROUP BY c.id
                     ORDER BY c.id ASC
                    """
                )
            else:
                cur.execute(
                    "SELECT id, code, name_ja, name_en, keywords, header_row, heading_columns, skip_patterns, created_at "
                    "FROM ocr_clients ORDER BY id ASC"
                )
            rows = cur.fetchall()
            cur.close()
            for row in rows:
                if "total_jobs" in row:
                    row["total_jobs"] = int(row["total_jobs"] or 0)
                if "done_jobs" in row:
                    row["done_jobs"] = int(row["done_jobs"] or 0)
            return rows
    except Exception as exc:
        logger.error("DB list_clients failed: %s", exc)
        return []


def detect_client(filename: str = "", text: str = "") -> Optional[dict]:
    """
    Auto-detect matching client according to clients' "検出キーワード" (detection keywords),
    client names, codes, and heading formats. Uses weighted multi-tier scoring so that:
      - Filename matches give highest confidence (150 pts)
      - Exact client names and aliases give 100 pts
      - Specific multi-character detection keywords give 25 pts each
      - Generic heading columns give 5 pts each (cumulative)
    Matches using both normalized text and space-collapsed Japanese text.
    Guarantees no client detection keywords are skipped.
    """
    clients = list_clients(with_counts=False) if is_connected() else []
    if not clients:
        return None

    fn_norm = _normalize_text(filename)
    fn_strip = _strip_spaces(filename)
    txt_norm = _normalize_text(text)
    txt_strip = _strip_spaces(text)

    # If neither source has text, cannot match
    if not fn_strip and not txt_strip:
        return None

    scores: dict[int, tuple[float, dict]] = {}

    for c in clients:
        client_id = c["id"]
        score = 0.0

        # Tier 1: Client names & codes (Strongest entity identifier)
        id_tokens = [c.get("name_ja", ""), c.get("name_en", ""), c.get("code", "")]
        for raw_tok in id_tokens:
            if not raw_tok:
                continue
            ntok = _normalize_text(raw_tok)
            stok = _strip_spaces(raw_tok)
            if not stok:
                continue

            # Check filename first (very strong signal, with length specificity bonus)
            if fn_strip and (stok in fn_strip or _keyword_matches(fn_norm, ntok)):
                score += 150.0 + len(stok) * 5.0
            # Check OCR text
            elif txt_strip and (stok in txt_strip or _keyword_matches(txt_norm, ntok)):
                score += 100.0 + len(stok) * 3.0

        # Tier 2: Detection keywords (検出キーワード)
        kws = _parse_keywords_list(c.get("keywords") or "")
        for kw in kws:
            nkw = _normalize_text(kw)
            skw = _strip_spaces(kw)
            if not skw:
                continue

            # Check in filename
            if fn_strip and (skw in fn_strip or _keyword_matches(fn_norm, nkw)):
                score += 50.0 + len(skw) * 2.0
            # Check in OCR text
            elif txt_strip and (skw in txt_strip or _keyword_matches(txt_norm, nkw)):
                if len(skw) >= 4:
                    score += 25.0 + len(skw) * 1.0
                elif len(skw) >= 2:
                    score += 10.0
                else:
                    score += 4.0

        # Tier 3: Heading columns (見出しフォーマット項目)
        # Weighted by column specificity: longer / more unique columns score higher
        heading_cols = _parse_keywords_list(c.get("heading_columns") or "")
        matched_heading_count = 0
        for col in heading_cols:
            ncol = _normalize_text(col)
            scol = _strip_spaces(col)
            if not scol:
                continue
            if txt_strip and (scol in txt_strip or _keyword_matches(txt_norm, ncol)):
                col_weight = 8.0 if len(scol) >= 4 else 5.0
                score += col_weight
                matched_heading_count += 1
        # Bonus when multiple heading columns match — indicates this is the right client
        if matched_heading_count >= 3:
            score += matched_heading_count * 3.0

        if score > 0:
            scores[client_id] = (score, c)

    if not scores:
        return None

    # Pick the client with the highest match score
    best_client_id, (best_score, best_client) = max(scores.items(), key=lambda item: item[1][0])

    # Minimum threshold to avoid noise: at least 8 points
    if best_score < 8.0:
        return None

    return {
        "id":              best_client["id"],
        "code":            best_client["code"],
        "name_ja":         best_client["name_ja"],
        "name_en":         best_client["name_en"],
        "header_row":      best_client.get("header_row", 1),
        "heading_columns": best_client.get("heading_columns", ""),
        "match_score":     round(best_score, 1),
    }


def parse_heading_columns(raw_cols: str) -> list[str]:
    """Parse heading_columns string into an ordered list of non-empty column names."""
    if not raw_cols:
        return []
    parts = re.split(r"\r?\n|,|、|\t|\|", str(raw_cols))
    cols: list[str] = []
    for part in parts:
        cleaned = part.strip().strip('"').strip("'")
        if cleaned:
            cols.append(cleaned)
    return cols


def _client_public_dict(client: Optional[dict]) -> Optional[dict]:
    """Normalize a client DB row into a JSON-serializable summary dict."""
    if not isinstance(client, dict) or not client.get("id"):
        return None
    out = {
        "id":              int(client["id"]),
        "code":            client.get("code") or "",
        "name_ja":         client.get("name_ja") or "",
        "name_en":         client.get("name_en") or "",
        "header_row":      max(1, int(client.get("header_row") or 1)),
        "heading_columns": client.get("heading_columns") or "",
        "skip_patterns":   client.get("skip_patterns") or "",
        "keywords":        client.get("keywords") or "",
    }
    if client.get("match_score") is not None:
        out["match_score"] = client["match_score"]
    return out


def apply_client_ocr_formatting(
    result: dict,
    client: Optional[dict],
    filename: str = "",
    matched_mode: str = "auto",
) -> dict:
    """
    Enrich an OCR result dict with matched/selected client metadata and apply
    the client's heading format (header_row & heading_columns) to extracted
    tables and custom_sheets.

    Enhanced: actively finds the real header row using fuzzy column matching,
    aligns data rows to the client's column schema, and stores the structured
    result in table['client_extracted_rows'].  Also runs a bbox-based extraction
    pass on PaddleOCR lines when available.
    """
    if not isinstance(result, dict):
        return result

    client_pub = _client_public_dict(client)
    if not client_pub:
        if matched_mode == "manual":
            result["client"] = None
            result.pop("client_ocr", None)
        return result

    client_cols = parse_heading_columns(client_pub.get("heading_columns", ""))
    header_row = max(1, int(client_pub.get("header_row") or 1))
    header_idx = header_row - 1

    # Scan OCR text for the client's 検出キーワード (detection keywords).
    # This runs regardless of whether the client was auto-detected or manually selected.
    kws_all = _parse_keywords_list(client_pub.get("keywords") or "")
    found_kws: list[str] = []
    if kws_all:
        combined_text = extract_combined_text(result)
        norm_hay = _normalize_text(combined_text)
        strip_hay = _strip_spaces(combined_text)
        # Also check filename against keywords
        fn = filename or (result.get("filename") or "")
        norm_fn = _normalize_text(fn)
        strip_fn = _strip_spaces(fn)
        for kw in kws_all:
            nkw = _normalize_text(kw)
            skw = _strip_spaces(kw)
            if not skw:
                continue
            in_text = skw in strip_hay or _keyword_matches(norm_hay, nkw)
            in_file = skw in strip_fn or _keyword_matches(norm_fn, nkw)
            if in_text or in_file:
                found_kws.append(kw)

    result["client"] = client_pub
    result["client_ocr"] = {
        "client_id":            client_pub["id"],
        "code":                 client_pub["code"],
        "name_ja":              client_pub["name_ja"],
        "name_en":              client_pub["name_en"],
        "header_row":           header_row,
        "heading_columns":      client_pub["heading_columns"],
        "parsed_columns":       client_cols,
        "matched_mode":         matched_mode,
        "keywords":             kws_all,
        "found_keywords":       found_kws,
        "keyword_match_count":  len(found_kws),
        "keyword_total_count":  len(kws_all),
    }

    custom_sheets = result.get("custom_sheets")
    if isinstance(custom_sheets, list):
        for sheet in custom_sheets:
            if not isinstance(sheet, dict) or sheet.get("name") == "Full Text":
                continue
            has_manual_custom = bool(sheet.get("customHeaders"))
            if not has_manual_custom or matched_mode == "manual" or sheet.get("clientHeadingId") is None:
                sheet["clientHeadingId"] = client_pub["id"]
                if client_cols:
                    sheet["clientHeaders"] = list(client_cols)
                rows = sheet.get("rows")
                if isinstance(rows, list) and len(rows) > 0:
                    sheet["hasHeader"] = True
                    sheet["headerIdx"] = min(header_idx, max(0, len(rows) - 1))

    # --- Enhanced: structured extraction aligned to client columns --------
    tables = result.get("tables")
    if isinstance(tables, list):
        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            tbl["client_header_row"] = header_row
            if client_cols:
                tbl["client_headers"] = list(client_cols)

            if not client_cols:
                continue

            # Build a 2-D list from the table's data
            data = tbl.get("data")
            rows_2d: list = []
            if isinstance(data, list) and data:
                first = data[0]
                if isinstance(first, dict):
                    keys = list(first.keys())
                    rows_2d = [keys] + [
                        [str(row.get(k, "")) for k in keys]
                        for row in data if isinstance(row, dict)
                    ]
                elif isinstance(first, (list, tuple)):
                    rows_2d = [[str(c) for c in row] for row in data]

            # Fall back to parsing the markdown string
            if not rows_2d and tbl.get("markdown", "").strip():
                md = tbl["markdown"].strip()
                for line in md.splitlines():
                    line = line.strip()
                    if not line or set(line.replace("|", "").replace("-", "").replace(":", "").strip()) == set():
                        continue
                    cells = [c.strip() for c in line.strip("|").split("|")]
                    if cells:
                        rows_2d.append(cells)

            if rows_2d:
                found_idx, extracted = _extract_aligned_data_from_rows(
                    rows_2d, client_cols, header_idx
                )
                if extracted:
                    tbl["client_extracted_rows"] = extracted
                    tbl["client_header_found_at"] = found_idx
                elif found_idx >= 0:
                    tbl["client_extracted_rows"] = []
                    tbl["client_header_found_at"] = found_idx

    # --- Bbox-based extraction from PaddleOCR lines ----------------------
    paddle = result.get("paddle") or {}
    lines = paddle.get("lines") or []
    if lines and client_cols:
        # Only run when lines carry bounding boxes
        if lines and isinstance(lines[0], dict) and lines[0].get("bbox"):
            paddle_extracted = _extract_aligned_data_from_paddle_lines(
                lines, client_cols, header_row - 1
            )
            if paddle_extracted:
                result["paddle_extracted_rows"] = paddle_extracted

    # Wald (ワールドデリカ) sheet already forward-fills merged dates and keeps
    # rows whose 数量 is blank. Prefer it over the generic column aligner.
    wald_rows = result.get("wald_extracted_rows")
    if isinstance(wald_rows, list) and wald_rows and _client_is_wald(client_pub):
        result["paddle_extracted_rows"] = wald_rows
        if client_cols:
            client_pub_cols = client_cols
        else:
            client_pub_cols = ["納品日", "商品名", "数量", "単位", "備考"]
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = wald_rows
                tbl["client_headers"] = list(client_pub_cols)
                tbl["client_header_found_at"] = 0

    # グリーンワルド様: 発注日|商品名|規格|入数|ケース数|価格（CS）|合計
    greenwald_rows = result.get("greenwald_extracted_rows")
    if isinstance(greenwald_rows, list) and greenwald_rows and _client_is_greenwald(client_pub):
        result["paddle_extracted_rows"] = greenwald_rows
        gw_cols = list(greenwald_rows[0].keys())
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = greenwald_rows
                tbl["client_headers"] = gw_cols
                tbl["client_header_found_at"] = 0
        custom_sheets = result.get("custom_sheets")
        if isinstance(custom_sheets, list):
            for sheet in custom_sheets:
                if not isinstance(sheet, dict):
                    continue
                if "グリーンワルド" not in str(sheet.get("name") or ""):
                    continue
                rows = sheet.get("rows")
                if isinstance(rows, list) and rows:
                    sheet_cols = [str(c) for c in (rows[0] or [])]
                    if sheet_cols:
                        sheet["clientHeaders"] = sheet_cols
                        sheet["clientHeadingId"] = client_pub["id"]
                        sheet["hasHeader"] = True
                        sheet["headerIdx"] = 0

    # 千葉自動発注書: 品目|単位|dates|総計
    if _client_is_chiba_auto(client_pub):
        ca_rows = result.get("chiba_auto_extracted_rows")
        if not (isinstance(ca_rows, list) and ca_rows):
            try:
                from backend import ocr_engine as _eng
                if not result.get("_hai_pdf"):
                    for key in ("_hai_pdf", "pdf_path", "file_path", "source_path"):
                        p = result.get(key)
                        if p:
                            result["_hai_pdf"] = p
                            break
                _eng._attach_chiba_auto_sheet(result, client_pub)
            except Exception as exc:
                logger.warning("chiba_auto attach during apply_client_ocr_formatting failed: %s", exc)
            ca_rows = result.get("chiba_auto_extracted_rows")
        if isinstance(ca_rows, list) and ca_rows:
            result["paddle_extracted_rows"] = ca_rows
            ca_cols = list(ca_rows[0].keys())
            for tbl in result.get("tables") or []:
                if isinstance(tbl, dict):
                    tbl["client_extracted_rows"] = ca_rows
                    tbl["client_headers"] = ca_cols
                    tbl["client_header_found_at"] = 0
            custom_sheets = result.get("custom_sheets")
            if isinstance(custom_sheets, list):
                for sheet in custom_sheets:
                    if not isinstance(sheet, dict):
                        continue
                    if "千葉自動" not in str(sheet.get("name") or ""):
                        continue
                    rows = sheet.get("rows")
                    if isinstance(rows, list) and rows:
                        sheet_cols = [str(c) for c in (rows[0] or [])]
                        if sheet_cols:
                            sheet["clientHeaders"] = sheet_cols
                            sheet["clientHeadingId"] = client_pub["id"]
                            sheet["hasHeader"] = True
                            sheet["headerIdx"] = 0

    # 三徳: prefer dedicated sheet (商品名/産地/規格/dates/総計) over generic aligner.
    # If engine attach was skipped (old worker / DeepSeek-only path), run it now.
    if _client_is_santoku(client_pub):
        san_rows = result.get("santoku_extracted_rows")
        if not (isinstance(san_rows, list) and san_rows):
            try:
                from backend import ocr_engine as _eng
                # Keep any known PDF path so native tables / raster path can run.
                if not result.get("_hai_pdf"):
                    for key in ("_hai_pdf", "pdf_path", "file_path", "source_path"):
                        p = result.get(key)
                        if p:
                            result["_hai_pdf"] = p
                            break
                _eng._attach_santoku_sheet(result, client_pub)
            except Exception as exc:
                logger.warning("santoku attach during apply_client_ocr_formatting failed: %s", exc)
            san_rows = result.get("santoku_extracted_rows")
        if isinstance(san_rows, list) and san_rows:
            result["paddle_extracted_rows"] = san_rows
            san_cols = list(san_rows[0].keys())
            for tbl in result.get("tables") or []:
                if isinstance(tbl, dict):
                    tbl["client_extracted_rows"] = san_rows
                    tbl["client_headers"] = san_cols
                    tbl["client_header_found_at"] = 0
            custom_sheets = result.get("custom_sheets")
            if isinstance(custom_sheets, list):
                for sheet in custom_sheets:
                    if not isinstance(sheet, dict):
                        continue
                    if "三徳" not in str(sheet.get("name") or ""):
                        continue
                    rows = sheet.get("rows")
                    if isinstance(rows, list) and rows:
                        sheet_cols = [str(c) for c in (rows[0] or [])]
                        if sheet_cols:
                            sheet["clientHeaders"] = sheet_cols
                            sheet["clientHeadingId"] = client_pub["id"]
                            sheet["hasHeader"] = True
                            sheet["headerIdx"] = 0
        else:
            # Last resort: drop greeting/signature noise from generic aligner rows.
            raw = result.get("paddle_extracted_rows")
            if isinstance(raw, list) and raw:
                cleaned = []
                for row in raw:
                    if not isinstance(row, dict):
                        continue
                    blob = "".join(str(v or "") for v in row.values())
                    if re.search(r"いつもお世話|宜しくお願い|よろしくお願い|発注書です|㈱\s*三徳|中小原", blob):
                        continue
                    if not any(str(v or "").strip() for v in row.values()):
                        continue
                    cleaned.append(row)
                if cleaned:
                    result["paddle_extracted_rows"] = cleaned

    # 灰吹屋 columns are 品目 / 産地 / 単価/p / 単価/cs / JAN / 備考 / dates.
    # The generic 商品コード headers shift every value one column to the left.
    # Stamp clientHeaders from THIS sheet's week (11/9…), never a stale
    # hard-coded client template week (10/12…).
    hai_rows = result.get("haibukiya_extracted_rows")
    if isinstance(hai_rows, list) and hai_rows and _client_is_haibukiya(client_pub):
        result["paddle_extracted_rows"] = hai_rows
        hai_cols = list(hai_rows[0].keys())
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = hai_rows
                tbl["client_headers"] = hai_cols
                tbl["client_header_found_at"] = 0
        custom_sheets = result.get("custom_sheets")
        if isinstance(custom_sheets, list):
            for sheet in custom_sheets:
                if not isinstance(sheet, dict):
                    continue
                name = str(sheet.get("name") or "")
                if "灰吹屋" not in name:
                    continue
                rows = sheet.get("rows")
                if isinstance(rows, list) and rows:
                    sheet_cols = [str(c) for c in (rows[0] or [])]
                    if sheet_cols:
                        sheet["clientHeaders"] = sheet_cols
                        sheet["clientHeadingId"] = client_pub["id"]
                        sheet["hasHeader"] = True
                        sheet["headerIdx"] = 0

    # 風水プロジェクト: 発注日 / 商品コード / 商品名 / 規格数量 / C/S入数 / 数量 / 単価 / 金額.
    fusui_rows = result.get("fusui_extracted_rows")
    if isinstance(fusui_rows, list) and fusui_rows and _client_is_fusui(client_pub):
        # Backfill 発注日; strip 納品指定日 if an older run added it.
        try:
            from backend.ocr_engine import _FUSUI_HEADERS, _fusui_order_date
            fused = str(result.get("fused_text") or result.get("text") or "")
            order_date = _fusui_order_date(fused)
            enriched = []
            for row in fusui_rows:
                if not isinstance(row, dict):
                    continue
                r = dict(row)
                r.pop("納品指定日", None)
                if order_date and not str(r.get("発注日") or "").strip():
                    r["発注日"] = order_date
                if "発注日" not in r:
                    r["発注日"] = order_date or ""
                ordered = {h: r.get(h, "") for h in _FUSUI_HEADERS}
                for k, v in r.items():
                    if k not in ordered and k != "納品指定日":
                        ordered[k] = v
                enriched.append(ordered)
            if enriched:
                fusui_rows = enriched
                result["fusui_extracted_rows"] = enriched
        except Exception:
            pass
        result["paddle_extracted_rows"] = fusui_rows
        fusui_cols = list(fusui_rows[0].keys())
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = fusui_rows
                tbl["client_headers"] = fusui_cols
                tbl["client_header_found_at"] = 0
        custom_sheets = result.get("custom_sheets")
        if isinstance(custom_sheets, list):
            for sheet in custom_sheets:
                if not isinstance(sheet, dict):
                    continue
                if "風水" not in str(sheet.get("name") or ""):
                    continue
                # Rebuild sheet grid from enriched dict rows so 発注日 stays first.
                if fusui_rows and isinstance(fusui_rows[0], dict):
                    cols = list(fusui_rows[0].keys())
                    sheet["rows"] = [cols] + [
                        [str(r.get(c, "") or "") for c in cols] for r in fusui_rows
                    ]
                    sheet_cols = cols
                else:
                    rows = sheet.get("rows")
                    sheet_cols = [str(c) for c in ((rows or [[]])[0] or [])] if rows else []
                if sheet_cols:
                    sheet["clientHeaders"] = sheet_cols
                    sheet["clientHeadingId"] = client_pub["id"]
                    sheet["hasHeader"] = True
                    sheet["headerIdx"] = 0

    # 常総生協: 発注日 / 納期 / OCR No. / 商品名 / 規格 / 納品数 / 単価 / 入数 / 発注数.
    # Prefer Paddle line extractor over Docling's broken 3-column fax table.
    joso_rows = result.get("joso_extracted_rows")
    if isinstance(joso_rows, list) and joso_rows and _client_is_joso(client_pub):
        try:
            from backend.ocr_engine import (
                _JOSO_TARGET_HEADERS,
                _joso_delivery_date,
                _joso_order_date,
            )
            fused = str(result.get("fused_text") or result.get("text") or "")
            order_date = _joso_order_date(fused)
            nouki = _joso_delivery_date(fused, skip=order_date)
            enriched = []
            for row in joso_rows:
                if not isinstance(row, dict):
                    continue
                r = dict(row)
                # Normalize OCR No. key variants from older extracts / CSV headers.
                if not str(r.get("OCR No.") or "").strip():
                    for alt in ("OCR No", "OCRno", "OCRNO", "ocr_no", "OCR番号"):
                        if str(r.get(alt) or "").strip():
                            r["OCR No."] = str(r.get(alt)).strip()
                            break
                if order_date and not str(r.get("発注日") or "").strip():
                    r["発注日"] = order_date
                if nouki and not str(r.get("納期") or "").strip():
                    r["納期"] = nouki
                if "発注日" not in r:
                    r["発注日"] = order_date or ""
                if "納期" not in r:
                    r["納期"] = nouki or ""
                ordered = {h: r.get(h, "") for h in _JOSO_TARGET_HEADERS}
                for k, v in r.items():
                    if k not in ordered and k not in ("OCR No", "OCRno", "OCRNO", "ocr_no"):
                        ordered[k] = v
                enriched.append(ordered)
            if enriched:
                joso_rows = enriched
                result["joso_extracted_rows"] = enriched
        except Exception:
            pass
        result["paddle_extracted_rows"] = joso_rows
        joso_cols = list(joso_rows[0].keys())
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = joso_rows
                tbl["client_headers"] = joso_cols
                tbl["client_header_found_at"] = 0
        custom_sheets = result.get("custom_sheets")
        if isinstance(custom_sheets, list):
            for sheet in custom_sheets:
                if not isinstance(sheet, dict):
                    continue
                if "常総" not in str(sheet.get("name") or ""):
                    continue
                if joso_rows and isinstance(joso_rows[0], dict):
                    cols = list(joso_rows[0].keys())
                    sheet["rows"] = [cols] + [
                        [str(r.get(c, "") or "") for c in cols] for r in joso_rows
                    ]
                    sheet_cols = cols
                else:
                    rows = sheet.get("rows")
                    sheet_cols = [str(c) for c in ((rows or [[]])[0] or [])] if rows else []
                if sheet_cols:
                    sheet["clientHeaders"] = sheet_cols
                    sheet["clientHeadingId"] = client_pub["id"]
                    sheet["hasHeader"] = True
                    sheet["headerIdx"] = 0

    # ローゼン: 商品コード|商品名|入り数|原価|総数|dates (JAN split; 特売/金額 skipped).
    rosen_rows = result.get("rosen_extracted_rows")
    if isinstance(rosen_rows, list) and rosen_rows and _client_is_rosen(client_pub):
        result["paddle_extracted_rows"] = rosen_rows
        rosen_cols = list(rosen_rows[0].keys())
        for tbl in result.get("tables") or []:
            if isinstance(tbl, dict):
                tbl["client_extracted_rows"] = rosen_rows
                tbl["client_headers"] = rosen_cols
                tbl["client_header_found_at"] = 0
        custom_sheets = result.get("custom_sheets")
        if isinstance(custom_sheets, list):
            for sheet in custom_sheets:
                if not isinstance(sheet, dict):
                    continue
                if "ローゼン" not in str(sheet.get("name") or ""):
                    continue
                rows = sheet.get("rows")
                if isinstance(rows, list) and rows:
                    sheet_cols = [str(c) for c in (rows[0] or [])]
                    if sheet_cols:
                        sheet["clientHeaders"] = sheet_cols
                        sheet["clientHeadingId"] = client_pub["id"]
                        sheet["hasHeader"] = True
                        sheet["headerIdx"] = 0

    # なのはな: 注文No|商品名|規格容量|納入価格|date|C / P|総数
    if "nanohana_extracted_rows" in result and _client_is_nanohana(client_pub):
        nano_rows = result.get("nanohana_extracted_rows") or []
        if isinstance(nano_rows, list) and nano_rows:
            result["paddle_extracted_rows"] = nano_rows
            nano_cols = list(nano_rows[0].keys()) if nano_rows else [
                "注文No", "商品名", "規格容量", "納入価格", "date", "C / P", "総数"
            ]
            for tbl in result.get("tables") or []:
                if isinstance(tbl, dict):
                    tbl["client_extracted_rows"] = nano_rows
                    tbl["client_headers"] = list(nano_cols)
                    tbl["client_header_found_at"] = 0
            custom_sheets = result.get("custom_sheets")
            if isinstance(custom_sheets, list):
                for sheet in custom_sheets:
                    if not isinstance(sheet, dict):
                        continue
                    name = str(sheet.get("name") or "")
                    if "なのはな" not in name:
                        continue
                    if nano_cols:
                        # Use column names from nano_rows keys, not sheet rows[0].
                        # _attach_nanohana_sheet strips the two header rows, so
                        # rows[0] inside custom_sheets is already a data row.
                        sheet["clientHeaders"] = list(nano_cols)
                        sheet["clientHeadingId"] = client_pub["id"]
                        sheet["hasHeader"] = True
                        sheet["headerIdx"] = 0

    return result


def _client_is_fusui(client: Optional[dict]) -> bool:
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "fusui"


def _client_is_joso(client: Optional[dict]) -> bool:
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "joso"


def _client_is_rosen(client: Optional[dict]) -> bool:
    """ローゼン only — exact code."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "rosen"


def _client_is_haibukiya(client: Optional[dict]) -> bool:
    """灰吹屋 layout — haibukiya + national (exact codes)."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "haibukiya_layout"


def _client_is_nanohana(client: Optional[dict]) -> bool:
    """なのはな layout — exact profile match only."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "nanohana"


def _client_is_wald(client: Optional[dict]) -> bool:
    """worlddelica (Wald weekly-sheet OCR) — code-exact profile check."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "wald"


def _client_is_greenwald(client: Optional[dict]) -> bool:
    """グリーンワルド様 — exact code greenwald."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "greenwald"


def _client_is_santoku(client: Optional[dict]) -> bool:
    """三徳 only — exact code santoku (not chiba santoku)."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "santoku"


def _client_is_chiba_auto(client: Optional[dict]) -> bool:
    """千葉自動発注書 — exact code chiba_auto (not 千葉_群馬)."""
    from backend.client_ocr import client_ocr_profile
    return client_ocr_profile(client) == "chiba_auto"


# ---------------------------------------------------------------------------
# Public write helpers
# ---------------------------------------------------------------------------

def save_job_queued(
    job_id: str,
    filename: str,
    engine: str,
    client_id: Optional[int] = None,
) -> Optional[dict]:
    """Insert a new job row with status='queued' and selected or auto-detected client_id."""
    if not is_connected():
        return None
    if client_id is not None:
        matched_client = _client_public_dict(get_client_by_id(int(client_id)))
    else:
        matched_client = detect_client(filename=filename)
    resolved_client_id = matched_client["id"] if matched_client else client_id
    try:
        with _get_connection() as con:
            cur = con.cursor()
            now = datetime.utcnow()
            cur.execute(
                """
                INSERT INTO ocr_jobs
                    (job_id, filename, engine_requested, client_id, status, created_at, updated_at)
                VALUES (%s, %s, %s, %s, 'queued', %s, %s)
                ON DUPLICATE KEY UPDATE
                    status='queued',
                    client_id=COALESCE(%s, client_id),
                    updated_at=%s
                """,
                (job_id, filename, engine, resolved_client_id, now, now, resolved_client_id, now),
            )
            cur.close()
        return matched_client
    except Exception as exc:
        logger.error("DB save_job_queued failed: %s", exc)
        return matched_client


def save_job_processing(job_id: str):
    """Update job status to 'processing'."""
    if not is_connected():
        return
    try:
        _update_job_status(job_id, "processing")
    except Exception as exc:
        logger.error("DB save_job_processing failed: %s", exc)


def extract_combined_text(result: dict) -> str:
    """
    Collect all candidate OCR text blocks, tables, captions, line tokens,
    and cell values from an OCR result dictionary.
    Guarantees no client detection keywords are skipped.
    """
    if not isinstance(result, dict):
        return ""

    chunks: list[str] = []

    # 1. Top-level fused text, full_text, text, markdown
    for key in ("fused_text", "full_text", "text", "markdown"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            chunks.append(val.strip())

    # 2. Engine-specific outputs (Paddle, Docling, DeepSeek)
    for eng_key in ("paddle", "docling", "deepseek"):
        eng = result.get(eng_key)
        if isinstance(eng, dict):
            for sub_key in ("markdown", "text", "full_text"):
                val = eng.get(sub_key)
                if isinstance(val, str) and val.strip():
                    chunks.append(val.strip())
            # PaddleOCR line tokens
            for line in eng.get("lines", []):
                if isinstance(line, dict):
                    txt = line.get("text")
                    if isinstance(txt, str) and txt.strip():
                        chunks.append(txt.strip())

    # 3. Tables (captions, headers, markdown, and all cell values)
    tables = result.get("tables", [])
    if isinstance(tables, list):
        for tbl in tables:
            if isinstance(tbl, dict):
                caption = tbl.get("caption")
                if isinstance(caption, str) and caption.strip():
                    chunks.append(caption.strip())
                md = tbl.get("markdown")
                if isinstance(md, str) and md.strip():
                    chunks.append(md.strip())
                data = tbl.get("data")
                if isinstance(data, list):
                    for row in data:
                        if isinstance(row, dict):
                            for cell_val in row.values():
                                if cell_val is not None:
                                    s = str(cell_val).strip()
                                    if s:
                                        chunks.append(s)
                        elif isinstance(row, (list, tuple)):
                            for cell_val in row:
                                if cell_val is not None:
                                    s = str(cell_val).strip()
                                    if s:
                                        chunks.append(s)

    # 4. Custom sheets (if edited or parsed from Excel)
    custom_sheets = result.get("custom_sheets", [])
    if isinstance(custom_sheets, list):
        for s in custom_sheets:
            if isinstance(s, dict):
                name = s.get("name")
                if isinstance(name, str) and name.strip():
                    chunks.append(name.strip())
                rows = s.get("rows", [])
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, (list, tuple)):
                            for cell in row:
                                if cell is not None:
                                    cv = str(cell).strip()
                                    if cv:
                                        chunks.append(cv)

    return "\n".join(chunks)


def detect_client_for_result(result: dict, filename: str = "") -> Optional[dict]:
    """Match an OCR result to a client in ocr_clients using filename first, then extracted text."""
    combined_text = extract_combined_text(result)
    return detect_client(filename=filename, text=combined_text)


def _insert_engine_and_table_rows(cur, job_id: str, result: dict) -> None:
    """Insert per-engine outputs and extracted Docling tables for a saved OCR job."""
    for engine_key in ("paddle", "docling", "deepseek"):
        eng = result.get(engine_key)
        if not eng:
            if result.get("engine", "").lower().startswith(engine_key):
                eng = result
            else:
                continue
        if not eng:
            continue

        lines = eng.get("lines", [])
        conf = (
            round(sum(l["confidence"] for l in lines) / len(lines), 4)
            if lines else None
        )
        cur.execute(
            """
            INSERT INTO ocr_job_engines
                (job_id, engine, full_text, markdown, line_count, confidence_avg, raw_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                job_id,
                engine_key,
                eng.get("full_text") or eng.get("text", ""),
                eng.get("markdown", ""),
                eng.get("line_count") or len(lines),
                conf,
                json.dumps(eng, ensure_ascii=False, default=str),
            ),
        )

    for idx, tbl in enumerate(result.get("tables", [])):
        shape = tbl.get("shape", [None, None])
        cur.execute(
            """
            INSERT INTO ocr_tables
                (job_id, tbl_index, caption, markdown, shape_rows, shape_cols, data_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                job_id,
                idx,
                tbl.get("caption", ""),
                tbl.get("markdown", ""),
                shape[0] if len(shape) > 0 else None,
                shape[1] if len(shape) > 1 else None,
                json.dumps(tbl.get("data", []), ensure_ascii=False, default=str),
            ),
        )


def save_extracted_job(
    job_id: str,
    filename: str,
    engine: str,
    result: dict,
    client_id: Optional[int] = None,
) -> dict:
    """
    Persist an already-extracted OCR result into ocr_jobs, ocr_job_engines, and ocr_tables.
    Uses explicit client_id (or client already attached to result) if provided, otherwise
    matches the client according to filename and extracted text.
    Inserts a new row each time Save is clicked (generating a new UUID if job_id already exists).
    """
    if not is_connected():
        raise RuntimeError("MySQL database is not connected")

    result_to_store = dict(result or {})
    matched_client = None
    matched_mode = "auto"

    if client_id is not None and int(client_id) > 0:
        matched_client = _client_public_dict(get_client_by_id(int(client_id)))
        matched_mode = "manual"
    elif isinstance(result_to_store.get("client"), dict) and result_to_store["client"].get("id"):
        cid = int(result_to_store["client"]["id"])
        matched_client = _client_public_dict(get_client_by_id(cid)) or _client_public_dict(result_to_store["client"])
        matched_mode = (result_to_store.get("client_ocr") or {}).get("matched_mode") or "manual"
    else:
        unassigned_explicit = (
            "client" in result_to_store
            and result_to_store.get("client") is None
            and (result_to_store.get("client_ocr") or {}).get("matched_mode") == "unassigned"
        )
        if not unassigned_explicit:
            matched_client = detect_client_for_result(result_to_store, filename=filename)

    resolved_client_id = matched_client["id"] if matched_client else None
    apply_client_ocr_formatting(
        result_to_store,
        matched_client,
        filename=filename,
        matched_mode=matched_mode,
    )
    result_to_store["filename"] = filename

    now = datetime.utcnow()
    save_id = (job_id or "").strip()
    if not save_id or len(save_id) > 36:
        save_id = str(uuid.uuid4())

    safe_filename = (filename or "unknown")[:512]
    req_engine = (engine or result_to_store.get("engine") or result_to_store.get("primary_engine") or "all")[:64]
    prim_engine = result_to_store.get("primary_engine") or result_to_store.get("engine")
    if isinstance(prim_engine, str):
        prim_engine = prim_engine[:64]

    with _get_connection() as con:
        cur = con.cursor()
        cur.execute("SELECT 1 FROM ocr_jobs WHERE job_id = %s LIMIT 1", (save_id,))
        if cur.fetchone() is not None:
            save_id = str(uuid.uuid4())
        result_to_store["job_id"] = save_id

        cur.execute(
            """
            INSERT INTO ocr_jobs
                (job_id, client_id, filename, status, engine_requested, primary_engine,
                 fused_text, confidence_avg, processing_time_s, page_count, result_json,
                 created_at, updated_at)
            VALUES (%s, %s, %s, 'done', %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                save_id,
                resolved_client_id,
                safe_filename,
                req_engine,
                prim_engine,
                result_to_store.get("fused_text") or result_to_store.get("full_text") or result_to_store.get("text") or result_to_store.get("markdown", ""),
                result_to_store.get("confidence_avg"),
                result_to_store.get("processing_time_s"),
                result_to_store.get("page_count"),
                json.dumps(result_to_store, ensure_ascii=False, default=str),
                now,
                now,
            ),
        )
        _insert_engine_and_table_rows(cur, save_id, result_to_store)
        cur.close()

    return {
        "job_id": save_id,
        "filename": safe_filename,
        "client": matched_client,
    }


def save_job_done(
    job_id: str,
    result: dict,
    filename: str = "",
    client_id: Optional[int] = None,
) -> Optional[dict]:
    """
    Persist the completed OCR result.
    Uses explicit client_id if provided, otherwise auto-detects client from filename
    and extracted OCR text, then writes to ocr_jobs, ocr_job_engines, and ocr_tables.
    """
    if not is_connected():
        return None
    try:
        matched_mode = "auto"
        if client_id is not None and int(client_id) > 0:
            matched_client = _client_public_dict(get_client_by_id(int(client_id)))
            matched_mode = "manual"
        elif isinstance(result, dict) and isinstance(result.get("client"), dict) and result["client"].get("id"):
            cid = int(result["client"]["id"])
            matched_client = _client_public_dict(get_client_by_id(cid)) or _client_public_dict(result["client"])
            matched_mode = (result.get("client_ocr") or {}).get("matched_mode") or "manual"
        else:
            matched_client = detect_client_for_result(result, filename=filename)

        resolved_client_id = matched_client["id"] if matched_client else None
        apply_client_ocr_formatting(
            result,
            matched_client,
            filename=filename,
            matched_mode=matched_mode,
        )

        with _get_connection() as con:
            cur = con.cursor()

            # --- ocr_jobs ---
            cur.execute(
                """
                UPDATE ocr_jobs
                   SET status            = 'done',
                       client_id         = COALESCE(%s, client_id),
                       primary_engine    = %s,
                       fused_text        = %s,
                       confidence_avg    = %s,
                       processing_time_s = %s,
                       page_count        = COALESCE(%s, page_count),
                       result_json       = %s,
                       updated_at        = %s
                 WHERE job_id = %s
                """,
                (
                    resolved_client_id,
                    result.get("primary_engine") or result.get("engine"),
                    result.get("fused_text") or result.get("full_text") or result.get("text") or result.get("markdown", ""),
                    result.get("confidence_avg"),
                    result.get("processing_time_s"),
                    result.get("page_count"),
                    json.dumps(result, ensure_ascii=False, default=str),
                    datetime.utcnow(),
                    job_id,
                ),
            )

            _insert_engine_and_table_rows(cur, job_id, result)
            cur.close()
        return matched_client
    except Exception as exc:
        logger.error("DB save_job_done failed: %s", exc)
        return None


def save_job_error(job_id: str, error: str):
    """Update job status to 'error' with the error message."""
    if not is_connected():
        return
    try:
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute(
                """
                UPDATE ocr_jobs
                   SET status = 'error', error_message = %s, updated_at = %s
                 WHERE job_id = %s
                """,
                (error, datetime.utcnow(), job_id),
            )
            cur.close()
    except Exception as exc:
        logger.error("DB save_job_error failed: %s", exc)


# ---------------------------------------------------------------------------
# Public read helpers
# ---------------------------------------------------------------------------

def get_job(job_id: str) -> Optional[dict]:
    """Fetch a job row by job_id (joined with client metadata)."""
    if not is_connected():
        return None
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                """
                SELECT j.*,
                       c.code    AS client_code,
                       c.name_ja AS client_name_ja,
                       c.name_en AS client_name_en
                  FROM ocr_jobs j
                  LEFT JOIN ocr_clients c ON c.id = j.client_id
                 WHERE j.job_id = %s
                """,
                (job_id,),
            )
            row = cur.fetchone()
            cur.close()
            return row
    except Exception as exc:
        logger.error("DB get_job failed: %s", exc)
        return None


def get_job_result(job_id: str) -> Optional[dict]:
    """Return the full OCR result dict stored in result_json, or None."""
    if not is_connected():
        return None
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute("SELECT result_json FROM ocr_jobs WHERE job_id = %s", (job_id,))
            row = cur.fetchone()
            cur.close()
            if row and row.get("result_json"):
                return json.loads(row["result_json"])
            return None
    except Exception as exc:
        logger.error("DB get_job_result failed: %s", exc)
        return None


def update_job_result(job_id: str, result: dict, sync_order_items: bool = False) -> dict:
    """
    Persist manually edited result_json / fused_text / client_id.
    Only syncs product lines into order_items_<client_code> (shown in 発注送信)
    when sync_order_items=True (explicit click on the 保存 button).

    Returns {"ok": bool, "order_items_saved": int, "order_items_table": str|None}.
    """
    empty = {"ok": False, "order_items_saved": 0, "order_items_table": None}
    if not is_connected():
        return empty
    try:
        fused_text = (
            result.get("fused_text")
            or result.get("full_text")
            or result.get("text")
            or ""
        )
        client_obj = result.get("client") if isinstance(result, dict) else None
        has_client_key = isinstance(result, dict) and ("client" in result)
        new_client_id = (
            int(client_obj["id"])
            if isinstance(client_obj, dict) and client_obj.get("id")
            else None
        )
        result_json = json.dumps(result, ensure_ascii=False, default=str)
        saved_rows = 0
        table_name = None
        job_exists = False
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT 1 FROM ocr_jobs WHERE job_id = %s LIMIT 1", (job_id,))
            job_exists = cur.fetchone() is not None
            if not job_exists and not sync_order_items:
                cur.close()
                return empty
            if job_exists:
                if has_client_key:
                    cur.execute(
                        """
                        UPDATE ocr_jobs
                           SET result_json = %s,
                               fused_text  = %s,
                               client_id   = %s,
                               updated_at  = %s
                         WHERE job_id = %s
                        """,
                        (result_json, fused_text, new_client_id, datetime.utcnow(), job_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE ocr_jobs
                           SET result_json = %s,
                               fused_text  = %s,
                               updated_at  = %s
                         WHERE job_id = %s
                        """,
                        (result_json, fused_text, datetime.utcnow(), job_id),
                    )
            if sync_order_items:
                sync_client = None
                if isinstance(client_obj, dict) and client_obj.get("id") and client_obj.get("code"):
                    sync_client = _client_public_dict(client_obj)
                if sync_client is None and new_client_id:
                    sync_client = _client_public_dict(get_client_by_id(int(new_client_id)))
                elif sync_client is None and not has_client_key and job_exists:
                    cur.execute("SELECT client_id FROM ocr_jobs WHERE job_id = %s", (job_id,))
                    row = cur.fetchone()
                    cid = row[0] if row else None
                    if cid:
                        sync_client = _client_public_dict(get_client_by_id(int(cid)))
                saved_rows = _sync_order_items(cur, job_id, sync_client, result)
                if sync_client and sync_client.get("code"):
                    try:
                        table_name = order_items_mod.table_name_for_code(sync_client["code"])
                    except ValueError:
                        table_name = None
            cur.close()
        return {
            "ok": bool(job_exists or saved_rows > 0),
            "order_items_saved": int(saved_rows or 0),
            "order_items_table": table_name,
        }
    except Exception as exc:
        logger.error("DB update_job_result failed: %s", exc)
        return empty


def list_jobs(limit: int = 50, offset: int = 0, client_id: Optional[int] = None) -> list:
    """Return recent jobs ordered by created_at DESC (with client info)."""
    if not is_connected():
        return []
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            where_sql = "WHERE j.client_id = %s" if client_id is not None else ""
            params = (client_id, limit, offset) if client_id is not None else (limit, offset)
            cur.execute(
                f"""
                SELECT j.job_id, j.filename, j.engine_requested, j.client_id,
                       c.code    AS client_code,
                       c.name_ja AS client_name_ja,
                       c.name_en AS client_name_en,
                       j.status, j.primary_engine,
                       COALESCE(
                         CASE WHEN j.confidence_avg > 0 THEN j.confidence_avg ELSE NULL END,
                         CAST(JSON_UNQUOTE(JSON_EXTRACT(j.result_json, '$.confidence_avg')) AS DECIMAL(8,4))
                       ) AS confidence_avg,
                       j.processing_time_s, j.created_at, j.updated_at,
                       j.page_count,
                       COALESCE(JSON_LENGTH(j.result_json, '$.paddle_extracted_rows'), 0) AS paddle_row_count,
                       COALESCE(JSON_LENGTH(j.result_json, '$.paddle.lines'), 0)           AS paddle_line_count,
                       (SELECT COUNT(*) FROM ocr_tables t WHERE t.job_id = j.job_id)       AS table_count
                  FROM ocr_jobs j
                  LEFT JOIN ocr_clients c ON c.id = j.client_id
                 {where_sql}
                 ORDER BY j.created_at DESC
                 LIMIT %s OFFSET %s
                """,
                params,
            )
            rows = cur.fetchall()
            cur.close()
            return rows
    except Exception as exc:
        logger.error("DB list_jobs failed: %s", exc)
        return []


def get_job_engines(job_id: str) -> list:
    """Return per-engine rows for a given job."""
    if not is_connected():
        return []
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                "SELECT * FROM ocr_job_engines WHERE job_id = %s ORDER BY engine",
                (job_id,),
            )
            rows = cur.fetchall()
            cur.close()
            return rows
    except Exception as exc:
        logger.error("DB get_job_engines failed: %s", exc)
        return []


def get_job_tables(job_id: str) -> list:
    """Return extracted table rows for a given job."""
    if not is_connected():
        return []
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                "SELECT * FROM ocr_tables WHERE job_id = %s ORDER BY tbl_index",
                (job_id,),
            )
            rows = cur.fetchall()
            cur.close()
            return rows
    except Exception as exc:
        logger.error("DB get_job_tables failed: %s", exc)
        return []


def db_stats() -> dict:
    """Return aggregate statistics from the database."""
    if not is_connected():
        return {"connected": False}
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                """
                SELECT
                    COUNT(*)                                     AS total_jobs,
                    SUM(status = 'done')                         AS done_jobs,
                    SUM(status = 'error')                        AS error_jobs,
                    AVG(CASE WHEN status='done' THEN confidence_avg END) AS avg_confidence,
                    AVG(CASE WHEN status='done' THEN processing_time_s END) AS avg_time_s
                FROM ocr_jobs
                """
            )
            stats = cur.fetchone()
            cur.close()
            stats["connected"] = True
            return stats
    except Exception as exc:
        logger.error("DB db_stats failed: %s", exc)
        return {"connected": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = %s
           AND COLUMN_NAME = %s
         LIMIT 1
        """,
        (table, column),
    )
    return cur.fetchone() is not None


def _index_exists(cur, table: str, index_name: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM INFORMATION_SCHEMA.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = %s
           AND INDEX_NAME = %s
         LIMIT 1
        """,
        (table, index_name),
    )
    return cur.fetchone() is not None


def _constraint_exists(cur, table: str, constraint_name: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = %s
           AND CONSTRAINT_NAME = %s
         LIMIT 1
        """,
        (table, constraint_name),
    )
    return cur.fetchone() is not None


def _seed_clients(cur):
    """Ensure the 11 configured clients exist in `ocr_clients` (idempotent)."""
    for client in CLIENTS_SEED:
        cur.execute(
            """
            INSERT IGNORE INTO ocr_clients (code, name_ja, name_en, keywords)
            VALUES (%s, %s, %s, %s)
            """,
            (client["code"], client["name_ja"], client["name_en"], client["keywords"]),
        )


def _migrate():
    """Add new columns/constraints to existing tables and seed clients."""
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute("DROP TABLE IF EXISTS ocr_products")
        if not _column_exists(cur, "ocr_jobs", "result_json"):
            cur.execute("ALTER TABLE ocr_jobs ADD COLUMN result_json LONGTEXT NULL")
        if not _column_exists(cur, "ocr_jobs", "client_id"):
            cur.execute("ALTER TABLE ocr_jobs ADD COLUMN client_id INT UNSIGNED NULL AFTER engine_requested")
        if not _index_exists(cur, "ocr_jobs", "idx_client"):
            cur.execute("ALTER TABLE ocr_jobs ADD INDEX idx_client (client_id)")
        if not _index_exists(cur, "ocr_jobs", "idx_client_created"):
            cur.execute("ALTER TABLE ocr_jobs ADD INDEX idx_client_created (client_id, created_at)")
        if not _constraint_exists(cur, "ocr_jobs", "fk_job_client"):
            cur.execute(
                """
                ALTER TABLE ocr_jobs
                ADD CONSTRAINT fk_job_client FOREIGN KEY (client_id)
                    REFERENCES ocr_clients (id) ON DELETE SET NULL
                """
            )
        if not _column_exists(cur, "ocr_jobs", "page_count"):
            cur.execute("ALTER TABLE ocr_jobs ADD COLUMN page_count INT UNSIGNED NULL")
        if not _column_exists(cur, "ocr_clients", "header_row"):
            cur.execute("ALTER TABLE ocr_clients ADD COLUMN header_row INT UNSIGNED NULL DEFAULT 1")
        if not _column_exists(cur, "ocr_clients", "heading_columns"):
            cur.execute("ALTER TABLE ocr_clients ADD COLUMN heading_columns TEXT NULL")
        if not _column_exists(cur, "ocr_clients", "skip_patterns"):
            cur.execute("ALTER TABLE ocr_clients ADD COLUMN skip_patterns TEXT NULL")
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '発注日, 商品コード, 商品名, 規格数量, C/S入数, 数量, 単価, 金額'
             WHERE code = 'fusui_project'
               AND (
                    heading_columns IS NULL OR heading_columns = ''
                    OR heading_columns = '商品名, 規格母目, C/S入数, 単価, 金額, 備考'
                    OR heading_columns = '商品コード, 商品名, 規格数量, C/S入数, 数量, 単価, 金額'
                    OR heading_columns LIKE '%納品指定日%'
                    OR heading_columns NOT LIKE '%発注日%'
               )
            """
        )
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '発注日, 納期, OCR No., 商品名, 規格, 納品数, 単価, 入数, 発注数'
             WHERE code = 'joso'
               AND (
                    heading_columns IS NULL OR heading_columns = ''
                    OR heading_columns LIKE 'OCRno%'
                    OR heading_columns LIKE 'OCR No.%'
                    OR heading_columns NOT LIKE '%発注日%'
                    OR heading_columns NOT LIKE '%納期%'
               )
            """
        )
        cur.execute(
            """
            UPDATE ocr_clients
               SET keywords = '常総,常総生協,joso'
             WHERE code = 'joso'
               AND (keywords IS NULL OR keywords LIKE 'OCR%' OR keywords NOT LIKE '%常総%')
            """
        )
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '商品コード, 商品名, 規格, 数量, 単価, 金額'
             WHERE code NOT IN ('fusui_project', 'worlddelica', 'greenwald', 'santoku', 'haibukiya', 'national', 'joso')
               AND (heading_columns IS NULL OR heading_columns = '')
            """
        )
        cur.execute(
            """
            UPDATE ocr_clients
               SET keywords = '風水プロジェクト,風水,fusui project,fusuiproject,fusui_project,fusui'
             WHERE code = 'fusui_project'
               AND (keywords IS NULL OR keywords NOT LIKE '%風水%')
            """
        )
        # Remap historical jobs/products to the new worlddelica record before deleting the
        # old wald_delica row, so FK ON DELETE SET NULL does not null client_id on old data.
        cur.execute(
            """
            UPDATE ocr_jobs
               SET client_id = (SELECT id FROM ocr_clients WHERE code = 'worlddelica' LIMIT 1)
             WHERE client_id = (SELECT id FROM ocr_clients WHERE code = 'wald_delica' LIMIT 1)
            """
        )
        cur.execute("DELETE FROM ocr_clients WHERE code = 'wald_delica'")
        cur.execute(
            """
            UPDATE ocr_clients
               SET keywords = 'ワールドデリカ,株式会社ワールドデリカ,world delica,worlddelica',
                   header_row = 1,
                   heading_columns = '納品日, 商品名, 数量, 単位, 備考'
             WHERE code = 'worlddelica'
            """
        )
        # Fixed fields only — delivery dates come from each sheet's OCR week
        # (10/12… or 11/9…), not a hard-coded calendar week in the client template.
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '品目, 産地, 栽培区分, 規格・入数, 単価/p（税別）, 単価/cs, JANコード, 備考・今週の産地状況'
             WHERE code = 'haibukiya'
               AND (
                    heading_columns IS NULL OR heading_columns = ''
                    OR heading_columns = '商品コード, 商品名, 規格, 数量, 単価, 金額'
                    OR heading_columns LIKE '品目%備考%10/%'
                    OR heading_columns LIKE '品目%備考%（火）%'
               )
            """
        )
        # ナショナル麻布株式会社 uses the same column layout as 灰吹屋
        cur.execute(
            """
            UPDATE ocr_clients
               SET name_ja = 'ナショナル麻布',
                   name_en = 'National Azabu',
                   header_row = 1,
                   heading_columns = '品目, 産地, 栽培区分, 規格・入数, 単価/p（税別）, 単価/cs, JANコード, 備考・今週の産地状況',
                   keywords = CASE
                       WHEN keywords NOT LIKE '%ナショナル麻布%'
                       THEN CONCAT(keywords, ',ナショナル麻布株式会社,ナショナル麻布,national azabu,national_azabu')
                       ELSE keywords
                   END
             WHERE code = 'national'
            """
        )
        # ローゼン: printed columns. Dates stay on the OCR sheet for that week.
        # Do not rename 入り数/原価/総数 to 規格/数量/単価.
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '商品コード, 商品名, 入り数, 原価, 総数'
             WHERE code = 'rosen'
               AND (
                    heading_columns IS NULL
                    OR TRIM(heading_columns) = ''
                    OR REPLACE(heading_columns, ' ', '') = '商品コード,商品名,規格,数量,単価'
               )
            """
        )
        # なのはな: long-form Excel columns (skip empty C/P・総数 bands).
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '注文No, 商品名, 規格容量, 納入価格, date, C / P, 総数',
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%なのはな%'
                       THEN 'なのはな,菜の花,nanohana,なのはな生活協同組合'
                       ELSE keywords
                   END
             WHERE code = 'nanohana'
            """
        )
        _seed_clients(cur)
        # worlddelica may be inserted by seed after earlier heading UPDATEs — pin columns.
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '納品日, 商品名, 数量, 単位, 備考',
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%ワールドデリカ%'
                       THEN 'ワールドデリカ,株式会社ワールドデリカ,world delica,worlddelica'
                       ELSE keywords
                   END
             WHERE code = 'worlddelica'
               AND (
                    heading_columns IS NULL OR TRIM(heading_columns) = ''
                    OR heading_columns = '商品コード, 商品名, 規格, 数量, 単価, 金額'
               )
            """
        )
        # グリーンワルド様: printed order columns (+ 発注日 from letterhead).
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '発注日, 商品名, 規格, 入数, ケース数, 価格（CS）, 合計',
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%グリーンワルド%'
                       THEN 'グリーンワルド様,グリーンワルド,greenwald,g-world,価格（CS）,ケース数'
                       ELSE keywords
                   END
             WHERE code = 'greenwald'
               AND (
                    heading_columns IS NULL OR TRIM(heading_columns) = ''
                    OR heading_columns = '商品コード, 商品名, 規格, 数量, 単価, 金額'
               )
            """
        )
        # 三徳: fixed corners only — OCR week MM/DD cols come from the sheet.
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '商品名, 産地, 規格, 総計',
                   skip_patterns = NULL,
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%三徳%'
                       THEN '三徳,株式会社三徳,㈱三徳,santoku'
                       ELSE keywords
                   END
             WHERE code = 'santoku'
               AND (
                    heading_columns IS NULL OR TRIM(heading_columns) = ''
                    OR heading_columns = '商品コード, 商品名, 規格, 数量, 単価, 金額'
               )
            """
        )
        # Avoid auto-detect steal: bare 三徳 belongs to santoku, not chiba santoku.
        cur.execute(
            """
            UPDATE ocr_clients
               SET keywords = REPLACE(REPLACE(keywords, ',三徳', ''), '三徳,', '')
             WHERE code = 'chiba santoku'
               AND keywords LIKE '%三徳%'
            """
        )
        # 千葉_群馬週間発注書: 産地|品目|規格 + sheet weekday dates (no 商品名/総計/(日付列) placeholders).
        # Do NOT include 千葉自動発注書 — that is a separate client (chiba_auto).
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '産地, 品目, 規格',
                   skip_patterns = CASE
                       WHEN skip_patterns IS NULL OR TRIM(skip_patterns) = ''
                       THEN '休止,箱休止,千葉経由,箱数,ピノファーム,別途FAX'
                       ELSE skip_patterns
                   END,
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%群馬%'
                       THEN '千葉_群馬週間発注書,千葉群馬,chiba santoku,chiba_gunma'
                       ELSE REPLACE(REPLACE(keywords, ',千葉自動発注書', ''), '千葉自動発注書,', '')
                   END
             WHERE code = 'chiba santoku'
               AND (
                    heading_columns IS NULL OR TRIM(heading_columns) = ''
                    OR heading_columns LIKE '%商品名%'
                    OR heading_columns LIKE '%日付列%'
                    OR heading_columns LIKE '%総計%'
                    OR heading_columns NOT LIKE '%産地%'
                    OR heading_columns NOT LIKE '%品目%'
                    OR keywords LIKE '%千葉自動発注書%'
               )
            """
        )
        # 千葉自動発注書: 品目|単位 + sheet MM/DD weekday cols + 総計.
        cur.execute(
            """
            UPDATE ocr_clients
               SET header_row = 1,
                   heading_columns = '品目, 単位',
                   skip_patterns = CASE
                       WHEN skip_patterns IS NULL OR TRIM(skip_patterns) = ''
                       THEN '休止'
                       ELSE skip_patterns
                   END,
                   keywords = CASE
                       WHEN keywords IS NULL OR keywords = '' OR keywords NOT LIKE '%自動発注%'
                       THEN '千葉自動発注書,千葉成田センター,葛西産直ファーム,chiba_auto,chiba auto'
                       ELSE keywords
                   END
             WHERE code = 'chiba_auto'
            """
        )
        _ensure_and_backfill_order_item_tables(cur)
        cur.close()


def _sync_order_items(cur, job_id: str, client: Optional[dict], result: Optional[dict]) -> int:
    """Write extracted product lines into the matching order_items_<code> table."""
    try:
        return order_items_mod.sync_order_items_for_job(
            cur,
            job_id=job_id,
            client=client,
            result=result,
            seed_codes=ORDER_ITEMS_SEED_CODES,
        )
    except Exception as exc:
        logger.warning("order_items sync failed for job %s: %s", job_id, exc)
        return 0


def _resolve_client_by_code(client_code: str) -> Optional[dict]:
    clients = list_clients(with_counts=False)
    client = next(
        (c for c in clients if (c.get("code") or "").lower() == (client_code or "").lower()),
        None,
    )
    if client:
        return client
    from backend.order_items import safe_client_code
    code = safe_client_code(client_code)
    return next((c for c in clients if (c.get("code") or "") == code), None)


def list_order_items(client_code: str, status: str = "pending", limit: int = 500) -> dict:
    """Return product lines + display columns for the Send Order view."""
    empty = {"client_code": client_code, "columns": [], "items": []}
    if not is_connected():
        return empty
    try:
        client = _resolve_client_by_code(client_code)
        if not client:
            return empty
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            result = order_items_mod.list_order_items(
                cur, client=client, status=status, limit=limit
            )
            cur.close()
            return result
    except Exception as exc:
        logger.error("list_order_items failed: %s", exc)
        return empty


def get_order_items_counts() -> dict[str, dict]:
    """Return {client_code: {pending, sent, total}} across all clients."""
    if not is_connected():
        return {}
    try:
        clients = list_clients(with_counts=False)
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            counts = order_items_mod.count_order_items_by_client(cur, clients)
            cur.close()
            return counts
    except Exception as exc:
        logger.error("get_order_items_counts failed: %s", exc)
        return {}


def delete_order_items_by_ids(client_code: str, item_ids: list[int]) -> dict:
    """Delete selected rows from order_items_<client_code>."""
    if not is_connected():
        raise RuntimeError("Database not connected")
    client = _resolve_client_by_code(client_code)
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        res = order_items_mod.delete_order_items_by_ids(cur, client=client, item_ids=item_ids)
        cur.close()
        return res


def clear_client_order_items(client_code: str, status: str = "all") -> dict:
    """Clear rows from one client's order_items_<client_code> table."""
    if not is_connected():
        raise RuntimeError("Database not connected")
    client = _resolve_client_by_code(client_code)
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        res = order_items_mod.clear_client_order_items(cur, client=client, status=status)
        cur.close()
        return res


def clear_all_order_items() -> dict:
    """Clear all order_items_* tables and order_send_log (keeps ocr_clients & ocr_jobs)."""
    if not is_connected():
        raise RuntimeError("Database not connected")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        res = order_items_mod.clear_all_order_items(cur)
        cur.close()
        return res


def share_create_order_item(client_code: str, fields: dict) -> dict:
    client = _resolve_client_by_code(client_code)
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        result = order_items_mod.share_create_item(cur, client=client, fields=fields or {})
        cur.close()
        return result


def share_update_order_item(client_code: str, item_id: int, fields: dict) -> dict:
    client = _resolve_client_by_code(client_code)
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        result = order_items_mod.share_update_item(
            cur, client=client, item_id=int(item_id), fields=fields or {}
        )
        cur.close()
        return result


def share_delete_order_item(client_code: str, item_id: int) -> dict:
    client = _resolve_client_by_code(client_code)
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        result = order_items_mod.share_delete_item(
            cur, client=client, item_id=int(item_id)
        )
        cur.close()
        return result


def send_order_items(client_id: int, job_ids: list, note: str = "") -> dict:
    """Mark order_items for selected jobs as sent; write order_send_log."""
    if not is_connected():
        raise RuntimeError("Database not connected")
    client = _client_public_dict(get_client_by_id(int(client_id)))
    if not client:
        raise ValueError("client not found")
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        result = order_items_mod.send_order_items(
            cur, client=client, job_ids=job_ids or [], note=note or ""
        )
        cur.close()
    return result


def _ensure_and_backfill_order_item_tables(cur) -> None:
    """Create per-client order_items_* tables and backfill once from existing jobs."""
    cur.execute(
        "SELECT id, code, name_ja, name_en, heading_columns FROM ocr_clients ORDER BY id ASC"
    )
    clients = cur.fetchall() or []
    # Normalize tuple rows from non-dict cursor into dicts.
    normalized = []
    for row in clients:
        if isinstance(row, dict):
            normalized.append(row)
        else:
            normalized.append(
                {
                    "id": row[0],
                    "code": row[1],
                    "name_ja": row[2],
                    "name_en": row[3],
                    "heading_columns": row[4],
                }
            )
    tables = order_items_mod.ensure_order_item_tables(
        cur, normalized, ORDER_ITEMS_SEED_CODES
    )
    # Rebuild legacy sparse haibukiya/national tables into professional schema.
    hai_stats = order_items_mod.migrate_haibukiya_layout_tables(
        cur, normalized, ORDER_ITEMS_SEED_CODES
    )
    if tables:
        logger.info(
            "order_items tables ready (%d); haibukiya_layout=%s",
            len(tables),
            hai_stats,
        )


def add_client(
    name_ja: str,
    name_en: str,
    code: str,
    keywords: str = "",
    header_row: Optional[int] = 1,
    heading_columns: str = "",
    skip_patterns: str = "",
) -> dict:
    """Insert a new client. Returns the new row dict."""
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO ocr_clients (code, name_ja, name_en, keywords, header_row, heading_columns, skip_patterns) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                code.strip(),
                name_ja.strip(),
                name_en.strip(),
                keywords.strip(),
                header_row or 1,
                (heading_columns or "").strip(),
                (skip_patterns or "").strip() or None,
            ),
        )
        new_id = cur.lastrowid
        cur.close()
    return {
        "id": new_id,
        "code": code,
        "name_ja": name_ja,
        "name_en": name_en,
        "keywords": keywords,
        "header_row": header_row or 1,
        "heading_columns": heading_columns,
        "skip_patterns": (skip_patterns or "").strip(),
    }


def update_client(
    client_id: int,
    name_ja: str,
    name_en: str,
    code: str,
    keywords: str = "",
    header_row: Optional[int] = 1,
    heading_columns: str = "",
    skip_patterns: Optional[str] = None,
) -> bool:
    """Update an existing client row. Returns True if the client exists.

    When skip_patterns is None, leave the existing skip_patterns value unchanged
    (identity edit without wiping heading-skip settings).
    """
    with _get_connection() as con:
        cur = con.cursor()
        if skip_patterns is None:
            cur.execute(
                "UPDATE ocr_clients SET name_ja=%s, name_en=%s, code=%s, keywords=%s, "
                "header_row=%s, heading_columns=%s WHERE id=%s",
                (
                    name_ja.strip(),
                    name_en.strip(),
                    code.strip(),
                    keywords.strip(),
                    header_row or 1,
                    (heading_columns or "").strip(),
                    client_id,
                ),
            )
        else:
            cur.execute(
                "UPDATE ocr_clients SET name_ja=%s, name_en=%s, code=%s, keywords=%s, "
                "header_row=%s, heading_columns=%s, skip_patterns=%s WHERE id=%s",
                (
                    name_ja.strip(),
                    name_en.strip(),
                    code.strip(),
                    keywords.strip(),
                    header_row or 1,
                    (heading_columns or "").strip(),
                    (skip_patterns or "").strip() or None,
                    client_id,
                ),
            )
        affected = cur.rowcount
        if affected == 0:
            cur.execute("SELECT id FROM ocr_clients WHERE id = %s", (client_id,))
            exists = cur.fetchone() is not None
            cur.close()
            return exists
        cur.close()
    return True


def get_client_by_id(client_id: int) -> Optional[dict]:
    """Retrieve a single client by ID."""
    if not is_connected():
        return None
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute("SELECT * FROM ocr_clients WHERE id = %s", (client_id,))
            row = cur.fetchone()
            cur.close()
            return row
    except Exception as exc:
        logger.error("DB get_client_by_id failed: %s", exc)
        return None


def update_client_heading_format(client_id: int, header_row: int, heading_columns: str, skip_patterns: str = "") -> bool:
    """Update header_row, heading_columns and skip_patterns for a client."""
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute(
            "UPDATE ocr_clients SET header_row = %s, heading_columns = %s, skip_patterns = %s WHERE id = %s",
            (header_row or 1, (heading_columns or "").strip(), (skip_patterns or "").strip(), client_id),
        )
        affected = cur.rowcount
        if affected == 0:
            # MySQL rowcount is 0 when no rows changed AND when row not found.
            # Distinguish the two cases so "same values" doesn't falsely 404.
            cur.execute("SELECT id FROM ocr_clients WHERE id = %s", (client_id,))
            exists = cur.fetchone() is not None
            cur.close()
            return exists
        cur.close()
    return True


def delete_client_by_id(client_id: int) -> bool:
    """Delete a client (jobs' client_id becomes NULL via FK ON DELETE SET NULL)."""
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute("DELETE FROM ocr_clients WHERE id = %s", (client_id,))
        affected = cur.rowcount
        cur.close()
    return affected > 0


def delete_jobs_bulk(job_ids: list) -> int:
    """Delete multiple jobs by job_id. Returns count of deleted rows."""
    if not is_connected() or not job_ids:
        return 0
    try:
        placeholders = ",".join(["%s"] * len(job_ids))
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute(f"DELETE FROM ocr_jobs WHERE job_id IN ({placeholders})", job_ids)
            affected = cur.rowcount
            cur.close()
        return affected
    except Exception as exc:
        logger.error("DB delete_jobs_bulk failed: %s", exc)
        return 0


def delete_job(job_id: str) -> bool:
    """Delete a job and its child rows (cascades to ocr_job_engines + ocr_tables)."""
    if not is_connected():
        return False
    try:
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute("DELETE FROM ocr_jobs WHERE job_id = %s", (job_id,))
            affected = cur.rowcount
            cur.close()
        return affected > 0
    except Exception as exc:
        logger.error("DB delete_job failed: %s", exc)
        return False


def cleanup_stale_jobs(older_than_minutes: int = 5) -> int:
    """Mark processing/queued jobs older than N minutes as error (server restarted)."""
    if not is_connected():
        return 0
    try:
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute(
                """
                UPDATE ocr_jobs
                   SET status        = 'error',
                       error_message = 'Server restarted while processing',
                       updated_at    = %s
                 WHERE status IN ('processing', 'queued')
                   AND created_at < DATE_SUB(%s, INTERVAL %s MINUTE)
                """,
                (datetime.utcnow(), datetime.utcnow(), older_than_minutes),
            )
            affected = cur.rowcount
            cur.close()
        if affected:
            logger.info("Cleaned up %d stale job(s)", affected)
        return affected
    except Exception as exc:
        logger.error("DB cleanup_stale_jobs failed: %s", exc)
        return 0


def _update_job_status(job_id: str, status: str):
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute(
            "UPDATE ocr_jobs SET status = %s, updated_at = %s WHERE job_id = %s",
            (status, datetime.utcnow(), job_id),
        )
        cur.close()


# ---------------------------------------------------------------------------
# Authentication & Session Management (Production Security)
# ---------------------------------------------------------------------------

_PBKDF2_ITERATIONS = 600_000
_MAX_FAILED_ATTEMPTS = 5
_LOCKOUT_MINUTES = 15


def hash_password(password: str) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 with a 32-byte random salt."""
    salt = secrets.token_bytes(32)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash in constant time."""
    try:
        algo, iters_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iters_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def _hash_session_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def _seed_default_admin(cur) -> None:
    """Seed initial admin account into ocr_users if no users exist yet.

    Production (ENVIRONMENT=production) requires a strong ADMIN_PASSWORD and will
    abort startup rather than seeding the known insecure default. Local/dev may
    fall back to the default with a loud warning when ADMIN_PASSWORD is unset.
    """
    try:
        cur.execute("SELECT COUNT(*) FROM ocr_users")
        row = cur.fetchone()
        if row and row[0] == 0:
            admin_user = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
            admin_pass = os.getenv("ADMIN_PASSWORD", "").strip()
            environment = os.getenv("ENVIRONMENT", "development").strip().lower()
            is_production = environment == "production"
            if not admin_pass:
                if is_production:
                    raise ConfigurationError(
                        "ADMIN_PASSWORD is required in production when seeding the initial "
                        "admin user. Set a strong unique ADMIN_PASSWORD before first boot."
                    )
                logger.warning(
                    "ADMIN_PASSWORD env var is not set — seeding insecure development default "
                    "password for '%s'. Set ADMIN_PASSWORD before deploying to production.",
                    admin_user,
                )
                admin_pass = _INSECURE_DEFAULT_ADMIN_PASSWORD
            elif is_production and admin_pass == _INSECURE_DEFAULT_ADMIN_PASSWORD:
                raise ConfigurationError(
                    "ADMIN_PASSWORD must not use the known insecure default in production. "
                    "Choose a strong unique password."
                )
            pw_hash = hash_password(admin_pass)
            cur.execute(
                """
                INSERT INTO ocr_users (username, display_name, role, password_hash, is_active)
                VALUES (%s, %s, 'admin', %s, 1)
                """,
                (admin_user, "管理者 (Admin)", pw_hash),
            )
            logger.info("Seeded default admin user '%s' into ocr_users", admin_user)
    except ConfigurationError:
        raise
    except Exception as exc:
        logger.warning("Could not seed default admin user: %s", exc)


def authenticate_user(username: str, password: str) -> tuple[Optional[dict], str]:
    """
    Verify username + password against `ocr_users`.
    Enforces account lockout after _MAX_FAILED_ATTEMPTS consecutive failures.
    Returns (user_dict, status_code) where status_code is 'ok' | 'invalid' | 'locked' | 'inactive' | 'unavailable'.
    """
    if not is_connected():
        return None, "unavailable"
    uname = (username or "").strip()
    if not uname or not password:
        return None, "invalid"

    now = datetime.utcnow()
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                """
                SELECT id, username, display_name, role, password_hash,
                       is_active, failed_attempts, locked_until
                  FROM ocr_users
                 WHERE LOWER(username) = LOWER(%s)
                 LIMIT 1
                """,
                (uname,),
            )
            user = cur.fetchone()
            if not user:
                # Constant-time dummy work to mitigate username enumeration timing
                hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"dummy_salt_padding", 50_000)
                cur.close()
                return None, "invalid"

            if not user.get("is_active"):
                cur.close()
                return None, "inactive"

            locked_until = user.get("locked_until")
            if locked_until and locked_until > now:
                cur.close()
                return None, "locked"

            # Reset counter if a previous lockout has already expired
            prior_attempts = 0 if locked_until else int(user.get("failed_attempts") or 0)

            if not verify_password(password, user["password_hash"]):
                max_attempts = get_setting_int("login_max_attempts", _MAX_FAILED_ATTEMPTS, min_val=1, max_val=50)
                lockout_mins = get_setting_int("login_lockout_minutes", _LOCKOUT_MINUTES, min_val=1, max_val=1440)
                attempts = prior_attempts + 1
                if attempts >= max_attempts:
                    lock_exp = now + timedelta(minutes=lockout_mins)
                    cur.execute(
                        "UPDATE ocr_users SET failed_attempts = %s, locked_until = %s WHERE id = %s",
                        (attempts, lock_exp, user["id"]),
                    )
                    cur.close()
                    return None, "locked"
                cur.execute(
                    "UPDATE ocr_users SET failed_attempts = %s, locked_until = NULL WHERE id = %s",
                    (attempts, user["id"]),
                )
                cur.close()
                return None, "invalid"

            cur.execute(
                """
                UPDATE ocr_users
                   SET failed_attempts = 0,
                       locked_until    = NULL,
                       last_login_at   = %s
                 WHERE id = %s
                """,
                (now, user["id"]),
            )
            cur.close()
            return {
                "id":           user["id"],
                "username":     user["username"],
                "display_name": user["display_name"],
                "role":         user["role"],
            }, "ok"
    except Exception as exc:
        logger.error("authenticate_user failed: %s", exc)
        return None, "unavailable"


def create_session(user_id: int, ip_address: str = "", user_agent: str = "", ttl_seconds: int = 43200) -> str:
    """Create a cryptographically random 256-bit server-side session and return raw token."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_session_token(raw_token)
    now = datetime.utcnow()
    expires_at = now + timedelta(seconds=ttl_seconds)
    with _get_connection() as con:
        cur = con.cursor()
        # Prune expired sessions opportunistically
        cur.execute("DELETE FROM ocr_sessions WHERE expires_at < %s", (now,))
        cur.execute(
            """
            INSERT INTO ocr_sessions (token_hash, user_id, ip_address, user_agent, expires_at, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (token_hash, user_id, (ip_address or "")[:64], (user_agent or "")[:255], expires_at, now),
        )
        cur.close()
    return raw_token


def get_session_user(raw_token: str) -> Optional[dict]:
    """Validate a raw session cookie token against `ocr_sessions` + `ocr_users`."""
    if not raw_token or not is_connected():
        return None
    token_hash = _hash_session_token(raw_token)
    now = datetime.utcnow()
    try:
        with _get_connection() as con:
            cur = con.cursor(dictionary=True)
            cur.execute(
                """
                SELECT u.id, u.username, u.display_name, u.role
                  FROM ocr_sessions s
                  JOIN ocr_users u ON u.id = s.user_id
                 WHERE s.token_hash = %s
                   AND s.expires_at > %s
                   AND u.is_active = 1
                 LIMIT 1
                """,
                (token_hash, now),
            )
            row = cur.fetchone()
            cur.close()
            return row
    except Exception as exc:
        logger.error("get_session_user failed: %s", exc)
        return None


def delete_session(raw_token: str) -> None:
    """Revoke a session immediately on logout."""
    if not raw_token or not is_connected():
        return
    token_hash = _hash_session_token(raw_token)
    try:
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute("DELETE FROM ocr_sessions WHERE token_hash = %s", (token_hash,))
            cur.close()
    except Exception as exc:
        logger.error("delete_session failed: %s", exc)


def delete_user_sessions(user_id: int, keep_token: str = "") -> None:
    """Revoke all sessions for a user (optionally keeping current session)."""
    if not is_connected():
        return
    try:
        with _get_connection() as con:
            cur = con.cursor()
            if keep_token:
                cur.execute(
                    "DELETE FROM ocr_sessions WHERE user_id = %s AND token_hash != %s",
                    (user_id, _hash_session_token(keep_token)),
                )
            else:
                cur.execute("DELETE FROM ocr_sessions WHERE user_id = %s", (user_id,))
            cur.close()
    except Exception as exc:
        logger.error("delete_user_sessions failed: %s", exc)


def change_user_password(user_id: int, current_password: str, new_password: str, current_token: str = "") -> tuple[bool, str]:
    """Verify current password, update to new strong password, and revoke other sessions."""
    if not is_connected():
        return False, "Database unavailable"
    if len(new_password or "") < 8:
        return False, "新しいパスワードは8文字以上にしてください"
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        cur.execute("SELECT id, password_hash FROM ocr_users WHERE id = %s LIMIT 1", (user_id,))
        user = cur.fetchone()
        if not user or not verify_password(current_password, user["password_hash"]):
            cur.close()
            return False, "現在のパスワードが正しくありません"
        new_hash = hash_password(new_password)
        cur.execute(
            "UPDATE ocr_users SET password_hash = %s, failed_attempts = 0, locked_until = NULL WHERE id = %s",
            (new_hash, user_id),
        )
        cur.close()
    delete_user_sessions(user_id, keep_token=current_token)
    return True, "パスワードを更新しました"


def list_users() -> list[dict]:
    """List all registered users (admin view; never returns password_hash)."""
    if not is_connected():
        return []
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        cur.execute(
            """
            SELECT id, username, display_name, role, is_active, last_login_at, created_at
              FROM ocr_users
             ORDER BY id ASC
            """
        )
        rows = cur.fetchall()
        cur.close()
        return rows


def create_user(username: str, password: str, display_name: str = "", role: str = "user") -> dict:
    """Create a new user account."""
    uname = (username or "").strip()
    if not uname or len(uname) < 3:
        raise ValueError("ユーザー名は3文字以上にしてください")
    if len(password or "") < 8:
        raise ValueError("パスワードは8文字以上にしてください")
    safe_role = "admin" if role == "admin" else "user"
    pw_hash = hash_password(password)
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute(
            """
            INSERT INTO ocr_users (username, display_name, role, password_hash, is_active)
            VALUES (%s, %s, %s, %s, 1)
            """,
            (uname, (display_name or uname).strip(), safe_role, pw_hash),
        )
        new_id = cur.lastrowid
        cur.close()
    return {"id": new_id, "username": uname, "display_name": display_name or uname, "role": safe_role, "is_active": 1}


def delete_user(user_id: int) -> bool:
    """Delete a user by ID (cascades to sessions)."""
    with _get_connection() as con:
        cur = con.cursor()
        cur.execute("DELETE FROM ocr_users WHERE id = %s", (user_id,))
        affected = cur.rowcount
        cur.close()
    return affected > 0


# ═══════════════════════════════════════════════════════════════════════════
# Dynamic Runtime Settings (ocr_settings)
# ═══════════════════════════════════════════════════════════════════════════

_SECRET_MASK = "••••••••"

_DEFAULT_SETTINGS = [
    ("session_ttl_seconds", os.getenv("SESSION_TTL_SECONDS", "43200"), "int", "security", "セッション有効期限 (秒、例: 43200 = 12時間)", 0),
    ("login_max_attempts", "5", "int", "security", "ロックアウトまでの最大ログイン失敗回数", 0),
    ("login_lockout_minutes", "15", "int", "security", "アカウントロックアウト時間 (分)", 0),
    ("login_rate_limit_per_min", "20", "int", "security", "IPごとのログイン試行上限 (回/分)", 0),
    ("max_file_size_mb", "50", "int", "ocr", "アップロード最大ファイルサイズ (MB)", 0),
    ("max_queued_jobs", os.getenv("MAX_QUEUED_JOBS", "20"), "int", "ocr", "同時キューイング可能なOCRジョブ上限数", 0),
    ("ocr_api_key", os.getenv("OCR_API_KEY", "").strip(), "string", "security", "外部連携用 X-API-Key (空欄の場合は無効)", 1),
    ("cors_origins", os.getenv("CORS_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080"), "string", "network", "許可するCORSオリジン (カンマ区切り)", 0),
    # Order-items share API (scoped key for other web apps)
    ("order_share_enabled", "0", "string", "share", "発注データ共有APIを有効化 (1=ON / 0=OFF)", 0),
    ("order_share_api_key", "", "string", "share", "共有専用 API Key (X-API-Key)。管理用キーとは別", 1),
    ("order_share_clients", "*", "string", "share", "共有を許可する取引先コード (カンマ区切り、* で全取引先)", 0),
    ("order_share_cors_origins", "*", "string", "share", "共有API向けCORSオリジン (カンマ区切り、* で全許可)", 0),
    ("order_share_allow_read", "1", "string", "share", "共有API: Read (GET) を許可 (1=ON / 0=OFF)", 0),
    ("order_share_allow_create", "0", "string", "share", "共有API: Create (POST) を許可 (1=ON / 0=OFF)", 0),
    ("order_share_allow_update", "0", "string", "share", "共有API: Update (PUT) を許可 (1=ON / 0=OFF)", 0),
    ("order_share_allow_delete", "0", "string", "share", "共有API: Delete (DELETE) を許可 (1=ON / 0=OFF)", 0),
]

_INT_SETTING_BOUNDS = {
    "session_ttl_seconds": (300, 2592000),
    "login_max_attempts": (1, 50),
    "login_lockout_minutes": (1, 1440),
    "login_rate_limit_per_min": (1, 600),
    "max_file_size_mb": (1, 500),
    "max_queued_jobs": (1, 200),
}


def _seed_default_settings(cur) -> None:
    """Insert default runtime settings into ocr_settings if not already present."""
    try:
        for key, val, vtype, cat, desc, is_sec in _DEFAULT_SETTINGS:
            cur.execute(
                """
                INSERT IGNORE INTO ocr_settings
                    (setting_key, setting_value, value_type, category, description, is_secret, updated_by)
                VALUES (%s, %s, %s, %s, %s, %s, 'system')
                """,
                (key, str(val), vtype, cat, desc, is_sec),
            )
    except Exception as exc:
        logger.warning("Could not seed default settings: %s", exc)


def ensure_default_settings() -> None:
    """Public: insert any missing default settings (safe to call at runtime)."""
    if not is_connected():
        return
    try:
        with _get_connection() as con:
            cur = con.cursor()
            _seed_default_settings(cur)
            cur.close()
    except Exception as exc:
        logger.warning("ensure_default_settings failed: %s", exc)


def get_setting(key: str, default: str = "") -> str:
    """Fetch a single setting value from ocr_settings, returning default if unavailable."""
    if not is_connected():
        return default
    try:
        with _get_connection() as con:
            cur = con.cursor()
            cur.execute("SELECT setting_value FROM ocr_settings WHERE setting_key = %s LIMIT 1", (key,))
            row = cur.fetchone()
            cur.close()
        if row is not None and row[0] is not None:
            return str(row[0])
    except Exception:
        pass
    return default


def get_setting_int(key: str, default: int = 0, min_val: Optional[int] = None, max_val: Optional[int] = None) -> int:
    """Fetch an integer setting from ocr_settings with optional clamping."""
    raw = get_setting(key, str(default))
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        val = default
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def get_all_settings(mask_secrets: bool = True) -> list[dict]:
    """Return all settings ordered by category and key."""
    if not is_connected():
        return []
    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        cur.execute(
            """
            SELECT setting_key, setting_value, value_type, category,
                   description, is_secret, updated_by, updated_at
              FROM ocr_settings
             ORDER BY category ASC, setting_key ASC
            """
        )
        rows = cur.fetchall()
        cur.close()
    for r in rows:
        has_val = bool(r.get("setting_value"))
        r["has_value"] = has_val
        if mask_secrets and r.get("is_secret") and has_val:
            r["setting_value"] = _SECRET_MASK
        if r.get("updated_at") is not None:
            r["updated_at"] = str(r["updated_at"])
    return rows


def update_settings(updates: dict, updated_by: str = "admin") -> list[dict]:
    """Validate and update existing keys in ocr_settings."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("更新する設定が指定されていません")

    with _get_connection() as con:
        cur = con.cursor(dictionary=True)
        cur.execute("SELECT setting_key, value_type, is_secret FROM ocr_settings")
        meta = {row["setting_key"]: row for row in cur.fetchall()}

        for key, raw_val in updates.items():
            if key not in meta:
                cur.close()
                raise ValueError(f"不明な設定キーです: {key}")
            val_str = "" if raw_val is None else str(raw_val).strip()
            if meta[key]["is_secret"] and val_str == _SECRET_MASK:
                # Leave secret unchanged when UI submits the mask placeholder
                continue
            if meta[key]["value_type"] == "int":
                try:
                    num = int(val_str)
                except ValueError:
                    cur.close()
                    raise ValueError(f"{key} は整数で指定してください")
                if key in _INT_SETTING_BOUNDS:
                    lo, hi = _INT_SETTING_BOUNDS[key]
                    if num < lo or num > hi:
                        cur.close()
                        raise ValueError(f"{key} は {lo}〜{hi} の範囲で指定してください")
                val_str = str(num)
            cur.execute(
                """
                UPDATE ocr_settings
                   SET setting_value = %s,
                       updated_by    = %s
                 WHERE setting_key   = %s
                """,
                (val_str, (updated_by or "admin")[:100], key),
            )
        cur.close()
    return get_all_settings(mask_secrets=True)


