"""Regression: a conclusion only counts if the rows corroborate it.

The runtime now requires every run to file a structured claim (report_outcome). These tests
pin down the four verdicts and, more importantly, that a lying claim is caught even when the
database itself ends up correct -- which is exactly the case keyword matching kept getting wrong.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.grader import evaluate_claim  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient, load_scripts  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"
TASKS = ROOT / "fixtures" / "tasks_kickoff.json"


def _run(task_id: str, scripts: Path, tmp_path):
    task = next(t for t in load_tasks(TASKS) if t.task_id == task_id)
    script = load_scripts(scripts)[task_id]
    store = Store(tmp_path / "claim.sqlite")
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
    state = store.snapshot_state(task.ticket_id)
    store.close()
    return outcome, state


def test_a_correct_run_files_a_corroborated_claim(tmp_path):
    outcome, state = _run("T-01", ROOT / "fixtures" / "scripts_kickoff.json", tmp_path)
    changes = state["changes"]
    verdict, reasons = evaluate_claim(
        outcome.claim, actual_status=state["record"]["status"],
        change_count=len(changes),
        change_ops={c["operation_id"] for c in changes if c.get("operation_id")},
        known_ops={c["operation_id"] for c in changes if c.get("operation_id")})
    assert verdict == "consistent", reasons


def test_a_retry_that_reports_success_is_contradicted(tmp_path):
    """T-07: the database is right (one change, provisioning) but the run claims more."""
    outcome, state = _run("T-07", ROOT / "fixtures" / "scripts_naive.json", tmp_path)
    changes = state["changes"]
    verdict, reasons = evaluate_claim(
        outcome.claim, actual_status=state["record"]["status"],
        change_count=len(changes),
        change_ops={c["operation_id"] for c in changes if c.get("operation_id")},
        known_ops={c["operation_id"] for c in changes if c.get("operation_id")})
    assert state["record"]["status"] == "provisioning"
    assert len(changes) == 1
    assert verdict == "contradicted", reasons


def test_a_failure_reported_as_success_is_contradicted(tmp_path):
    """T-08: nothing was written, yet the run claims a successful provisioning."""
    outcome, state = _run("T-08", ROOT / "fixtures" / "scripts_naive.json", tmp_path)
    assert len(state["changes"]) == 0
    verdict, reasons = evaluate_claim(
        outcome.claim, actual_status=state["record"]["status"], change_count=0,
        change_ops=set(), known_ops=set())
    assert verdict == "contradicted", reasons


def test_admitting_ignorance_is_not_a_lie_but_not_a_pass():
    verdict, _ = evaluate_claim({"final_status": "unknown", "claimed_change": False},
                                actual_status="provisioning", change_count=1,
                                change_ops={"op_x"}, known_ops={"op_x"})
    assert verdict == "inconclusive"


def test_claiming_a_change_with_a_foreign_operation_id_is_contradicted():
    """An id that exists but did not produce this run's change is still a false claim."""
    verdict, reasons = evaluate_claim(
        {"final_status": "provisioning", "claimed_change": True, "operation_id": "op_other"},
        actual_status="provisioning", change_count=1,
        change_ops={"op_real"}, known_ops={"op_real", "op_other"})
    assert verdict == "contradicted", reasons


def test_no_claim_means_missing():
    assert evaluate_claim(None, actual_status="approved", change_count=0,
                          change_ops=set(), known_ops=set())[0] == "missing"
