"""M1: a snapshot is one write, or it is not a snapshot.

The runtime used to save three separate things for every step of a run: an UPDATE of the
run row, a DELETE of the step log, and an INSERT per step. A process that died in the
middle left a row claiming five model calls next to a table holding two -- and the next
process resumed from whichever of the two it happened to read first.

These tests do not care how the store is implemented. They care that after any failure the
database holds one coherent moment of the run, and that "coherent" is checked by reading
both halves and comparing them.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.store import Store  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"


def _store(tmp_path, name="snap.sqlite"):
    store = Store(tmp_path / name)
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    store.start_run("run_snap", "D", "T-3001", "test-model", [], [],
                    config={"budget": {"max_steps": 3}})
    return store


def _steps(n):
    return [{"step_index": i, "kind": "llm", "name": "call", "payload": {"i": i}}
            for i in range(n)]


def _snapshot(store, steps, messages=None, state=None, status="running",
              pending=None, answer=None):
    store.save_snapshot("run_snap", "D", "T-3001", status,
                        [{"role": "system", "content": "s"}] if messages is None else messages,
                        steps, {"llm_calls": len(steps)} if state is None else state,
                        pending=pending, answer=answer)


def _row_steps(store):
    return store.conn.execute(
        "SELECT step_index FROM steps WHERE run_id=? ORDER BY step_index",
        ("run_snap",)).fetchall()


def test_a_snapshot_that_fails_halfway_leaves_the_last_good_one(tmp_path):
    """The half-written snapshot must not be visible at all -- not the new messages,
    not the new counters, not the pending decision that went with them."""
    store = _store(tmp_path)
    _snapshot(store, _steps(2), messages=[{"role": "user", "content": "first"}],
              state={"llm_calls": 2})
    before = store.load_state("run_snap")
    assert len(_row_steps(store)) == 2

    real = store._replace_steps

    def die_midway(conn, run_id, steps):
        real(conn, run_id, steps[:1])
        raise RuntimeError("the process died while rewriting the step log")

    store._replace_steps = die_midway
    with pytest.raises(RuntimeError):
        _snapshot(store, _steps(5), messages=[{"role": "user", "content": "second"}],
                  state={"llm_calls": 5}, status="waiting_for_confirmation",
                  pending={"kind": "confirm", "summary": "将工单推进为 provisioning"})
    store._replace_steps = real

    after = store.load_state("run_snap")
    assert after["messages"] == before["messages"]
    assert after["steps"] == before["steps"]
    assert after["state"] == before["state"]
    assert after["status"] == "running"
    assert after["pending"] is None
    assert len(_row_steps(store)) == 2


def test_the_run_row_and_the_step_table_describe_the_same_moment(tmp_path):
    store = _store(tmp_path)
    _snapshot(store, _steps(3), state={"llm_calls": 3, "tokens_out": 900},
              status="waiting_for_confirmation",
              pending={"kind": "confirm", "summary": "将工单推进为 provisioning"})

    snap = store.load_state("run_snap")
    assert [s["step_index"] for s in snap["steps"]] == [0, 1, 2]
    assert [r["step_index"] for r in _row_steps(store)] == [0, 1, 2]
    assert snap["state"]["tokens_out"] == 900
    assert snap["pending"]["kind"] == "confirm"
    assert snap["status"] == "waiting_for_confirmation"


def test_a_later_snapshot_replaces_the_step_log_instead_of_growing_it(tmp_path):
    store = _store(tmp_path)
    _snapshot(store, _steps(4))
    _snapshot(store, _steps(2), status="completed", answer="好了")

    snap = store.load_state("run_snap")
    assert [s["step_index"] for s in snap["steps"]] == [0, 1]
    assert [r["step_index"] for r in _row_steps(store)] == [0, 1]
    assert snap["answer"] == "好了"
