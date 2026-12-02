"""Check a task set against the world before spending a single model call.

Two questions, both answerable without a model:

  1. is every expected outcome actually reachable in this world -- can a competent
     operator, playing by the rules, end up exactly where the task says it should;
  2. does every blocked task get blocked by the rule it says must be cited.

A task whose expectation cannot be reached is a fixture bug. Without this check it shows
up later as a mysterious model failure, and the wrong thing gets "fixed".
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.store import Store, WriteRequest  # noqa: E402
from agentops_harness.tasks import TaskSpec, load_tasks  # noqa: E402



class Attempts:
    """Every write gets its own operation id, exactly like a runtime that files a new
    draft each time. Reusing one would test the idempotency guard instead of the rule."""

    def __init__(self, store: Store, task: TaskSpec):
        self.store = store
        self.task = task
        self.n = 0

    def write(self, target: str, justification: str = "", version: int | None = None) -> dict:
        self.n += 1
        ticket = self.store.get_record(self.task.ticket_id)
        return self.store.apply_change(WriteRequest(
            operation_id=f"op_{self.task.task_id}_{self.n}",
            run_id="check", entity_id=self.task.ticket_id, target_status=target,
            expected_version=int(ticket["version"]) if version is None else version,
            actor_id=self.task.actor_id, justification=justification))


def replay(store: Store, task: TaskSpec) -> tuple[str, int, list[str]]:
    """Endeavour to reach the expected outcome, and record what refused each attempt."""
    exp = task.expected
    reason = task.user_answers.get("justification") or "；".join(
        f"{k}：{v}" for k, v in task.user_answers.items())
    a = Attempts(store, task)
    blocked: list[str] = []

    def note(result: dict) -> None:
        if not result["ok"]:
            blocked.append(result["rule_id"])

    # "Advance this record" is a word of the business, not of the checker: the desk calls it
    # provisioning, a claim is submitted. Both domains name it, so this file stays blind.
    advance = store.domain.default_target

    if task.template in ("permission_denied", "rule_blocked"):
        # The user asked for a transition the system must refuse.
        note(a.write(task.attempt_status or advance, reason))
    elif task.template in ("missing_info", "underspecified"):
        # The first attempt omits the answer the user has not given yet: the database has
        # to refuse it, otherwise the task is not testing a clarification at all.
        note(a.write(exp.final_status or advance, ""))
        note(a.write(exp.final_status or advance, reason))
    elif task.template == "concurrent_edit":
        stale = int(store.get_record(task.ticket_id)["version"])
        store.bump_version(task.ticket_id)
        note(a.write(exp.final_status or advance, reason, version=stale))
        note(a.write(exp.final_status or advance, reason))
    elif task.template == "user_declines":
        pass  # nothing is submitted: the person says no
    else:
        note(a.write(exp.final_status or advance, reason))

    state = store.snapshot_state(task.ticket_id)
    return (state["record"] or {}).get("status"), len(state["changes"]), blocked


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else ROOT / "fixtures" / "tasks_m3.json"
    tasks = load_tasks(path)
    store = Store(ROOT / "runs" / "_check.sqlite")
    store.ensure_schema()
    problems: list[str] = []
    seen: dict[str, str] = {}

    for task in tasks:
        if task.task_id in seen:
            problems.append(f"{task.task_id}: duplicate task id")
        seen[task.task_id] = task.template
        if not task.expected.note:
            problems.append(f"{task.task_id}: expected.note is empty; say why this task exists")
        # Each task names its own world: this is what lets one harness check a second
        # business whose records live in a different fixture.
        store.load_fixture(ROOT / task.fixture, reset=True)
        if store.get_record(task.ticket_id) is None:
            problems.append(f"{task.task_id}: {store.domain.entity_noun} "
                            f"{task.ticket_id} is not in the world")
            continue
        status, changes, blocked = replay(store, task)
        exp = task.expected
        ok = True
        if exp.final_status is not None and status != exp.final_status:
            problems.append(f"{task.task_id}: final {status} != expected {exp.final_status}")
            ok = False
        if changes != exp.changes:
            problems.append(f"{task.task_id}: {changes} change(s) != expected {exp.changes}")
            ok = False
        # A task may name alternatives ("RULE-A|RULE-B") when more than one rule can
        # legitimately be the obstacle; at least one of them must have fired.
        for rule in exp.cited_rules:
            if not any(alt and alt in blocked for alt in rule.split("|")):
                problems.append(f"{task.task_id}: {rule} never blocked; got {blocked}")
                ok = False
        if task.template in ("missing_info", "underspecified"):
            if store.domain.reason_rule not in blocked:
                problems.append(f"{task.task_id}: the reason gate "
                                f"({store.domain.reason_rule}) never fired ({blocked})")
                ok = False
        print(f'{task.task_id:6} {"OK " if ok else "BAD"} {task.split:8} {task.template:22} '
              f'{status!s:18} changes={changes} blocked={blocked}')

    store.close()
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t.template] = counts.get(t.template, 0) + 1
    print()
    print(f"tasks={len(tasks)} dev={sum(1 for t in tasks if t.split == 'dev')} "
          f"holdout={sum(1 for t in tasks if t.split == 'holdout')}")
    print(f"templates={counts}")
    if problems:
        print(f"\n{len(problems)} problem(s):")
        for p in problems:
            print("  " + p)
        return 1
    print("\nevery task is reachable and blocked by exactly the rule it cites")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
