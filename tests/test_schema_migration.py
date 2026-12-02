import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness import store as store_module
from agentops_harness.store import SCHEMA_PATH, Store

FIXTURE = ROOT / "fixtures" / "desk_base.json"


def test_upgrade_keeps_a_pending_run_world_and_extension_rows(tmp_path):
    path = tmp_path / "previous.sqlite"
    store = Store(path)
    try:
        store.ensure_schema()
        store.load_fixture(FIXTURE)
        store.start_run("run_1", "D", "T-01", "scripted", [], [])
        pending = {"kind": "confirm", "call_id": "confirm_1"}
        store.save_snapshot("run_1", "D", "T-01", "waiting_for_confirmation", [], [],
                            {"issued_operation": None}, pending=pending)
        before = store.get_record("T-3001")
        assert before is not None
        store.conn.execute("CREATE TABLE extension_metadata (value TEXT)")
        store.conn.execute("INSERT INTO extension_metadata VALUES ('retained')")
        store.conn.execute("PRAGMA user_version = 0")
    finally:
        store.close()

    reopened = Store(path)
    try:
        reopened.ensure_schema()
        reopened.ensure_schema()
        assert reopened.conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert reopened.get_record("T-3001") == before
        assert reopened.load_state("run_1")["pending"] == pending
        assert reopened.claim_pending("run_1") == pending
        assert reopened.conn.execute("SELECT value FROM extension_metadata").fetchone()[0] == "retained"
    finally:
        reopened.close()


def test_upgrade_adds_snapshot_columns_to_an_older_ledger(tmp_path):
    store = Store(tmp_path / "legacy.sqlite")
    try:
        store.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        store.start_run("run_1", "A", "T-01", "scripted", [], [])
        store.ensure_schema()
        assert store.load_state("run_1")["task_id"] == "T-01"
        assert store.load_state("run_1")["pending"] is None
    finally:
        store.close()


def test_incompatible_owned_table_is_rejected_without_deleting_data(tmp_path):
    store = Store(tmp_path / "incompatible.sqlite")
    try:
        store.conn.execute("CREATE TABLE changes (legacy_value TEXT)")
        store.conn.execute("INSERT INTO changes VALUES ('retained')")
        with pytest.raises(RuntimeError, match="changes.*record_id"):
            store.ensure_schema()
        assert store.conn.execute("SELECT legacy_value FROM changes").fetchone()[0] == "retained"
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert store.conn.execute("SELECT name FROM sqlite_master WHERE name = 'runs'").fetchone() is None
    finally:
        store.close()


def test_future_schema_version_is_rejected(tmp_path):
    store = Store(tmp_path / "future.sqlite")
    try:
        store.conn.execute("PRAGMA user_version = 999")
        with pytest.raises(RuntimeError, match="schema version 999"):
            store.ensure_schema()
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 999
    finally:
        store.close()


def test_failed_schema_transaction_rolls_back_created_tables(tmp_path, monkeypatch):
    bad_schema = tmp_path / "broken.sql"
    bad_schema.write_text(SCHEMA_PATH.read_text(encoding="utf-8") + "SELECT * FROM missing;\n",
                          encoding="utf-8")
    monkeypatch.setattr(store_module, "SCHEMA_PATH", bad_schema)
    store = Store(tmp_path / "retry.sqlite")
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table: missing"):
            store.ensure_schema()
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert store.conn.execute("SELECT name FROM sqlite_master WHERE name = 'runs'").fetchone() is None
        monkeypatch.setattr(store_module, "SCHEMA_PATH", SCHEMA_PATH)
        store.ensure_schema()
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        store.close()
