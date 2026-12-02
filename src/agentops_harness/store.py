"""The only writer. Rules live here so no caller can skip them by accident.

The tables are named for their role, not for one business: a `resource` is the thing a
request is for, a `record` is the request itself, a `person` is whoever asks or approves.
The software-access world calls those apps, tickets and employees; the expense world
calls them cost centres, claims and staff. What a record is called, which states exist
and which rules a write has to pass all come from the domain module, so a second
business runs on this same engine without a line changing here.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import domain
from .domain import Problem, WriteRequest  # re-exported: one import site for callers
from .errors import DomainError, ErrorClass, RETRYABLE

SCHEMA_PATH = Path(__file__).with_name("db") / "schema.sql"
SCHEMA_VERSION = 1

# The simulated world: rebuilt from a fixture on every run.
_WORLD_TABLES = ("changes", "operations", "records", "people", "resources", "policies")
# Required columns of existing tables before additive migrations.
_REQUIRED_COLUMNS = {
    "resources": {"resource_id", "name", "requires_approval", "attributes_json"},
    "people": {"person_id", "name", "title", "department", "role"},
    "records": {"record_id", "resource_id", "actor_id", "status", "approval_state",
                "version", "justification", "data_json", "updated_at"},
    "changes": {"change_id", "record_id", "operation_id", "from_status", "to_status",
                "actor_id", "rule_ids", "created_at"},
    "operations": {"operation_id", "run_id", "record_id", "target_status",
                   "expected_version", "actor_id", "status", "result_json", "error_json",
                   "created_at", "finished_at"},
    "policies": {"rule_id", "title", "body", "applies_to"},
    "runs": {"run_id", "grp", "task_id", "status", "model", "config_json",
             "messages_json", "steps_json", "created_at", "updated_at"},
    "steps": {"id", "run_id", "step_index", "kind", "name", "payload", "error_class",
              "latency_ms", "tokens_in", "tokens_out"},
    "checkpoints": {"id", "run_id", "label", "state_json", "created_at"},
}
# A run's own history: never rewritten by loading a fixture, only by a full reset.
_EVIDENCE_TABLES = ("steps", "checkpoints", "runs")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    # The local operation receipt and business write commit in the same transaction.
    operation_absence_is_final = True

    def __init__(self, path: str | Path, slug: str | None = None):
        self.path = path
        self.conn = sqlite3.connect(str(path), isolation_level=None,
                                   check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        # Which business this database holds. load_fixture() replaces it, because the
        # fixture a task names is what decides it.
        self.domain = domain.get(slug or "desk")

    # -- schema -----------------------------------------------------------
    def ensure_schema(self) -> None:
        if self.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"Unsupported database schema version {version}; "
                                   f"this build supports up to {SCHEMA_VERSION}.")
            if version == 0:
                self._validate_legacy_schema()
                statement = ""
                for line in SCHEMA_PATH.read_text(encoding="utf-8").splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        self.conn.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError("Incomplete statement in bundled database schema.")
                self._migrate()
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def _validate_legacy_schema(self) -> None:
        for table, required in _REQUIRED_COLUMNS.items():
            columns = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
            if columns:
                missing = required - {column["name"] for column in columns}
                if missing:
                    raise RuntimeError(f"Incompatible database table {table}: missing "
                                       f"{', '.join(sorted(missing))}. Open it with its original "
                                       "version to export the data, or use a fresh database file.")

    def _migrate(self) -> None:
        """Additive only: an older database keeps its runs, gains the new columns."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
        for name, ddl in (("state_json", "TEXT"), ("pending_json", "TEXT"),
                          ("answer", "TEXT")):
            if name not in cols:
                self.conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        self.conn.close()

    def ping(self) -> bool:
        return self.conn.execute("SELECT 1").fetchone()[0] == 1

    # -- fixture ----------------------------------------------------------
    def reset(self) -> None:
        """Wipe every table. Used between runs; never inside a run."""
        for table in _EVIDENCE_TABLES + _WORLD_TABLES:
            self.conn.execute(f"DELETE FROM {table}")

    def load_fixture(self, path: str | Path, reset: bool = True) -> None:
        """Load one business world. The fixture names its own sections, so a new
        business is a new file, not a new branch in here."""
        self.domain = domain.for_fixture(str(path))
        dom = self.domain
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if reset:
            self.reset()

        for row in data.get(dom.sections["resource"], []):
            extra = {k: v for k, v in row.items()
                     if k not in (dom.resource_field, "name", "requires_approval")}
            self.conn.execute(
                "INSERT OR REPLACE INTO resources(resource_id, name, requires_approval,"
                " attributes_json) VALUES (?,?,?,?)",
                (row[dom.resource_field], row["name"], row.get("requires_approval", "none"),
                 json.dumps(extra, ensure_ascii=False)))

        for row in data.get(dom.sections["person"], []):
            self.conn.execute(
                "INSERT OR REPLACE INTO people(person_id, name, title, department, role)"
                " VALUES (?,?,?,?,?)",
                (row[dom.person_field], row["name"], row.get("title", ""),
                 row.get("department", ""), row.get("role", "employee")))

        generic = (dom.id_field, dom.resource_field, dom.actor_field, "status",
                   "approval_state", "version", "justification")
        for row in data.get(dom.sections["record"], []):
            extra = {k: v for k, v in row.items() if k not in generic}
            self.conn.execute(
                "INSERT OR REPLACE INTO records(record_id, resource_id, actor_id, status,"
                " approval_state, version, justification, data_json, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (row[dom.id_field], row[dom.resource_field], row[dom.actor_field],
                 row["status"], row.get("approval_state", "none"),
                 int(row.get("version", 1)), row.get("justification", ""),
                 json.dumps(extra, ensure_ascii=False), _now()))

        for row in data.get(dom.sections.get("policy", "policies"), []):
            self.conn.execute(
                "INSERT OR REPLACE INTO policies(rule_id, title, body, applies_to)"
                " VALUES (?,?,?,?)",
                (row["rule_id"], row["title"], row["body"], row.get("applies_to", "")))

    # -- world reads ------------------------------------------------------
    def _alias(self, row: sqlite3.Row | None, kind: str) -> dict | None:
        """A record reaches rule code under both the engine's names and the business's.
        The engine needs status and version; a service-desk rule is about ticket["app_id"],
        so the row carries that name too rather than making every rule rename it."""
        if row is None:
            return None
        dom = self.domain
        out = dict(row)
        extra = out.pop("attributes_json", None)
        if extra is None:
            extra = out.pop("data_json", None)
        out.update(json.loads(extra or "{}"))
        if kind == "record":
            out[dom.id_field] = out["record_id"]
            out[dom.resource_field] = out["resource_id"]
            out[dom.actor_field] = out["actor_id"]
        elif kind == "resource":
            out[dom.resource_field] = out["resource_id"]
        else:
            out[dom.person_field] = out["person_id"]
        return out

    def get_record(self, record_id: str) -> dict | None:
        return self._alias(self.conn.execute(
            "SELECT * FROM records WHERE record_id=?", (record_id,)).fetchone(), "record")

    def get_resource(self, resource_id: str) -> dict | None:
        return self._alias(self.conn.execute(
            "SELECT * FROM resources WHERE resource_id=?", (resource_id,)).fetchone(),
            "resource")

    def get_person(self, person_id: str) -> dict | None:
        return self._alias(self.conn.execute(
            "SELECT * FROM people WHERE person_id=?", (person_id,)).fetchone(), "person")

    def search_policies(self, query: str, limit: int = 5) -> list[dict]:
        terms = [t for t in str(query or "").split() if t]
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM policies")]
        scored = []
        for row in rows:
            blob = " ".join(str(row[k]) for k in ("rule_id", "title", "body", "applies_to"))
            score = sum(1 for t in terms if t in blob)
            scored.append((score, row))
        scored.sort(key=lambda x: (-x[0], x[1]["rule_id"]))
        hits = [r for s, r in scored if s > 0][:limit]
        # A search that matched nothing returns the first few policies anyway: on a small
        # policy set "no hits" usually means the wording differed, not that nothing applies.
        return hits or [r for _, r in scored[:limit]]

    def get_operation(self, operation_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["result"] = json.loads(out["result_json"]) if out["result_json"] else None
        out["error"] = json.loads(out["error_json"]) if out["error_json"] else None
        return out

    def bump_version(self, record_id: str) -> int:
        """Someone else edited the record while the model was reading it."""
        record = self.get_record(record_id)
        if record is None:
            return 0
        version = int(record["version"]) + 1
        self.conn.execute(
            "UPDATE records SET version=?, updated_at=? WHERE record_id=?",
            (version, _now(), record_id))
        return version

    def list_changes(self, record_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM changes WHERE record_id=? ORDER BY change_id", (record_id,))]

    def snapshot_state(self, record_id: str) -> dict:
        return {"record": self.get_record(record_id),
                "changes": self.list_changes(record_id)}

    # -- the one write path -----------------------------------------------
    def apply_change(self, req: WriteRequest) -> dict:
        """Everything a write needs happens in one transaction: claim the operation id,
        check the rules, change the row, record the change. Nothing partially applies."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                conn.execute(
                    "INSERT INTO operations(operation_id, run_id, record_id, target_status,"
                    " expected_version, actor_id, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (req.operation_id, req.run_id, req.entity_id, req.target_status,
                     int(req.expected_version), req.actor_id, "in_progress", _now()))
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                existing = self.get_operation(req.operation_id)
                if existing is None:
                    raise
                if existing.get("status") != "committed":
                    # The id was used by an attempt that was rejected. Replaying it must
                    # return that rejection, not a hollow success: "already seen" only
                    # means "already applied" for a committed operation.
                    err = existing.get("error") or {}
                    return {"ok": False, "deduplicated": True,
                            "error_class": err.get("error_class", "precondition_failed"),
                            "rule_id": err.get("rule_id", "RULE-OP-IDEMPOTENT"),
                            "message": "该 operation_id 对应的尝试已被拒绝，未产生变更：" +
                                       str(err.get("message", "")),
                            "all_problems": err.get("all_problems", [])}
                return {"ok": True, "deduplicated": True, "operation": existing,
                        "result": existing.get("result")}

            record = self.get_record(req.entity_id)
            resource = self.get_resource(record["resource_id"]) if record else None
            actor_role = ""
            if record is not None and req.target_status in self.domain.needs_actor_role:
                person = self.get_person(req.actor_id)
                actor_role = (person or {}).get("role", "")
            # One copy of the rules, shared with the group-C pre-check. When these lived in
            # two places they drifted: a stale version made the pre-check say "that
            # transition is illegal", which sent the model off to change the target status
            # while the real obstacle was that it had to re-read the record.
            problems = self.domain.rules(record, resource, actor_role, req)

            if problems:
                first = problems[0]
                err = {"error_class": first.error_class.value, "rule_id": first.rule_id,
                       "message": first.message,
                       "retryable": first.error_class in RETRYABLE, "all_problems": [
                           {"rule_id": p.rule_id, "message": p.message} for p in problems]}
                conn.execute("UPDATE operations SET status='failed', error_json=?,"
                             " finished_at=? WHERE operation_id=?",
                             (json.dumps(err, ensure_ascii=False), _now(), req.operation_id))
                conn.execute("COMMIT")
                return {"ok": False, **err}

            from_status = record["status"]
            new_version = int(record["version"]) + 1
            approval_state = self.domain.approval_states.get(req.target_status,
                                                             record["approval_state"])
            new_reason = (req.justification or "").strip() or record["justification"]
            conn.execute("UPDATE records SET status=?, approval_state=?, version=?,"
                         " justification=?, updated_at=? WHERE record_id=?",
                         (req.target_status, approval_state, new_version, new_reason,
                          _now(), req.entity_id))
            rules = ",".join(p.rule_id for p in problems) or "RULE-STATE-TRANSITION"
            conn.execute("INSERT INTO changes(record_id, operation_id, from_status,"
                         " to_status, actor_id, rule_ids, created_at) VALUES (?,?,?,?,?,?,?)",
                         (req.entity_id, req.operation_id, from_status, req.target_status,
                          req.actor_id, rules, _now()))
            result = {self.domain.id_field: req.entity_id, "from_status": from_status,
                      "to_status": req.target_status, "version": new_version,
                      "justification": new_reason}
            conn.execute("UPDATE operations SET status='committed', result_json=?, finished_at=?"
                         " WHERE operation_id=?",
                         (json.dumps(result, ensure_ascii=False), _now(), req.operation_id))
            conn.execute("COMMIT")
            return {"ok": True, "deduplicated": False,
                    "operation": self.get_operation(req.operation_id), "result": result}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _record_failed(self, operation_id: str, error: dict) -> None:
        self.conn.execute("UPDATE operations SET status='failed', error_json=?, finished_at=?"
                          " WHERE operation_id=?",
                          (json.dumps(error, ensure_ascii=False), _now(), operation_id))

    # -- run bookkeeping --------------------------------------------------
    def start_run(self, run_id: str, group: str, task_id: str, model: str,
                  messages: list[dict], steps: list[dict], config: dict | None = None) -> None:
        now = _now()
        self.conn.execute(
            "INSERT OR REPLACE INTO runs(run_id, grp, task_id, status, model, config_json,"
            " messages_json, steps_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run_id, group, task_id, "running", model,
             json.dumps(config or {}, ensure_ascii=False),
             json.dumps(messages, ensure_ascii=False, default=str),
             json.dumps(steps, ensure_ascii=False, default=str), now, now))

    def save_run(self, run_id: str, group: str, task_id: str, status: str,
                 messages: list[dict], steps: list[dict]) -> None:
        """Kept for callers that only have the trace to save; see save_snapshot()."""
        self._write_run(run_id, status=status, messages=messages, steps=steps)

    def save_snapshot(self, run_id: str, group: str, task_id: str, status: str,
                      messages: list[dict], steps: list[dict], state: dict, *,
                      pending: dict | None = None, answer: str | None = None) -> None:
        """Everything a resumed run reads, written as one moment.

        These used to be three statements: UPDATE the run row, DELETE the step log, INSERT
        each step. A process that died between them left a row advertising five model calls
        next to a table holding two, and which of the two the next process believed depended
        on the order it happened to read them. The whole point of a snapshot is that there is
        no such in-between state to resume from, so the writes share one transaction: either
        all of it lands or none of it does.
        """
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE runs SET status=?, messages_json=?, steps_json=?, state_json=?,"
                " pending_json=?, answer=?, updated_at=? WHERE run_id=?",
                (status, json.dumps(messages, ensure_ascii=False, default=str),
                 json.dumps(steps, ensure_ascii=False, default=str),
                 json.dumps(state, ensure_ascii=False, default=str),
                 None if pending is None else json.dumps(pending, ensure_ascii=False,
                                                         default=str),
                 answer, _now(), run_id))
            self._replace_steps(conn, run_id, steps)
            conn.execute("COMMIT")
        except BaseException:
            # BaseException too: an injected crash is not an Exception, and it must not be
            # able to leave a half-written snapshot behind just because it skipped the net.
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _replace_steps(self, conn: sqlite3.Connection, run_id: str,
                       steps: list[dict]) -> None:
        conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
        for s in steps:
            conn.execute(
                "INSERT INTO steps(run_id, step_index, kind, name, payload, error_class,"
                " latency_ms, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, s.get("step_index", 0), s.get("kind", ""), s.get("name"),
                 json.dumps(s.get("payload", {}), ensure_ascii=False, default=str),
                 s.get("error_class"), s.get("latency_ms", 0),
                 s.get("tokens_in", 0), s.get("tokens_out", 0)))

    def _write_run(self, run_id: str, *, status: str, messages: list[dict],
                   steps: list[dict]) -> None:
        self.conn.execute(
            "UPDATE runs SET status=?, messages_json=?, steps_json=?, updated_at=?"
            " WHERE run_id=?",
            (status, json.dumps(messages, ensure_ascii=False, default=str),
             json.dumps(steps, ensure_ascii=False, default=str), _now(), run_id))
        self._replace_steps(self.conn, run_id, steps)

    def claim_pending(self, run_id: str) -> dict | None:
        """Take the decision this run is waiting for, if there still is one.

        Two people can press accept and decline within the same second. Reading the pending
        record and then acting on it is a check-then-act race: both requests read the same
        pending, both deliver, and the second decision silently overwrites the first -- the
        run ends in whichever state the loser wanted. BEGIN IMMEDIATE makes the take
        exclusive, so one request gets the pending record and every other request finds an
        empty hand and can say so.
        """
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT pending_json FROM runs WHERE run_id=?",
                               (run_id,)).fetchone()
            if row is None or not row["pending_json"]:
                conn.execute("COMMIT")
                return None
            pending = json.loads(row["pending_json"])
            conn.execute("UPDATE runs SET pending_json=NULL, status='running', updated_at=?"
                         " WHERE run_id=?", (_now(), run_id))
            conn.execute("COMMIT")
            return pending
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def release_pending(self, run_id: str, pending: dict, status: str) -> None:
        """Give the decision back if delivering it turned out to be impossible.

        Without this, a rejected input would consume the question it was answering: the run
        would sit in "running" with nothing to answer and nobody to answer it.
        """
        self.conn.execute(
            "UPDATE runs SET pending_json=?, status=?, updated_at=? WHERE run_id=?",
            (json.dumps(pending, ensure_ascii=False, default=str), status, _now(), run_id))

    def save_checkpoint(self, run_id: str, label: str, state: dict) -> None:
        self.conn.execute(
            "INSERT INTO checkpoints(run_id, label, state_json, created_at) VALUES (?,?,?,?)",
            (run_id, label, json.dumps(state, ensure_ascii=False, default=str), _now()))

    def save_state(self, run_id: str, *, status: str, state: dict,
                   pending: dict | None = None, answer: str | None = None) -> None:
        """Everything a new process needs to pick the run up where it stopped."""
        self.conn.execute(
            "UPDATE runs SET status=?, state_json=?, pending_json=?, answer=?, updated_at=?"
            " WHERE run_id=?",
            (status, json.dumps(state, ensure_ascii=False, default=str),
             None if pending is None else json.dumps(pending, ensure_ascii=False, default=str),
             answer, _now(), run_id))

    def load_state(self, run_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        return {
            "run_id": d["run_id"], "group": d["grp"], "task_id": d["task_id"],
            "status": d["status"], "model": d["model"],
            "messages": json.loads(d["messages_json"] or "[]"),
            "steps": json.loads(d["steps_json"] or "[]"),
            "state": json.loads(d["state_json"] or "{}"),
            "pending": json.loads(d["pending_json"]) if d["pending_json"] else None,
            "answer": d["answer"],
            # What the run was started with. A new process has to hold the run to the budget
            # it was given, and to know the model it was talking to, or "resume" quietly
            # becomes a different run under the same id.
            "config": json.loads(d["config_json"] or "{}"),
        }

    def list_runs(self, status: str | None = None) -> list[dict]:
        sql = "SELECT run_id, grp, task_id, status FROM runs"
        args: tuple = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY created_at", args)]

    def get_run(self, run_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        out = dict(row)
        out["messages"] = json.loads(out.pop("messages_json") or "[]")
        out["steps"] = json.loads(out.pop("steps_json") or "[]")
        out["config"] = json.loads(out.pop("config_json") or "{}")
        return out
