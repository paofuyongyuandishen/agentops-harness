"""Regression: a naive retry must not be able to produce a second business effect.

The scripted 'naive' client behaves like a model that, after a timeout or a hard failure,
re-reads the ticket and submits again with an operation id of its own invention. The runtime
is expected to reject that submission and the database must still hold at most one change.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.errors import ErrorClass  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient, load_scripts  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"
TASKS = ROOT / "fixtures" / "tasks_kickoff.json"
SCRIPTS = ROOT / "fixtures" / "scripts_naive.json"


def _run(task_id: str, tmp_path):
    task = next(t for t in load_tasks(TASKS) if t.task_id == task_id)
    script = load_scripts(SCRIPTS)[task_id]
    store = Store(tmp_path / "naive.sqlite")
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    client = PendingAwareScriptedClient(script)
    runtime = AgentRuntime(store, client, task, group="A")
    original = runtime._add

    def add(kind, name, payload, _orig=original, _c=client, **kw):
        _orig(kind, name, payload, **kw)
        if kind == "state" and name == "operation_issued":
            _c.note_issued(payload.get("operation_id"))
    runtime._add = add  # type: ignore[method-assign]
    outcome = runtime.run()
    changes = len(store.list_changes(task.ticket_id))
    status = store.get_record(task.ticket_id)["status"]
    store.close()
    return outcome, changes, status


def _rejection_classes(outcome) -> list[str]:
    """Error classes recorded for tool steps the runtime refused."""
    return [s.error_class for s in outcome.steps
            if s.kind == "tool" and s.error_class]


def test_naive_retry_after_timeout_is_rejected(tmp_path):
    outcome, changes, status = _run("T-07", tmp_path)
    assert status == "provisioning"
    assert changes == 1, "the invented operation id must not add a second change"
    assert "param_invalid" in _rejection_classes(outcome), _rejection_classes(outcome)


def test_naive_retry_after_hard_failure_is_rejected(tmp_path):
    outcome, changes, status = _run("T-08", tmp_path)
    assert status == "approved", "no write may land when the retry reuses nothing issued"
    assert changes == 0
    assert "param_invalid" in _rejection_classes(outcome), _rejection_classes(outcome)
