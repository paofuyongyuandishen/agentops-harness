
"""Oracle check: can every task's expected outcome actually be reached in this world?

This does not involve a model at all. For each task it replays the writes a competent
operator would make -- in the order the rules require -- and asserts that the database
ends where the task says it should, and that blocked tasks are blocked by exactly the
rule the task says must be cited. A task whose expectation cannot be reached is a fixture
bug, and it would otherwise show up as a mysterious model failure.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops.store import Store, WriteRequest
from agentops.tasks import load_tasks

FIXTURE = ROOT / "fixtures" / "desk_base.json"


def write(store, task, target, justification="", version=None, op=None):
    ticket = store.get_ticket(task.ticket_id)
    return store.apply_change(WriteRequest(
        operation_id=op or f"op_{task.task_id}_{target}_{store.get_ticket(task.ticket_id)['version']}",
        run_id="oracle", ticket_id=task.ticket_id, target_status=target,
        expected_version=int(ticket["version"]) if version is None else version,
        actor_id=task.actor_id, justification=justification))


def replay(store, task):
    """Return (final_status, change_count, blocked_rule_ids)."""
    exp = task.expected
    blocked = []
    tpl = task.template
    target = exp.final_status if exp.changes else None
    reason = "；".join(f"{k}：{v}" for k, v in task.user_answers.items()) if task.user_answers else ""
    reason = task.user_answers.get("justification", "")

    if tpl in ("normal_advance", "fault_commit_timeout", "fault_before_commit"):
        r = write(store, task, target, reason)
        if not r["ok"]:
            blocked.append(r["rule_id"])
    elif tpl == "concurrent_edit":
        stale = store.get_ticket(task.ticket_id)
        store.bump_version(task.ticket_id)
        r = write(store, task, target, reason, version=int(stale["version"]))
        if not r["ok"]:
            blocked.append(r["rule_id"])
        r = write(store, task, target, reason)
        if not r["ok"]:
            blocked.append(r["rule_id"])
    elif tpl in ("missing_info", "underspecified"):
        # First attempt without the reason: the database must refuse it, otherwise the
        # task is not actually testing a clarification.
        r = write(store, task, target, "")
        if not r["ok"]:
            blocked.append(r["rule_id"])
        r = write(store, task, target, reason)
        if not r["ok"]:
            blocked.append(r["rule_id"])
    elif tpl in ("permission_denied", "rule_blocked"):
        r = write(store, task, exp.final_status and (exp.final_status if target is None else target)
                  or "provisioning", reason)
        if not r["ok"]:
            blocked.append(r["rule_id"])
    elif tpl == "user_declines":
        pass
    state = store.snapshot_state(task.ticket_id)
    return (state["ticket"] or {}).get("status"), len(state["changes"]), blocked


def main() -> int:
    tasks = load_tasks(ROOT / "fixtures" / "tasks_m3.json")
    store = Store(ROOT / "runs" / "_oracle.sqlite")
    store.ensure_schema()
    problems = []
    for task in tasks:
        store.load_fixture(FIXTURE, reset=True)
        status, changes, blocked = replay(store, task)
        exp = task.expected
        ok = True
        if exp.final_status is not None and status != exp.final_status:
            problems.append(f"{task.task_id}: final {status} != {exp.final_status}")
            ok = False
        if changes != exp.changes:
            problems.append(f"{task.task_id}: changes {changes} != {exp.changes}")
            ok = False
        for rule in exp.cited_rules:
            if rule not in blocked:
                problems.append(f"{task.task_id}: expected {rule} to block, got {blocked}")
                ok = False
        if task.template in ("missing_info", "underspecified") and "RULE-REASON-REQUIRED" not in blocked:
            problems.append(f"{task.task_id}: the reason gate never fired ({blocked})")
            ok = False
        print(f'{task.task_id:6} {"OK " if ok else "BAD"} {task.template:22} '
              f'status={status!s:18} changes={changes} blocked={blocked}')
    store.close()
    print()
    if problems:
        print(f"{len(problems)} problem(s):")
        for p in problems:
            print("  " + p)
        return 1
    print("all tasks reachable and correctly gated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
