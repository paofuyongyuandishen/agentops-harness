"""The other half of the port: the run ledger, kept in a JSON file.

`agentops_harness.store.Store` keeps both the world and the runs inside one SQLite file. This
example splits them: the bookings live behind `RemoteBookingWorld`, the run history lives
here, and neither knows about the other. `RemoteAgent` below is the single object the
engine actually receives -- it answers the world questions by delegating and the ledger
questions by writing a file.

The engine has no way to notice. That is the whole test.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JsonLedger:
    """A run history you can read with your eyes.

    Rewrites are atomic at the filesystem level (write a temp file, then rename), so a
    process that dies mid-save leaves the previous file intact -- the same promise as
    `Store.save_snapshot`, made a different way.

    `claim_pending` is guarded by a lock, which is enough to stop two threads in one
    process from both taking the same decision. Two processes sharing this file would
    need a lock the filesystem enforces; SQLite gives you that for free, a JSON file does
    not. Say so rather than imply it.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}
        if self.path.exists():
            self._runs = json.loads(self.path.read_text(encoding="utf-8") or "{}")

    # -- storage ------------------------------------------------------
    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._runs, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _row(self, run_id: str) -> dict:
        if run_id not in self._runs:
            raise KeyError(f"no such run: {run_id}")
        return self._runs[run_id]

    # -- the port -----------------------------------------------------
    def start_run(self, run_id: str, group: str, task_id: str, model: str,
                  messages: list[dict], steps: list[dict], config: dict | None = None) -> None:
        with self._lock:
            self._runs[run_id] = {"run_id": run_id, "group": group, "task_id": task_id,
                                  "status": "running", "model": model,
                                  "config": dict(config or {}),
                                  "messages": messages, "steps": steps, "state": {},
                                  "pending": None, "answer": None,
                                  "checkpoints": [],
                                  "created_at": _now(), "updated_at": _now()}
            self._flush()

    def save_snapshot(self, run_id: str, group: str, task_id: str, status: str,
                      messages: list[dict], steps: list[dict], state: dict, *,
                      pending: dict | None = None, answer: str | None = None) -> None:
        with self._lock:
            row = self._row(run_id)
            # One dictionary rebuilt and written in one rename: a reader either sees the
            # moment before or the moment after, never a run row describing three more
            # steps than the step log it sits next to.
            row.update({"status": status, "messages": messages, "steps": steps,
                        "state": state, "pending": pending, "answer": answer,
                        "updated_at": _now()})
            self._flush()

    def save_checkpoint(self, run_id: str, label: str, state: dict) -> None:
        with self._lock:
            self._row(run_id)["checkpoints"].append({"label": label,
                                                    "state": state,
                                                    "at": _now()})
            self._flush()

    def claim_pending(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._row(run_id)
            pending = row.get("pending")
            if not pending:
                return None
            row["pending"] = None
            row["status"] = "running"
            row["updated_at"] = _now()
            self._flush()
            return copy.deepcopy(pending)

    def release_pending(self, run_id: str, pending: dict, status: str) -> None:
        with self._lock:
            row = self._row(run_id)
            row["pending"] = pending
            row["status"] = status
            row["updated_at"] = _now()
            self._flush()

    def load_state(self, run_id: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._row(run_id))

    def list_runs(self, status: str | None = None) -> list[dict]:
        with self._lock:
            rows = [{"run_id": r["run_id"], "group": r["group"],
                     "task_id": r["task_id"], "status": r["status"]}
                    for r in self._runs.values()
                    if status is None or r["status"] == status]
        return sorted(rows, key=lambda r: r["run_id"])

    def get_run(self, run_id: str) -> dict | None:
        with self._lock:
            row = self._runs.get(run_id)
            return copy.deepcopy(row) if row else None


class RemoteAgent:
    """What the engine is handed: one object that is a world and a ledger at once.

    Every method below is a one-line delegation. Nothing in this class decides anything --
    the point of the example is that the engine needs no help from the caller beyond these
    two interfaces.
    """

    def __init__(self, world, ledger: JsonLedger) -> None:
        self.world = world
        self.ledger = ledger

    @property
    def domain(self):
        return self.world.domain

    # -- world --------------------------------------------------------
    def get_record(self, record_id: str):
        return self.world.get_record(record_id)

    def get_resource(self, resource_id: str):
        return self.world.get_resource(resource_id)

    def get_person(self, person_id: str):
        return self.world.get_person(person_id)

    def search_policies(self, query: str, limit: int = 5):
        return self.world.search_policies(query, limit=limit)

    def apply_change(self, req):
        return self.world.apply_change(req)

    def get_operation(self, operation_id: str):
        return self.world.get_operation(operation_id)

    def snapshot_state(self, record_id: str):
        return self.world.snapshot_state(record_id)

    def bump_version(self, record_id: str) -> int:
        """Not part of either port: the runtime uses it only to inject a concurrent edit.

        A world that has no such lever can leave it out and simply never schedule that
        fault. It is here so the example can be told to collide with itself.
        """
        booking = self.world.bookings.get(record_id)
        if booking is None:
            return -1
        booking["version"] = int(booking.get("version", 0)) + 1
        return booking["version"]

    # -- ledger -------------------------------------------------------
    def start_run(self, *args, **kwargs):
        return self.ledger.start_run(*args, **kwargs)

    def save_snapshot(self, *args, **kwargs):
        return self.ledger.save_snapshot(*args, **kwargs)

    def save_checkpoint(self, *args, **kwargs):
        return self.ledger.save_checkpoint(*args, **kwargs)

    def claim_pending(self, run_id: str):
        return self.ledger.claim_pending(run_id)

    def release_pending(self, *args, **kwargs):
        return self.ledger.release_pending(*args, **kwargs)

    def load_state(self, run_id: str):
        return self.ledger.load_state(run_id)

    def list_runs(self, status: str | None = None):
        return self.ledger.list_runs(status=status)

    def get_run(self, run_id: str):
        return self.ledger.get_run(run_id)
