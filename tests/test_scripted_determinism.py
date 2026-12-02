"""The committed scripted baseline must not change between two identical runs.

Without that, every execution rewrote runs/m1/scripted_results.json -- random operation ids
and wall-clock timings -- and a real regression had to be spotted inside a 90-line diff.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.scripted_runner import run_scripted_set  # noqa: E402


def _run(tmp_path, name):
    rows = run_scripted_set(
        ROOT / "fixtures" / "tasks_kickoff.json",
        ROOT / "fixtures" / "scripts_kickoff.json",
        db_path=tmp_path / f"{name}.sqlite",
        out_dir=tmp_path, out_name=name,
    )
    return (tmp_path / f"{name}_results.json").read_bytes(), rows


def test_scripted_baseline_is_byte_identical_across_runs(tmp_path):
    first, rows = _run(tmp_path, "a")
    second, _ = _run(tmp_path, "b")
    assert first == second
    # and it is still a real baseline: every task passes and the trace is recorded
    assert all(r["passed"] for r in rows)
    # one id per task, not one id reused: a shared run id would make the database rows
    # of different tasks indistinguishable in the trace view
    ids = [r["run_id"] for r in rows]
    assert len(set(ids)) == len(ids)
    assert any(s["name"] == "operation_issued" for r in rows for s in r["trace"])
