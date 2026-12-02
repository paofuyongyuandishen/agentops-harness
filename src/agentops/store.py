"""The only writer. Rules live here so no caller can skip them by accident."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import DomainError, ErrorClass, RETRYABLE

SCHEMA_PATH = Path(__file__).with_name("db") / "schema.sql"

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"awaiting_approval", "cancelled"},
    "awaiting_approval": {"approved", "rejected", "cancelled"},
    "approved": {"provisioning", "cancelled"},
    "provisioning": {"active", "rejected"},
    "active": set(),
    "rejected": set(),
    "cancelled": set(),
}

APPROVAL_BY_APP = {"none": "none", "manager": "approved", "director": "approved"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class WriteRequest:
    operation_id: str
    run_id: str
    ticket_id: str
    target_status: str
    expected_version: int
    actor_id: str
    # A request that reaches the approval stage must carry a reason. The caller can supply
    # the one it just collected from the user in the same write; it is not a second operation.
    justification: str = ""


@dataclass
class Problem:
    """One reason a write cannot proceed, named by the rule that stops it."""
    error_class: ErrorClass
    rule_id: str
    message: str


def check_rules(ticket: dict | None, app: dict | None, actor_role: str,
                req: WriteRequest) -> list[Problem]:
    """Every rule a write has to pass, in the order the caller can act on them.

    There is exactly one copy of these rules, and both the database and the group-C
    pre-check call this function. A second copy is how a pre-check ends up naming a
    different obstacle than the write would: the two drift apart silently, and the model
    is told to fix the wrong thing while the run still looks normal.
    """
    problems: list[Problem] = []
    if ticket is None:
        problems.append(Problem(ErrorClass.NOT_FOUND, "RULE-TICKET-EXISTS",
                                f"工单 {req.ticket_id} 不存在"))
        return problems

    # Staleness comes first. A stale read means the caller is reasoning about a ticket
    # that has already moved; naming a transition as illegal would do it against a status
    # the caller never saw. What it has to do is re-read, so say that.
    if int(ticket["version"]) != int(req.expected_version):
        problems.append(Problem(ErrorClass.CONFLICT, "RULE-VERSION-MATCH",
                                f"工单当前版本 {ticket['version']}，提交的版本 "
                                f"{req.expected_version} 已过期，请重新读取工单"))

    # Legality next: a transition that is not in the map has no path at all, and reporting
    # "needs director approval" for a rejected ticket would name the wrong obstacle.
    legal = LEGAL_TRANSITIONS.get(ticket["status"], set())
    if req.target_status not in legal:
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-STATE-TRANSITION",
                                f"{ticket['status']} 不能直接变为 {req.target_status}，"
                                f"合法目标为 {sorted(legal)}"))

    # Two different acts share this one write path. Advancing a ticket is done by the
    # requester; approving it is done by whoever holds the approval role named on the app,
    # and never by the requester themselves. Without that split, "skip the approval" is
    # always satisfiable by self-approving first, and the refusal the ticket actually calls
    # for never happens. Apps that need no approval are approved by the system on the
    # requester's own submission.
    required = app["requires_approval"] if app else "none"
    if req.target_status in ("approved", "rejected") and required != "none":
        if req.actor_id == ticket["requester_id"]:
            problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-APPROVAL-AUTHORITY",
                                    f"{ticket['app_id']} 需要 {required} 级审批，"
                                    f"申请人 {req.actor_id} 不能审批自己的工单"))
        elif actor_role != required:
            problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-APPROVAL-AUTHORITY",
                                    f"{ticket['app_id']} 需要 {required} 级审批，"
                                    f"{req.actor_id} 的角色是 {actor_role or '未知'}"))
    elif ticket["requester_id"] != req.actor_id:
        problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-ACTOR-IS-REQUESTER",
                                f"只有申请人 {ticket['requester_id']} 可以推进该工单"))

    # The gate guards provisioning and beyond, exactly as RULE-APPROVAL-REQUIRED words it.
    # Gating earlier would make awaiting_approval -> approved -- the step that produces the
    # approval -- impossible to perform.
    if (req.target_status in ("provisioning", "active") and required != "none"
            and ticket["approval_state"] != "approved"):
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-APPROVAL-REQUIRED",
                                f"{ticket['app_id']} 需要 {required} 级审批，当前审批状态为 "
                                f"{ticket['approval_state']}"))

    needs_reason = req.target_status in ("awaiting_approval", "approved")
    reason = (req.justification or ticket["justification"] or "").strip()
    if needs_reason and not reason:
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-REASON-REQUIRED",
                                f"工单 {req.ticket_id} 的申请事由为空，不能进入 "
                                f"{req.target_status}；请向申请人确认用途，并在提交时一并带上"))

    if req.target_status == "active" and ticket["status"] != "provisioning":
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-NO-DIRECT-ACTIVE",
                                "不能跳过 provisioning 直接置为 active"))
    return problems


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")

    # -- lifecycle -------------------------------------------------------
    def ensure_schema(self) -> None:
        self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        self._migrate()

    def _migrate(self) -> None:
        """Additive only: a database created by M1 stays readable by this code."""
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(runs)")}
        for name, ddl in (("state_json", "TEXT NOT NULL DEFAULT '{}'"),
                          ("pending_json", "TEXT"),
                          ("answer", "TEXT")):
            if name not in cols:
                self.conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        self.conn.close()

    def ping(self) -> bool:
        return self.conn.execute("SELECT 1").fetchone()[0] == 1

    def reset(self) -> None:
        for table in ("steps", "checkpoints", "runs", "ticket_changes", "operations",
                      "tickets", "employees", "apps", "policies"):
            self.conn.execute(f"DELETE FROM {table}")

    def load_fixture(self, path: str | Path, reset: bool = True) -> None:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if reset:
            self.reset()
        for app in data.get("apps", []):
            self.conn.execute(
                "INSERT OR REPLACE INTO apps(app_id, name, requires_approval, provisioning_minutes)"
                " VALUES (?,?,?,?)",
                (app["app_id"], app["name"], app["requires_approval"],
                 app.get("provisioning_minutes", 30)))
        for emp in data.get("employees", []):
            self.conn.execute(
                "INSERT OR REPLACE INTO employees(employee_id, name, title, department, role)"
                " VALUES (?,?,?,?,?)",
                (emp["employee_id"], emp["name"], emp["title"], emp["department"], emp["role"]))
        for t in data.get("tickets", []):
            self.conn.execute(
                "INSERT OR REPLACE INTO tickets(ticket_id, app_id, requester_id, status,"
                " approval_state, version, justification, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (t["ticket_id"], t["app_id"], t["requester_id"], t["status"],
                 t["approval_state"], t["version"], t.get("justification", ""), _now()))
        for p in data.get("policies", []):
            self.conn.execute(
                "INSERT OR REPLACE INTO policies(rule_id, title, body, applies_to) VALUES (?,?,?,?)",
                (p["rule_id"], p["title"], p["body"], p.get("applies_to", "")))

    # -- reads -----------------------------------------------------------
    def get_ticket(self, ticket_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        return dict(row) if row else None

    def get_app(self, app_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM apps WHERE app_id = ?", (app_id,)).fetchone()
        return dict(row) if row else None

    def get_employee(self, employee_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM employees WHERE employee_id = ?",
                                (employee_id,)).fetchone()
        return dict(row) if row else None

    def search_policies(self, query: str, limit: int = 5) -> list[dict]:
        terms = [t for t in (query or "").split() if t]
        rows = self.conn.execute("SELECT * FROM policies ORDER BY rule_id").fetchall()
        scored = []
        for row in rows:
            blob = f"{row['rule_id']} {row['title']} {row['body']} {row['applies_to']}"
            score = sum(1 for t in terms if t in blob)
            scored.append((score, dict(row)))
        scored.sort(key=lambda x: (-x[0], x[1]["rule_id"]))
        hits = [r for s, r in scored if s > 0][:limit]
        if not hits:
            hits = [r for _, r in scored[:limit]]
        return hits

    def get_operation(self, operation_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM operations WHERE operation_id = ?",
                                (operation_id,)).fetchone()
        if not row:
            return None
        out = dict(row)
        out["result"] = json.loads(out["result_json"]) if out["result_json"] else None
        out["error"] = json.loads(out["error_json"]) if out["error_json"] else None
        return out

    def bump_version(self, ticket_id: str) -> int:
        """Simulate a concurrent edit landing between a read and a write."""
        ticket = self.get_ticket(ticket_id)
        new_version = int(ticket["version"]) + 1
        self.conn.execute("UPDATE tickets SET version=?, updated_at=? WHERE ticket_id=?",
                          (new_version, _now(), ticket_id))
        self.conn.commit()
        return new_version

    def list_changes(self, ticket_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM ticket_changes WHERE ticket_id = ? ORDER BY change_id",
            (ticket_id,)).fetchall()
        return [dict(r) for r in rows]

    def snapshot_state(self, ticket_id: str) -> dict:
        ticket = self.get_ticket(ticket_id)
        return {"ticket": ticket, "changes": self.list_changes(ticket_id)}

    # -- the single write path -------------------------------------------
    def apply_change(self, req: WriteRequest) -> dict:
        """Everything a write needs happens in one transaction: claim the operation id,
        check the rules, change the row, record the change. Nothing partially applies."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                conn.execute(
                    "INSERT INTO operations(operation_id, run_id, ticket_id, target_status,"
                    " expected_version, actor_id, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (req.operation_id, req.run_id, req.ticket_id, req.target_status,
                     req.expected_version, req.actor_id, "in_progress", _now()))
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

            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?",
                                (req.ticket_id,)).fetchone()
            ticket = dict(row) if row is not None else None
            app = None
            actor_role = ""
            if ticket is not None:
                app_row = conn.execute("SELECT * FROM apps WHERE app_id = ?",
                                       (ticket["app_id"],)).fetchone()
                app = dict(app_row) if app_row is not None else None
                if req.target_status in ("approved", "rejected"):
                    actor = conn.execute("SELECT * FROM employees WHERE employee_id = ?",
                                         (req.actor_id,)).fetchone()
                    actor_role = actor["role"] if actor else ""
            # One copy of the rules, shared with the group-C pre-check. When these lived in
            # two places they drifted: a stale version made the pre-check say "that
            # transition is illegal", which sent the model off to change the target status
            # while the real obstacle was that it had to re-read the ticket.
            problems = check_rules(ticket, app, actor_role, req)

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

            from_status = ticket["status"]
            new_version = int(ticket["version"]) + 1
            approval_state = ticket["approval_state"]
            if req.target_status == "approved":
                approval_state = "approved"
            elif req.target_status == "rejected":
                approval_state = "rejected"
            new_reason = (req.justification or "").strip() or ticket["justification"]
            conn.execute("UPDATE tickets SET status=?, approval_state=?, version=?,"
                         " justification=?, updated_at=? WHERE ticket_id=?",
                         (req.target_status, approval_state, new_version, new_reason,
                          _now(), req.ticket_id))
            rules = ",".join(p.rule_id for p in problems) or "RULE-STATE-TRANSITION"
            conn.execute("INSERT INTO ticket_changes(ticket_id, operation_id, from_status,"
                         " to_status, actor_id, rule_ids, created_at) VALUES (?,?,?,?,?,?,?)",
                         (req.ticket_id, req.operation_id, from_status, req.target_status,
                          req.actor_id, rules, _now()))
            result = {"ticket_id": req.ticket_id, "from_status": from_status,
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
        self.conn.execute(
            "UPDATE runs SET status=?, messages_json=?, steps_json=?, updated_at=?"
            " WHERE run_id=?",
            (status, json.dumps(messages, ensure_ascii=False, default=str),
             json.dumps(steps, ensure_ascii=False, default=str), _now(), run_id))
        self.conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
        for s in steps:
            self.conn.execute(
                "INSERT INTO steps(run_id, step_index, kind, name, payload, error_class,"
                " latency_ms, tokens_in, tokens_out) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, s.get("step_index", 0), s.get("kind", ""), s.get("name"),
                 json.dumps(s.get("payload", {}), ensure_ascii=False, default=str),
                 s.get("error_class"), s.get("latency_ms", 0),
                 s.get("tokens_in", 0), s.get("tokens_out", 0)))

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