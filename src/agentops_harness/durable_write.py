"""A write-ahead operation ledger for callers that own their agent loop."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable

from .recovery import ALREADY, LANDED, UNRESOLVED, Resolution


class DurableWriteExecutor:
    """Use a dedicated SQLite file and a stable, globally scoped operation ID.

    The first caller reserves the approved JSON payload before sending. All later
    callers may only look up that operation. A crash before send can therefore
    require manual reconciliation. Both callbacks must return JSON dictionaries;
    lookup returns None when it cannot prove this operation committed.
    """

    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS write_intents "
                       "(id TEXT PRIMARY KEY, request TEXT NOT NULL, result TEXT)")

    def run(self, operation_id: str, tool_name: str, arguments: dict, *,
            invoke: Callable[[str, dict], dict],
            lookup_commit: Callable[[str], dict | None]) -> Resolution:
        if not operation_id or not tool_name:
            raise ValueError("An operation ID and tool name are required")
        request = json.dumps([tool_name, arguments], sort_keys=True, allow_nan=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            new = db.execute("INSERT INTO write_intents(id, request) VALUES (?, ?) "
                             "ON CONFLICT(id) DO NOTHING", (operation_id, request)).rowcount
            stored, result = db.execute("SELECT request, result FROM write_intents WHERE id=?",
                                        (operation_id,)).fetchone()
            if stored != request:
                raise ValueError("Operation ID is already bound to another tool or payload")
            if result is not None:
                return Resolution(json.loads(result), ALREADY, True)

        result = None
        verdict = "success"
        if new:
            try:
                result = invoke(operation_id, json.loads(request)[1])
            except Exception:
                pass  # The caller cannot infer whether the remote write committed.
        if result is None:
            verdict = LANDED
            try:
                result = lookup_commit(operation_id)
            except Exception:
                result = None
        if result is None:
            return Resolution(None, UNRESOLVED, False)
        if not isinstance(result, dict):
            raise TypeError("The write service must return a JSON object")
        encoded = json.dumps(result, allow_nan=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE write_intents SET result=? WHERE id=? AND result IS NULL",
                       (encoded, operation_id))
            saved, = db.execute("SELECT result FROM write_intents WHERE id=?", (operation_id,)).fetchone()
        return Resolution(json.loads(saved), verdict, verdict == LANDED)
