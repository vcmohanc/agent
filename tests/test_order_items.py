"""Per-client order_items_<code> tables for 発注一覧 product lines."""
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if (ROOT / "backend").exists():
    sys.path.insert(0, str(ROOT))
elif (ROOT / "ocr-webapp" / "backend").exists():
    sys.path.insert(0, str(ROOT / "ocr-webapp"))

from backend import database as db
from backend import order_items as oi


def test_extract_order_item_rows_prefers_paddle():
    result = {
        "paddle_extracted_rows": [{"name": "lettuce", "qty": "2"}],
        "tables": [{"client_extracted_rows": [{"name": "wrong"}]}],
    }
    rows = oi.extract_order_item_rows(result)
    assert rows == [{"name": "lettuce", "qty": "2"}]


def test_ensure_tables_and_sync_roundtrip():
    assert db.init_db()
    clients = {c["code"]: c for c in db.list_clients()}
    assert "greenwald" in clients
    assert "national" in clients

    with db._get_connection() as con:
        cur = con.cursor()
        tables = oi.ensure_order_item_tables(
            cur, list(clients.values()), db.ORDER_ITEMS_SEED_CODES
        )
        assert len(tables) == 12
        for code in db.ORDER_ITEMS_SEED_CODES:
            t = oi.table_name_for_code(code)
            assert oi._table_exists(cur, t), t
        cur.close()

    job_id = str(uuid.uuid4())
    client = clients["greenwald"]
    result = {
        "filename": "greenwald_test.pdf",
        "engine": "all",
        "primary_engine": "paddle",
        "fused_text": "グリーンワルド様 発注書",
        "confidence_avg": 0.9,
        "processing_time_s": 1.2,
        "page_count": 1,
        "paddle_extracted_rows": [
            {
                "発注日": "2026年11月1日",
                "商品名": "有機青じそ",
                "規格": "10枚",
                "入数": "10",
                "ケース数": "2",
                "価格（CS）": "1200",
                "合計": "2400",
                "11/03": "1",  # dynamic → extra_json
            }
        ],
        "client": {
            "id": client["id"],
            "code": client["code"],
            "name_ja": client["name_ja"],
            "name_en": client["name_en"],
            "heading_columns": client["heading_columns"],
        },
    }
    saved = db.save_extracted_job(
        job_id=job_id,
        filename="greenwald_test.pdf",
        engine="all",
        result=result,
        client_id=client["id"],
    )
    assert saved["job_id"]
    saved_id = saved["job_id"]

    # Before clicking 保存 (sync_order_items=True), order_items must remain empty
    with db._get_connection() as con:
        cur = con.cursor(dictionary=True)
        table = oi.table_name_for_code("greenwald")
        cur.execute(
            f"SELECT COUNT(*) AS c FROM `{table}` WHERE job_id = %s",
            (saved_id,),
        )
        assert cur.fetchone()["c"] == 0, "save_extracted_job must not populate 発注送信 before 保存"
        cur.close()

    # Non-save result update (sync_order_items=False) must also not populate order_items
    upd_no_sync = db.update_job_result(saved_id, result, sync_order_items=False)
    assert upd_no_sync["ok"] is True
    assert upd_no_sync["order_items_saved"] == 0

    # Explicit 保存 (sync_order_items=True) populates order_items_<client> for 発注送信
    upd_sync = db.update_job_result(saved_id, result, sync_order_items=True)
    assert upd_sync["ok"] is True
    assert upd_sync["order_items_saved"] == 1

    with db._get_connection() as con:
        cur = con.cursor(dictionary=True)
        table = oi.table_name_for_code("greenwald")
        cur.execute(
            f"SELECT * FROM `{table}` WHERE job_id = %s ORDER BY row_index",
            (saved_id,),
        )
        rows = cur.fetchall()
        assert len(rows) == 1
        assert rows[0]["client_id"] == client["id"]
        assert rows[0]["商品名"] == "有機青じそ"
        assert rows[0]["合計"] == "2400"
        extras = rows[0]["extra_json"]
        if isinstance(extras, str):
            import json
            extras = json.loads(extras)
        assert extras.get("11/03") == "1"
        cur.close()

    # Deleting the job from 発注一覧 / Job History must NOT delete 発注送信 data
    assert db.delete_job(saved_id)
    with db._get_connection() as con:
        cur = con.cursor()
        table = oi.table_name_for_code("greenwald")
        cur.execute(
            f"SELECT COUNT(*) FROM `{table}` WHERE job_id = %s",
            (saved_id,),
        )
        assert cur.fetchone()[0] == 1, "order_items row must persist after job deletion"
        # Clean up test row explicitly
        cur.execute(f"DELETE FROM `{table}` WHERE job_id = %s", (saved_id,))
        cur.close()


def test_all_seed_tables_linked_to_clients():
    assert db.init_db()
    with db._get_connection() as con:
        cur = con.cursor(dictionary=True)
        for code in db.ORDER_ITEMS_SEED_CODES:
            table = oi.table_name_for_code(code)
            cur.execute(
                """
                SELECT CONSTRAINT_NAME, REFERENCED_TABLE_NAME
                  FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
                 WHERE TABLE_SCHEMA = DATABASE()
                   AND TABLE_NAME = %s
                   AND REFERENCED_TABLE_NAME IS NOT NULL
                """,
                (table,),
            )
            refs = {r["REFERENCED_TABLE_NAME"] for r in cur.fetchall()}
            assert "ocr_clients" in refs, code
            assert "ocr_jobs" not in refs, f"{code} must not cascade-delete with ocr_jobs"
        cur.close()


if __name__ == "__main__":
    test_extract_order_item_rows_prefers_paddle()
    print("test_extract_order_item_rows_prefers_paddle: PASSED")
    test_ensure_tables_and_sync_roundtrip()
    print("test_ensure_tables_and_sync_roundtrip: PASSED")
    test_all_seed_tables_linked_to_clients()
    print("test_all_seed_tables_linked_to_clients: PASSED")
    print("ALL order_items TESTS PASSED")
