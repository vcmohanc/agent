"""
Per-client product-line tables for 発注一覧 extracted rows.

Each seeded client gets its own table: order_items_<client_code>

Special case — haibukiya (and national same-layout):
  Professional normalized schema with English snake_case columns and
  daily_qty JSON (no per-week sparse date columns).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

logger = logging.getLogger(__name__)

# Fallback headings when ocr_clients.heading_columns is empty (legacy/generic tables).
DEFAULT_HEADING_COLUMNS: dict[str, list[str]] = {
    "national": [
        "品目", "産地", "栽培区分", "規格・入数",
        "単価/p（税別）", "単価/cs", "JANコード", "備考・今週の産地状況",
    ],
    "props_japan": ["商品コード", "商品名", "規格", "数量", "単価", "金額"],
    "rosen": ["商品コード", "商品名", "入り数", "原価", "総数"],
    "worlddelica": ["納品日", "商品名", "数量", "単位", "備考"],
    "greenwald": ["発注日", "商品名", "規格", "入数", "ケース数", "価格（CS）", "合計"],
    "santoku": ["商品名", "産地", "規格", "総計"],
    "haibukiya": [
        "品目", "産地", "栽培区分", "規格・入数",
        "単価/p（税別）", "単価/cs", "JANコード", "備考・今週の産地状況",
    ],
    "sanchoku": ["品目", "単位", "（月）", "（火）", "（水）", "（木）", "（金）", "（土）"],
    "joso": ["発注日", "納期", "OCR No.", "商品名", "規格", "納品数", "単価", "入数", "発注数"],
    "fusui_project": ["発注日", "商品コード", "商品名", "規格数量", "C/S入数", "数量", "単価", "金額"],
    "nanohana": ["注文No", "商品名", "規格容量", "納入価格", "date", "C / P", "総数"],
    "chiba_auto": ["品目", "単位"],
}

# Clients that use the professional haibukiya-layout schema.
_HAIBUKIYA_LAYOUT_CODES = frozenset({"haibukiya", "national"})

_HAI_FIELD_MAP = {
    "品目": "item_name",
    "産地": "origin",
    "栽培区分": "cultivation",
    "規格・入数": "spec_pack",
    "単価/p（税別）": "price_per_pack",
    "単価/p": "price_per_pack",
    "単価/cs": "price_per_case",
    "JANコード": "jan_code",
    "JAN": "jan_code",
    "備考・今週の産地状況": "remarks",
    "備考": "remarks",
}

_HAI_DATE_HEADER_RE = re.compile(
    r"^\s*(\d{1,2})\s*[/／月]\s*(\d{1,2})\s*(?:日)?\s*"
    r"(?:[（(]?\s*([月火水木金土日])\s*[）)]?)?\s*(変更)?\s*$"
)

_DEDICATED_ROW_KEYS = (
    "paddle_extracted_rows",
    "wald_extracted_rows",
    "greenwald_extracted_rows",
    "santoku_extracted_rows",
    "haibukiya_extracted_rows",
    "rosen_extracted_rows",
    "fusui_extracted_rows",
    "joso_extracted_rows",
    "chiba_auto_extracted_rows",
    "nanohana_extracted_rows",
)


def _sql_ident(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def safe_client_code(code: str) -> str:
    code = (code or "").strip().lower().replace(" ", "_").replace("-", "_")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", code):
        raise ValueError(f"unsafe client code for order_items table: {code!r}")
    return code


def table_name_for_code(code: str) -> str:
    return f"order_items_{safe_client_code(code)}"


def parse_heading_list(raw_cols: str) -> list[str]:
    if not raw_cols:
        return []
    parts = re.split(r"\r?\n|,|、|\t|\|", str(raw_cols))
    cols: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = part.strip().strip('"').strip("'")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            cols.append(cleaned)
    return cols


def headings_for_client(client: dict) -> list[str]:
    code = safe_client_code(client.get("code") or "")
    cols = parse_heading_list(client.get("heading_columns") or "")
    if cols:
        return cols
    return list(DEFAULT_HEADING_COLUMNS.get(code, ["商品コード", "商品名", "規格", "数量", "単価", "金額"]))


def extract_order_item_rows(result: Optional[dict]) -> list[dict]:
    """Pull structured product-line dicts from an OCR result (same priority as export)."""
    if not isinstance(result, dict):
        return []

    for key in _DEDICATED_ROW_KEYS:
        rows = result.get(key)
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return [r for r in rows if isinstance(r, dict)]

    for tbl in result.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        ex = tbl.get("client_extracted_rows")
        if isinstance(ex, list) and ex and isinstance(ex[0], dict):
            return [r for r in ex if isinstance(r, dict)]

    for cs in result.get("custom_sheets") or []:
        if not isinstance(cs, dict) or cs.get("name") == "Full Text":
            continue
        sheet_rows = cs.get("rows")
        if not isinstance(sheet_rows, list) or len(sheet_rows) < 2:
            continue
        hdr_idx = int(cs.get("headerIdx") or 0) if cs.get("hasHeader") else 0
        if hdr_idx < 0 or hdr_idx >= len(sheet_rows):
            continue
        headers = [str(c).strip() for c in (sheet_rows[hdr_idx] or [])]
        if not any(headers):
            continue
        out: list[dict] = []
        for r in sheet_rows[hdr_idx + 1:]:
            if not isinstance(r, (list, tuple)):
                continue
            row_dict = {
                headers[i] if i < len(headers) and headers[i] else f"col_{i}": (
                    "" if v is None else str(v)
                )
                for i, v in enumerate(r)
            }
            if any(str(v).strip() for v in row_dict.values()):
                out.append(row_dict)
        if out:
            return out

    return []


def _table_exists(cur, table: str) -> bool:
    cur.execute(
        """
        SELECT 1 FROM INFORMATION_SCHEMA.TABLES
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = %s
         LIMIT 1
        """,
        (table,),
    )
    return cur.fetchone() is not None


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


def _drop_job_foreign_keys(cur, table: str) -> int:
    """Drop any FOREIGN KEY on `table` referencing `ocr_jobs`.

    order_items_* (発注送信 data) is permanent and separated from ocr_jobs
    (発注一覧 / Job History), so deleting jobs must never cascade-delete
    order_items rows.
    """
    if not _table_exists(cur, table):
        return 0
    cur.execute(
        """
        SELECT DISTINCT CONSTRAINT_NAME
          FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME = %s
           AND REFERENCED_TABLE_NAME = 'ocr_jobs'
           AND CONSTRAINT_NAME IS NOT NULL
        """,
        (table,),
    )
    rows = cur.fetchall() or []
    dropped = 0
    for row in rows:
        cname = row.get("CONSTRAINT_NAME") if isinstance(row, dict) else row[0]
        if not cname:
            continue
        cur.execute(
            f"ALTER TABLE {_sql_ident(table)} DROP FOREIGN KEY {_sql_ident(str(cname))}"
        )
        dropped += 1
        logger.info("Dropped job FK %s from %s (order_items decoupled from ocr_jobs)", cname, table)
    return dropped


def _create_order_items_table(cur, code: str, headings: list[str]) -> str:
    table = table_name_for_code(code)
    if code in _HAIBUKIYA_LAYOUT_CODES:
        return _ensure_haibukiya_layout_table(cur, code)

    fk_client = f"fk_{table}_client"[:64]
    col_ddl = []
    for h in headings:
        col_ddl.append(f"  {_sql_ident(h)} TEXT NULL")
    cols_sql = ",\n".join(col_ddl)
    if cols_sql:
        cols_sql = cols_sql + ",\n"
    ddl = f"""
    CREATE TABLE IF NOT EXISTS {_sql_ident(table)} (
        id          INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        client_id   INT UNSIGNED NOT NULL,
        job_id      VARCHAR(36)  NOT NULL,
        row_index   INT UNSIGNED NOT NULL DEFAULT 0,
{cols_sql}        extra_json  JSON         NULL,
        row_json    JSON         NULL,
        created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_client (client_id),
        INDEX idx_job (job_id),
        INDEX idx_client_job (client_id, job_id),
        CONSTRAINT {_sql_ident(fk_client)} FOREIGN KEY (client_id)
            REFERENCES ocr_clients (id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    cur.execute(ddl)
    _drop_job_foreign_keys(cur, table)
    return table


def _ensure_heading_columns(cur, table: str, headings: list[str]) -> None:
    for h in headings:
        if not _column_exists(cur, table, h):
            cur.execute(
                f"ALTER TABLE {_sql_ident(table)} ADD COLUMN {_sql_ident(h)} TEXT NULL"
            )


def _haibukiya_layout_is_legacy(cur, table: str) -> bool:
    """True when the old sparse Japanese/date-column schema is still present."""
    if not _table_exists(cur, table):
        return False
    # Professional schema has item_name; legacy has 品目 and/or MM/DD date cols.
    if _column_exists(cur, table, "item_name"):
        return False
    if _column_exists(cur, table, "品目"):
        return True
    cur.execute(
        """
        SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
        """,
        (table,),
    )
    for row in cur.fetchall() or []:
        name = row[0] if not isinstance(row, dict) else row.get("COLUMN_NAME")
        if name and _HAI_DATE_HEADER_RE.match(str(name)):
            return True
    return False


def _ensure_haibukiya_layout_table(cur, code: str) -> str:
    """
    Professional schema for 灰吹屋 / ナショナル麻布 weekly order sheets.

    Fixed product attributes + daily_qty JSON (no sparse per-week columns).
    """
    table = table_name_for_code(code)
    if _haibukiya_layout_is_legacy(cur, table):
        logger.info("Rebuilding legacy %s into professional schema", table)
        cur.execute(f"DROP TABLE IF EXISTS {_sql_ident(table)}")

    fk_client = f"fk_{table}_client"[:64]
    ddl = f"""
    CREATE TABLE IF NOT EXISTS {_sql_ident(table)} (
        id              BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        client_id       INT UNSIGNED  NOT NULL,
        job_id          CHAR(36)      NOT NULL,
        row_no          INT UNSIGNED  NOT NULL DEFAULT 0,
        item_name       VARCHAR(255)  NULL COMMENT '品目',
        origin          VARCHAR(255)  NULL COMMENT '産地',
        cultivation     VARCHAR(128)  NULL COMMENT '栽培区分',
        spec_pack       VARCHAR(128)  NULL COMMENT '規格・入数',
        price_per_pack  DECIMAL(12,2) NULL COMMENT '単価/p（税別）',
        price_per_case  DECIMAL(12,2) NULL COMMENT '単価/cs',
        jan_code        VARCHAR(32)   NULL COMMENT 'JANコード',
        remarks         TEXT          NULL COMMENT '備考・今週の産地状況',
        week_start      DATE          NULL COMMENT '週の開始日 (最初の納品日)',
        daily_qty       JSON          NULL COMMENT '[{{date,weekday,qty,change_qty}}, ...]',
        source_row      JSON          NULL COMMENT '元の抽出/編集行',
        sent_at         DATETIME(3)   NULL COMMENT '発注送信日時',
        send_batch_id   VARCHAR(36)   NULL COMMENT '送信バッチID',
        created_at      DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
        updated_at      DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                                      ON UPDATE CURRENT_TIMESTAMP(3),
        UNIQUE KEY uq_job_row (job_id, row_no),
        KEY idx_client_week (client_id, week_start),
        KEY idx_jan (jan_code),
        KEY idx_item (item_name),
        KEY idx_job (job_id),
        KEY idx_sent (sent_at),
        CONSTRAINT {_sql_ident(fk_client)} FOREIGN KEY (client_id)
            REFERENCES ocr_clients (id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """
    cur.execute(ddl)
    _drop_job_foreign_keys(cur, table)
    _ensure_send_columns(cur, table)
    return table


def _ensure_send_columns(cur, table: str) -> None:
    """Add sent_at / send_batch_id when missing (legacy + professional tables)."""
    if not _table_exists(cur, table):
        return
    if not _column_exists(cur, table, "sent_at"):
        cur.execute(
            f"ALTER TABLE {_sql_ident(table)} "
            f"ADD COLUMN sent_at DATETIME(3) NULL COMMENT '発注送信日時'"
        )
    if not _column_exists(cur, table, "send_batch_id"):
        cur.execute(
            f"ALTER TABLE {_sql_ident(table)} "
            f"ADD COLUMN send_batch_id VARCHAR(36) NULL COMMENT '送信バッチID'"
        )
    if not _index_exists_local(cur, table, "idx_sent"):
        try:
            cur.execute(f"ALTER TABLE {_sql_ident(table)} ADD INDEX idx_sent (sent_at)")
        except Exception:
            pass


def _index_exists_local(cur, table: str, index_name: str) -> bool:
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


def ensure_order_send_log(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS order_send_log (
            id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
            batch_id      CHAR(36)      NOT NULL,
            client_id     INT UNSIGNED  NOT NULL,
            client_code   VARCHAR(64)   NOT NULL,
            job_ids_json  JSON          NOT NULL,
            item_count    INT UNSIGNED  NOT NULL DEFAULT 0,
            payload_json  JSON          NULL,
            note          VARCHAR(255)  NULL,
            created_at    DATETIME(3)   NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
            UNIQUE KEY uq_batch (batch_id),
            KEY idx_client_created (client_id, created_at),
            CONSTRAINT fk_send_log_client FOREIGN KEY (client_id)
                REFERENCES ocr_clients (id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )


def ensure_order_item_tables(cur, clients: list[dict], seed_codes: list[str]) -> list[str]:
    """
    Create/upgrade order_items_<code> for every seeded client code.
    `clients` should be rows from ocr_clients (id/code/heading_columns).
    """
    by_code = {
        safe_client_code(c["code"]): c
        for c in clients
        if c.get("code") and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_ ]*", str(c["code"]))
    }
    created: list[str] = []
    for raw_code in seed_codes:
        try:
            code = safe_client_code(raw_code)
        except ValueError:
            continue
        client = by_code.get(code) or {"code": code, "heading_columns": ""}
        headings = headings_for_client(client)
        table = _create_order_items_table(cur, code, headings)
        if code not in _HAIBUKIYA_LAYOUT_CODES:
            _ensure_heading_columns(cur, table, headings)
        _ensure_send_columns(cur, table)
        created.append(table)
    # Also decouple any non-seed custom order_items_* tables already present in DB
    cur.execute(
        """
        SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME LIKE 'order\\_items\\_%'
        """
    )
    for row in cur.fetchall() or []:
        tname = row.get("TABLE_NAME") if isinstance(row, dict) else row[0]
        if tname:
            _drop_job_foreign_keys(cur, str(tname))
    ensure_order_send_log(cur)
    return created


def purge_order_items_for_job(cur, job_id: str, seed_codes: list[str]) -> None:
    """Remove this job's line items from every per-client table."""
    if not job_id:
        return
    for raw_code in seed_codes:
        try:
            table = table_name_for_code(raw_code)
        except ValueError:
            continue
        if not _table_exists(cur, table):
            continue
        cur.execute(f"DELETE FROM {_sql_ident(table)} WHERE job_id = %s", (job_id,))


def _to_decimal(val) -> Optional[Decimal]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("¥", "").replace("円", "")
    if not s:
        return None
    # Keep leading number (e.g. "155円" / "1,225")
    m = re.match(r"^-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return Decimal(m.group(0))
    except (InvalidOperation, ValueError):
        return None


def _to_qty(val) -> Optional[Decimal]:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in {"-", "—", "－", "・"}:
        return None
    return _to_decimal(s)


def _guess_year(result: Optional[dict], month: int) -> int:
    """Infer calendar year for MM/DD headers from result metadata."""
    year = datetime.utcnow().year
    if isinstance(result, dict):
        for key in ("headingBaseDate", "heading_base_date", "order_date", "week_start"):
            raw = result.get(key)
            if isinstance(raw, str) and re.match(r"^\d{4}-\d{2}-\d{2}", raw):
                try:
                    return int(raw[:4])
                except ValueError:
                    pass
        # Filename patterns: 2026年11月 / 2026-11 / 202611
        blob = " ".join(
            str(result.get(k) or "")
            for k in ("filename", "fused_text", "text")
        )
        m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", blob)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            # If header month is Jan and file says Dec of Y, week may cross year — keep file year.
            return y
        m = re.search(r"(20\d{2})[-_/](\d{1,2})", blob)
        if m:
            return int(m.group(1))
    # Year rollover heuristic: Dec data seen in Jan → previous year
    now = datetime.utcnow()
    if month == 12 and now.month == 1:
        return now.year - 1
    if month <= 2 and now.month >= 11:
        return now.year + 1
    return year


def _parse_hai_date_header(label: str, result: Optional[dict]) -> Optional[dict]:
    """
    Parse '11/9（月）' / '11/9（月）変更' → {date, weekday, is_change}.
    """
    m = _HAI_DATE_HEADER_RE.match(str(label or "").strip())
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    weekday = m.group(3) or ""
    is_change = bool(m.group(4))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    year = _guess_year(result, month)
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    return {"date": d.isoformat(), "weekday": weekday, "is_change": is_change}


def _is_blank_cell(val) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    return (not s) or s in {"-", "—", "－", "・", "なし", "無し"}


def _strip_empty_date_columns(rows: list[dict], result: Optional[dict]) -> list[dict]:
    """
    Drop date / 変更 columns that are empty in every row (like blank 11/10・11/11 grid).
    Also omit blank date cells from kept columns in the saved source_row.
    """
    if not rows:
        return rows

    date_keys: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for k in row.keys():
            key = str(k).strip()
            if key in seen:
                continue
            if _parse_hai_date_header(key, result):
                seen.add(key)
                date_keys.append(key)

    keep_keys = {
        key for key in date_keys
        if any(
            (isinstance(row, dict) and not _is_blank_cell(row.get(key)))
            for row in rows
        )
    }

    cleaned: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        new_row: dict = {}
        for k, v in row.items():
            key = str(k).strip()
            parsed = _parse_hai_date_header(key, result)
            if parsed:
                if key not in keep_keys:
                    continue  # whole column empty → skip
                if _is_blank_cell(v):
                    continue  # blank cell in a used column → omit
            new_row[key] = v
        cleaned.append(new_row)
    return cleaned


def _normalize_haibukiya_row(row: dict, result: Optional[dict], row_no: int) -> Optional[dict]:
    soft = {str(k).strip(): v for k, v in row.items()}
    fields = {
        "item_name": None,
        "origin": None,
        "cultivation": None,
        "spec_pack": None,
        "price_per_pack": None,
        "price_per_case": None,
        "jan_code": None,
        "remarks": None,
    }
    daily: dict[str, dict] = {}
    source_clean: dict = {}

    for key, val in soft.items():
        if key in _HAI_FIELD_MAP:
            dest = _HAI_FIELD_MAP[key]
            if dest in ("price_per_pack", "price_per_case"):
                fields[dest] = _to_decimal(val)
            elif dest == "jan_code":
                fields[dest] = re.sub(r"\s+", "", str(val or "")) or None
            else:
                s = "" if val is None else str(val).strip()
                fields[dest] = s or None
            source_clean[key] = val
            continue

        parsed = _parse_hai_date_header(key, result)
        if not parsed:
            # Non-date extra: keep only non-blank
            if not _is_blank_cell(val):
                source_clean[key] = val
            continue

        qty = _to_qty(val)
        if qty is None:
            # Empty date cell → skip (do not create daily slot / source key)
            continue

        source_clean[key] = val
        slot = daily.setdefault(
            parsed["date"],
            {
                "date": parsed["date"],
                "weekday": parsed["weekday"],
                "qty": None,
                "change_qty": None,
            },
        )
        if parsed["weekday"] and not slot["weekday"]:
            slot["weekday"] = parsed["weekday"]
        if parsed["is_change"]:
            slot["change_qty"] = float(qty)
        else:
            slot["qty"] = float(qty)

    if not any(
        [
            fields["item_name"],
            fields["jan_code"],
            fields["origin"],
            daily,
        ]
    ):
        return None

    daily_list = sorted(daily.values(), key=lambda x: x["date"])
    week_start = daily_list[0]["date"] if daily_list else None
    return {
        "row_no": row_no,
        **fields,
        "week_start": week_start,
        "daily_qty": daily_list,
        "source_row": source_clean,
    }


def _sync_haibukiya_layout(
    cur,
    *,
    job_id: str,
    client: dict,
    result: Optional[dict],
    code: str,
) -> int:
    table = _ensure_haibukiya_layout_table(cur, code)
    cur.execute(f"DELETE FROM {_sql_ident(table)} WHERE job_id = %s", (job_id,))
    rows = extract_order_item_rows(result)
    if not rows:
        return 0
    # Entirely blank date columns (e.g. empty 11/10・11/11・変更) are dropped before insert.
    rows = _strip_empty_date_columns(rows, result)
    if not rows:
        return 0

    insert_sql = f"""
        INSERT INTO {_sql_ident(table)}
            (client_id, job_id, row_no, item_name, origin, cultivation, spec_pack,
             price_per_pack, price_per_case, jan_code, remarks,
             week_start, daily_qty, source_row)
        VALUES
            (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    client_id = int(client["id"])
    inserted = 0
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        norm = _normalize_haibukiya_row(row, result, idx)
        if not norm:
            continue
        cur.execute(
            insert_sql,
            (
                client_id,
                job_id,
                norm["row_no"],
                norm["item_name"],
                norm["origin"],
                norm["cultivation"],
                norm["spec_pack"],
                norm["price_per_pack"],
                norm["price_per_case"],
                norm["jan_code"],
                norm["remarks"],
                norm["week_start"],
                json.dumps(norm["daily_qty"], ensure_ascii=False),
                json.dumps(norm["source_row"], ensure_ascii=False, default=str),
            ),
        )
        inserted += 1
    return inserted


def sync_order_items_for_job(
    cur,
    *,
    job_id: str,
    client: Optional[dict],
    result: Optional[dict],
    seed_codes: list[str],
) -> int:
    """
    Replace product-line rows for this job in the matching client table.
    Returns number of inserted rows (0 if no client / no rows).
    """
    purge_order_items_for_job(cur, job_id, seed_codes)
    if not client or not client.get("id") or not client.get("code"):
        return 0
    try:
        code = safe_client_code(client["code"])
    except ValueError:
        logger.warning("skip order_items sync — unsafe code %r", client.get("code"))
        return 0
    if code not in {safe_client_code(c) for c in seed_codes}:
        return 0

    if code in _HAIBUKIYA_LAYOUT_CODES:
        return _sync_haibukiya_layout(
            cur, job_id=job_id, client=client, result=result, code=code
        )

    base_headings = headings_for_client(client)
    table = _create_order_items_table(cur, code, base_headings)
    _ensure_heading_columns(cur, table, base_headings)

    rows = extract_order_item_rows(result)
    if not rows:
        return 0

    # Keep legacy tables stable: only fixed headings as columns; extras → extra_json.
    # (Do NOT promote week-date keys to columns — that created the sparse mess.)
    col_names = ["client_id", "job_id", "row_index", *base_headings, "extra_json", "row_json"]
    placeholders = ", ".join(["%s"] * len(col_names))
    cols_sql = ", ".join(_sql_ident(c) for c in col_names)
    insert_sql = f"INSERT INTO {_sql_ident(table)} ({cols_sql}) VALUES ({placeholders})"

    inserted = 0
    client_id = int(client["id"])
    heading_set = set(base_headings)
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        values = [client_id, job_id, idx]
        extras: dict = {}
        soft = {str(k).strip(): v for k, v in row.items()}
        for h in base_headings:
            val = soft.get(h)
            values.append(None if val is None else str(val))
        for k, v in soft.items():
            if k not in heading_set:
                extras[k] = None if v is None else str(v)
        values.append(json.dumps(extras, ensure_ascii=False) if extras else None)
        values.append(json.dumps(row, ensure_ascii=False, default=str))
        cur.execute(insert_sql, tuple(values))
        inserted += 1
    return inserted


def backfill_order_items(
    cur,
    *,
    seed_codes: list[str],
    clients: list[dict],
    only_if_empty: bool = True,
    only_codes: Optional[list[str]] = None,
) -> int:
    """Populate per-client tables from existing ocr_jobs.result_json."""
    target_codes = [safe_client_code(c) for c in (only_codes or seed_codes)]
    if only_if_empty:
        any_rows = False
        for code in target_codes:
            table = table_name_for_code(code)
            if not _table_exists(cur, table):
                continue
            cur.execute(f"SELECT 1 FROM {_sql_ident(table)} LIMIT 1")
            if cur.fetchone():
                any_rows = True
                break
        if any_rows:
            return 0

    by_id = {int(c["id"]): c for c in clients if c.get("id")}
    code_to_id = {
        safe_client_code(c["code"]): int(c["id"])
        for c in clients
        if c.get("id") and c.get("code")
    }
    wanted_ids = {code_to_id[c] for c in target_codes if c in code_to_id}
    if not wanted_ids:
        return 0

    placeholders = ",".join(["%s"] * len(wanted_ids))
    cur.execute(
        f"""
        SELECT job_id, client_id, result_json
          FROM ocr_jobs
         WHERE status = 'done'
           AND client_id IN ({placeholders})
           AND result_json IS NOT NULL
           AND result_json != ''
        """,
        tuple(wanted_ids),
    )
    jobs = cur.fetchall() or []
    total = 0
    for job in jobs:
        if isinstance(job, dict):
            job_id = job["job_id"]
            client_id = job["client_id"]
            raw_json = job["result_json"]
        else:
            job_id, client_id, raw_json = job[0], job[1], job[2]
        client = by_id.get(int(client_id)) if client_id else None
        if not client:
            continue
        try:
            result = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
        except Exception:
            continue
        if not isinstance(result, dict):
            continue
        total += sync_order_items_for_job(
            cur,
            job_id=job_id,
            client=client,
            result=result,
            seed_codes=seed_codes,
        )
    return total


def migrate_haibukiya_layout_tables(cur, clients: list[dict], seed_codes: list[str]) -> dict:
    """
    Rebuild haibukiya/national tables to the professional schema and re-backfill.
    Returns stats dict.
    """
    rebuilt = []
    for code in _HAIBUKIYA_LAYOUT_CODES:
        if code not in {safe_client_code(c) for c in seed_codes}:
            continue
        table = table_name_for_code(code)
        was_legacy = _haibukiya_layout_is_legacy(cur, table)
        _ensure_haibukiya_layout_table(cur, code)
        if was_legacy or not _column_exists(cur, table, "item_name"):
            rebuilt.append(code)

    filled = 0
    if rebuilt:
        filled = backfill_order_items(
            cur,
            seed_codes=seed_codes,
            clients=clients,
            only_if_empty=False,
            only_codes=rebuilt,
        )
    return {"rebuilt": rebuilt, "rows": filled}


def _serialize_cell(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ", timespec="seconds") if isinstance(v, datetime) else v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", errors="replace")
    return v


def display_columns_for_client(client: dict) -> list[dict]:
    """
    Column descriptors for the 発注送信 grid, matching each client's format.
    {key, label, format?}
    """
    code = safe_client_code(client.get("code") or "")
    if code in _HAIBUKIYA_LAYOUT_CODES:
        return [
            {"key": "item_name", "label": "品目"},
            {"key": "origin", "label": "産地"},
            {"key": "cultivation", "label": "栽培区分"},
            {"key": "spec_pack", "label": "規格・入数"},
            {"key": "price_per_pack", "label": "単価/p（税別）"},
            {"key": "price_per_case", "label": "単価/cs"},
            {"key": "jan_code", "label": "JANコード"},
            {"key": "remarks", "label": "備考"},
            {"key": "week_start", "label": "週開始"},
            {"key": "daily_qty", "label": "数量(日別)", "format": "daily_qty"},
        ]
    headings = headings_for_client(client)
    cols = [{"key": h, "label": h} for h in headings]
    return cols


def list_order_items(
    cur,
    *,
    client: dict,
    status: str = "pending",
    limit: int = 500,
) -> dict:
    """
    List rows from order_items_<code> with client-specific display columns.
    status: pending | sent | all
    Returns { client_code, columns, items }.
    """
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    columns = display_columns_for_client(client)
    if not _table_exists(cur, table):
        return {"client_code": code, "columns": columns, "items": []}
    _ensure_send_columns(cur, table)

    where = []
    params: list = []
    if status == "pending":
        where.append("(sent_at IS NULL)")
    elif status == "sent":
        where.append("(sent_at IS NOT NULL)")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    # Prefer professional columns; fall back to * for legacy.
    professional = _column_exists(cur, table, "item_name")
    if professional:
        sql = f"""
            SELECT id, client_id, job_id, row_no,
                   item_name, origin, cultivation, spec_pack,
                   price_per_pack, price_per_case, jan_code, remarks,
                   week_start, daily_qty, source_row,
                   sent_at, send_batch_id, created_at
              FROM {_sql_ident(table)}
             {where_sql}
             ORDER BY COALESCE(week_start, '1970-01-01') DESC, job_id, row_no
             LIMIT %s
        """
    else:
        sql = f"""
            SELECT *
              FROM {_sql_ident(table)}
             {where_sql}
             ORDER BY id DESC
             LIMIT %s
        """
    params.append(int(limit))
    cur.execute(sql, tuple(params))
    rows = cur.fetchall() or []
    out = []
    for row in rows:
        if isinstance(row, dict):
            item = {k: _serialize_cell(v) for k, v in row.items()}
        else:
            continue
        # Parse JSON fields if returned as string
        for jk in ("daily_qty", "source_row", "extra_json", "row_json"):
            if jk in item and isinstance(item[jk], str):
                try:
                    item[jk] = json.loads(item[jk])
                except Exception:
                    pass
        # Flatten extra_json / row_json / source_row onto item for client-specific columns
        for blob_key in ("extra_json", "row_json", "source_row"):
            blob = item.get(blob_key)
            if isinstance(blob, dict):
                for k, v in blob.items():
                    if k not in item or item.get(k) in (None, ""):
                        item[k] = v
        item["client_code"] = code
        item["send_status"] = "sent" if item.get("sent_at") else "pending"
        out.append(item)

    # If legacy rows have extra date/product keys beyond headings, append those columns
    # and hide heading columns that are completely empty across all returned rows.
    if not professional and out:
        known = {c["key"] for c in columns}
        extras: list[str] = []
        for item in out:
            for k, v in item.items():
                if k in known or k in {
                    "id", "client_id", "job_id", "row_index", "row_no",
                    "extra_json", "row_json", "source_row", "created_at",
                    "updated_at", "sent_at", "send_batch_id", "client_code",
                    "send_status",
                }:
                    continue
                if v in (None, ""):
                    continue
                if k not in known and k not in extras:
                    extras.append(k)
        if extras:
            non_empty_cols = [
                c for c in columns
                if any(item.get(c["key"]) not in (None, "") for item in out)
            ]
            columns = non_empty_cols + [{"key": k, "label": k} for k in extras]

    return {"client_code": code, "columns": columns, "items": out}


def count_order_items_by_client(cur, clients: list[dict]) -> dict[str, dict]:
    """Return {client_code: {pending, sent, total}} for every client with an order_items table."""
    counts: dict[str, dict] = {}
    for client in clients or []:
        raw_code = (client.get("code") or "").strip()
        if not raw_code:
            continue
        code = safe_client_code(raw_code)
        table = table_name_for_code(code)
        if not _table_exists(cur, table):
            counts[raw_code] = {"pending": 0, "sent": 0, "total": 0}
            continue
        has_sent_at = _column_exists(cur, table, "sent_at")
        if has_sent_at:
            cur.execute(
                f"""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN sent_at IS NULL THEN 1 ELSE 0 END) AS pending,
                       SUM(CASE WHEN sent_at IS NOT NULL THEN 1 ELSE 0 END) AS sent
                  FROM {_sql_ident(table)}
                """
            )
            row = cur.fetchone() or {}
            total = int(row.get("total") or 0)
            pending = int(row.get("pending") or 0)
            sent = int(row.get("sent") or 0)
        else:
            cur.execute(f"SELECT COUNT(*) AS total FROM {_sql_ident(table)}")
            row = cur.fetchone() or {}
            total = int(row.get("total") or 0)
            pending = total
            sent = 0
        counts[raw_code] = {"pending": pending, "sent": sent, "total": total}
    return counts


def delete_order_items_by_ids(cur, *, client: dict, item_ids: list[int]) -> dict:
    """Delete specific rows by primary key `id` from order_items_<code>."""
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    clean_ids = [int(i) for i in (item_ids or []) if int(i) > 0]
    if not clean_ids:
        raise ValueError("item_ids required")
    if not _table_exists(cur, table):
        return {"client_code": code, "table": table, "deleted": 0}
    placeholders = ",".join(["%s"] * len(clean_ids))
    cur.execute(
        f"DELETE FROM {_sql_ident(table)} WHERE id IN ({placeholders})",
        tuple(clean_ids),
    )
    deleted = int(cur.rowcount or 0)
    return {"client_code": code, "table": table, "deleted": deleted}


def clear_client_order_items(cur, *, client: dict, status: str = "all") -> dict:
    """Delete rows from a single client's order_items_<code> table (and send log if status='all')."""
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    deleted = 0
    log_deleted = 0
    if _table_exists(cur, table):
        _ensure_send_columns(cur, table)
        if status == "pending":
            cur.execute(f"DELETE FROM {_sql_ident(table)} WHERE sent_at IS NULL")
        elif status == "sent":
            cur.execute(f"DELETE FROM {_sql_ident(table)} WHERE sent_at IS NOT NULL")
        else:
            cur.execute(f"DELETE FROM {_sql_ident(table)}")
        deleted = int(cur.rowcount or 0)
    if status in ("all", "sent") and _table_exists(cur, "order_send_log"):
        cid = client.get("id")
        if cid:
            cur.execute("DELETE FROM order_send_log WHERE client_id = %s", (int(cid),))
        else:
            cur.execute("DELETE FROM order_send_log WHERE client_code = %s", (code,))
        log_deleted = int(cur.rowcount or 0)
    return {
        "client_code": code,
        "table": table,
        "deleted": deleted,
        "log_deleted": log_deleted,
    }


def clear_all_order_items(cur) -> dict:
    """Delete all rows from every order_items_* table and order_send_log.

    Keeps ocr_clients (取引先マスタ) and ocr_jobs (発注一覧 / Job History) intact.
    """
    cur.execute(
        """
        SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
         WHERE TABLE_SCHEMA = DATABASE()
           AND TABLE_NAME LIKE 'order\\_items\\_%'
        """
    )
    tables = [
        str(row.get("TABLE_NAME") if isinstance(row, dict) else row[0])
        for row in (cur.fetchall() or [])
        if (row.get("TABLE_NAME") if isinstance(row, dict) else row[0])
    ]
    per_table: dict[str, int] = {}
    deleted_items = 0
    for t in tables:
        cur.execute(f"DELETE FROM {_sql_ident(t)}")
        cnt = int(cur.rowcount or 0)
        per_table[t] = cnt
        deleted_items += cnt
    deleted_logs = 0
    if _table_exists(cur, "order_send_log"):
        cur.execute("DELETE FROM order_send_log")
        deleted_logs = int(cur.rowcount or 0)
    return {
        "tables_cleared": len(tables),
        "deleted_items": deleted_items,
        "deleted_logs": deleted_logs,
        "per_table": per_table,
    }


def send_order_items(
    cur,
    *,
    client: dict,
    job_ids: list[str],
    note: str = "",
) -> dict:
    """
    Mark order_items rows for the given job_ids as sent.
    Returns batch summary + payload rows.
    """
    code = safe_client_code(client["code"])
    table = table_name_for_code(code)
    if not _table_exists(cur, table):
        raise ValueError(f"order items table missing: {table}")
    _ensure_send_columns(cur, table)
    ensure_order_send_log(cur)

    clean_ids = [str(j).strip() for j in (job_ids or []) if str(j).strip()]
    if not clean_ids:
        raise ValueError("job_ids required")

    placeholders = ",".join(["%s"] * len(clean_ids))
    # Load rows to send (pending only)
    professional = _column_exists(cur, table, "item_name")
    if professional:
        cur.execute(
            f"""
            SELECT id, job_id, row_no, item_name, origin, cultivation, spec_pack,
                   price_per_pack, price_per_case, jan_code, remarks,
                   week_start, daily_qty, sent_at
              FROM {_sql_ident(table)}
             WHERE job_id IN ({placeholders})
               AND sent_at IS NULL
             ORDER BY job_id, row_no
            """,
            tuple(clean_ids),
        )
    else:
        cur.execute(
            f"""
            SELECT * FROM {_sql_ident(table)}
             WHERE job_id IN ({placeholders})
               AND sent_at IS NULL
             ORDER BY id
            """,
            tuple(clean_ids),
        )
    raw_rows = cur.fetchall() or []
    payload = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        item = {k: _serialize_cell(v) for k, v in row.items()}
        for jk in ("daily_qty", "extra_json", "row_json", "source_row"):
            if jk in item and isinstance(item[jk], str):
                try:
                    item[jk] = json.loads(item[jk])
                except Exception:
                    pass
        for blob_key in ("extra_json", "row_json", "source_row"):
            blob = item.get(blob_key)
            if isinstance(blob, dict):
                for k, v in blob.items():
                    if k not in item or item.get(k) in (None, ""):
                        item[k] = v
        payload.append(item)

    if not payload:
        return {
            "batch_id": None,
            "item_count": 0,
            "job_ids": clean_ids,
            "table": table,
            "items": [],
            "message": "送信対象の未送信明細がありません",
        }

    batch_id = str(uuid.uuid4())
    now = datetime.utcnow()
    cur.execute(
        f"""
        UPDATE {_sql_ident(table)}
           SET sent_at = %s, send_batch_id = %s
         WHERE job_id IN ({placeholders})
           AND sent_at IS NULL
        """,
        (now, batch_id, *clean_ids),
    )
    affected = cur.rowcount if cur.rowcount is not None else len(payload)

    cur.execute(
        """
        INSERT INTO order_send_log
            (batch_id, client_id, client_code, job_ids_json, item_count, payload_json, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            batch_id,
            int(client["id"]),
            code,
            json.dumps(clean_ids, ensure_ascii=False),
            affected,
            json.dumps(payload, ensure_ascii=False, default=str),
            (note or "")[:255] or None,
        ),
    )
    return {
        "batch_id": batch_id,
        "item_count": affected,
        "job_ids": clean_ids,
        "table": table,
        "client_code": code,
        "client_name_ja": client.get("name_ja") or code,
        "sent_at": now.isoformat(sep=" ", timespec="seconds"),
        "items": payload,
        "message": f"{affected} 件を送信しました",
    }


# ── Share API CRUD helpers ──────────────────────────────────────────────────

_SHARE_PROF_FIELDS = (
    "item_name", "origin", "cultivation", "spec_pack",
    "price_per_pack", "price_per_case", "jan_code", "remarks",
    "week_start", "daily_qty",
)
_SHARE_BLOCKED_COLS = frozenset({
    "id", "client_id", "created_at", "updated_at",
    "sent_at", "send_batch_id",
})


def _ensure_share_job(cur, client: dict, job_id: Optional[str] = None) -> str:
    """Ensure a job row exists for share-created items; return job_id."""
    jid = (job_id or "").strip() or str(uuid.uuid4())
    cur.execute("SELECT job_id FROM ocr_jobs WHERE job_id = %s LIMIT 1", (jid,))
    if cur.fetchone():
        return jid
    cur.execute(
        """
        INSERT INTO ocr_jobs (job_id, filename, engine_requested, client_id, status)
        VALUES (%s, %s, 'share-api', %s, 'done')
        """,
        (jid, f"share-api:{client.get('code') or 'client'}", int(client["id"])),
    )
    return jid


def _next_row_no(cur, table: str, job_id: str) -> int:
    cur.execute(
        f"SELECT COALESCE(MAX(row_no), 0) AS m FROM {_sql_ident(table)} WHERE job_id = %s",
        (job_id,),
    )
    row = cur.fetchone()
    if isinstance(row, dict):
        return int(row.get("m") or 0) + 1
    return int((row[0] if row else 0) or 0) + 1


def _coerce_share_value(col: str, value):
    if value is None:
        return None
    if col in ("daily_qty", "source_row", "extra_json", "row_json"):
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)
    if col in ("price_per_pack", "price_per_case"):
        if value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{col} must be a number")
    if col == "week_start":
        if value == "":
            return None
        return str(value)[:10]
    if col == "row_no":
        return int(value)
    return value if not isinstance(value, (dict, list)) else json.dumps(value, ensure_ascii=False)


def _fetch_share_item(cur, table: str, item_id: int) -> Optional[dict]:
    cur.execute(
        f"SELECT * FROM {_sql_ident(table)} WHERE id = %s LIMIT 1",
        (int(item_id),),
    )
    row = cur.fetchone()
    if not isinstance(row, dict):
        return None
    item = {k: _serialize_cell(v) for k, v in row.items()}
    for jk in ("daily_qty", "source_row", "extra_json", "row_json"):
        if jk in item and isinstance(item[jk], str):
            try:
                item[jk] = json.loads(item[jk])
            except Exception:
                pass
    return item


def share_create_item(cur, *, client: dict, fields: dict) -> dict:
    """Insert one row into order_items_<code> for the share API."""
    if not isinstance(fields, dict):
        raise ValueError("JSON object body required")
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    if not _table_exists(cur, table):
        raise ValueError(f"table not found: {table}")
    _ensure_send_columns(cur, table)

    job_id = _ensure_share_job(cur, client, fields.get("job_id"))
    professional = _column_exists(cur, table, "item_name")

    if professional:
        row_no = fields.get("row_no")
        if row_no is None:
            row_no = _next_row_no(cur, table, job_id)
        cols = ["client_id", "job_id", "row_no"]
        vals = [int(client["id"]), job_id, int(row_no)]
        source = {k: v for k, v in fields.items() if k not in ("job_id", "row_no", "id")}
        for col in _SHARE_PROF_FIELDS:
            if col not in fields:
                continue
            cols.append(col)
            vals.append(_coerce_share_value(col, fields.get(col)))
        if "source_row" not in cols:
            cols.append("source_row")
            vals.append(json.dumps(source, ensure_ascii=False, default=str))
        placeholders = ", ".join(["%s"] * len(cols))
        col_sql = ", ".join(_sql_ident(c) for c in cols)
        cur.execute(
            f"INSERT INTO {_sql_ident(table)} ({col_sql}) VALUES ({placeholders})",
            tuple(vals),
        )
    else:
        # Legacy / heading tables: store known columns + extras in extra_json/row_json
        row_no = fields.get("row_no")
        if row_no is None and _column_exists(cur, table, "row_no"):
            row_no = _next_row_no(cur, table, job_id)
        cols = ["client_id", "job_id"]
        vals: list = [int(client["id"]), job_id]
        if _column_exists(cur, table, "row_no"):
            cols.append("row_no")
            vals.append(int(row_no or 0))
        if _column_exists(cur, table, "row_index"):
            cols.append("row_index")
            vals.append(int(row_no or 0))

        headings = headings_for_client(client)
        extra = {}
        for k, v in fields.items():
            if k in _SHARE_BLOCKED_COLS or k in ("job_id", "row_no", "row_index"):
                continue
            if _column_exists(cur, table, k) and k not in cols:
                cols.append(k)
                vals.append(_coerce_share_value(k, v))
            elif k in headings or not _column_exists(cur, table, k):
                extra[k] = v
        blob_col = "extra_json" if _column_exists(cur, table, "extra_json") else (
            "row_json" if _column_exists(cur, table, "row_json") else None
        )
        if blob_col and extra:
            cols.append(blob_col)
            vals.append(json.dumps(extra, ensure_ascii=False, default=str))
        placeholders = ", ".join(["%s"] * len(cols))
        col_sql = ", ".join(_sql_ident(c) for c in cols)
        cur.execute(
            f"INSERT INTO {_sql_ident(table)} ({col_sql}) VALUES ({placeholders})",
            tuple(vals),
        )

    new_id = cur.lastrowid
    item = _fetch_share_item(cur, table, int(new_id))
    return {
        "table": table,
        "client_code": code,
        "item": item,
        "message": "created",
    }


def share_update_item(cur, *, client: dict, item_id: int, fields: dict) -> dict:
    """Update one row by id in order_items_<code>."""
    if not isinstance(fields, dict) or not fields:
        raise ValueError("JSON object body with fields required")
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    if not _table_exists(cur, table):
        raise ValueError(f"table not found: {table}")
    existing = _fetch_share_item(cur, table, int(item_id))
    if not existing:
        raise ValueError("item not found")

    professional = _column_exists(cur, table, "item_name")
    sets = []
    vals: list = []
    if professional:
        for col in _SHARE_PROF_FIELDS:
            if col not in fields:
                continue
            sets.append(f"{_sql_ident(col)} = %s")
            vals.append(_coerce_share_value(col, fields.get(col)))
    else:
        for k, v in fields.items():
            if k in _SHARE_BLOCKED_COLS or k in ("job_id",):
                continue
            if _column_exists(cur, table, k):
                sets.append(f"{_sql_ident(k)} = %s")
                vals.append(_coerce_share_value(k, v))
    if not sets:
        raise ValueError("no updatable fields provided")
    vals.append(int(item_id))
    cur.execute(
        f"UPDATE {_sql_ident(table)} SET {', '.join(sets)} WHERE id = %s",
        tuple(vals),
    )
    item = _fetch_share_item(cur, table, int(item_id))
    return {
        "table": table,
        "client_code": code,
        "item": item,
        "message": "updated",
    }


def share_delete_item(cur, *, client: dict, item_id: int) -> dict:
    """Delete one row by id from order_items_<code>."""
    code = safe_client_code(client.get("code") or "")
    table = table_name_for_code(code)
    if not _table_exists(cur, table):
        raise ValueError(f"table not found: {table}")
    existing = _fetch_share_item(cur, table, int(item_id))
    if not existing:
        raise ValueError("item not found")
    cur.execute(f"DELETE FROM {_sql_ident(table)} WHERE id = %s", (int(item_id),))
    return {
        "table": table,
        "client_code": code,
        "deleted": True,
        "id": int(item_id),
        "message": "deleted",
    }
