"""M1: one question, one answer -- even when two people press the button at once.

The web endpoint used to read the pending record, decide, and then write. Between the read
and the write another request could do the same, so two opposite decisions both looked
legal and the run ended in whichever arrived last. A check-then-act gap is invisible in a
single-threaded test, so these tests deliberately put two requests in the gap.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ["AGENTOPS_WEB_RUNS"] = str(ROOT / "runs" / "_concurrent")

from fastapi.testclient import TestClient  # noqa: E402

from agentops_harness.store import Store  # noqa: E402
from agentops_harness.web import app  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"


def _store(tmp_path, name="pending.sqlite"):
    store = Store(tmp_path / name)
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    store.start_run("run_p", "A", "T-3001", "test-model", [], [])
    return store


def test_the_pending_question_can_only_be_taken_once(tmp_path):
    store = _store(tmp_path)
    store.save_state("run_p", status="waiting_for_confirmation",
                     state={"llm_calls": 2},
                     pending={"kind": "confirm", "summary": "将工单推进为 provisioning"})

    first = store.claim_pending("run_p")
    second = store.claim_pending("run_p")
    assert first["kind"] == "confirm"
    assert second is None
    # Taking the question also releases the run from "waiting": a run that still says it is
    # waiting invites the next request to try again.
    assert store.load_state("run_p")["status"] == "running"
    assert store.load_state("run_p")["pending"] is None


def test_a_decision_that_could_not_be_used_is_handed_back(tmp_path):
    store = _store(tmp_path)
    pending = {"kind": "confirm", "summary": "将工单推进为 provisioning"}
    store.save_state("run_p", status="waiting_for_confirmation", state={}, pending=pending)

    taken = store.claim_pending("run_p")
    store.release_pending("run_p", taken, "waiting_for_confirmation")

    after = store.load_state("run_p")
    assert after["pending"]["kind"] == "confirm"
    assert after["status"] == "waiting_for_confirmation"
    assert store.claim_pending("run_p") is not None


def _wait_pending(client, run_id, limit=80):
    for _ in range(limit):
        d = client.get(f"/api/runs/{run_id}").json()
        if (d.get("pending") or {}) and d["status"] == "waiting_for_confirmation":
            return d
        if d["status"] in ("completed", "failed") and not d.get("pending"):
            raise AssertionError(f"run settled without asking: {d.get('answer')}")
        time.sleep(0.2)
    raise AssertionError("run never asked for confirmation")


def _settle(client, run_id, limit=80):
    for _ in range(limit):
        d = client.get(f"/api/runs/{run_id}").json()
        if d["status"] in ("completed", "failed") and not d.get("pending"):
            return d
        time.sleep(0.2)
    raise AssertionError("run never settled")


@pytest.mark.parametrize("attempt", range(3))
def test_two_opposite_decisions_cannot_both_be_taken(attempt):
    """Accept and decline fired together: exactly one is honoured, the other is refused."""
    client = TestClient(app)
    run_id = client.post("/api/runs", json={"task_id": "T-01", "group": "A",
                                            "mode": "scripted"}).json()["run_id"]
    before = _wait_pending(client, run_id)

    codes: dict[str, int] = {}
    barrier = threading.Barrier(2)

    def press(decision):
        barrier.wait()
        r = client.post(f"/api/runs/{run_id}/input", json={"decision": decision})
        codes[decision] = r.status_code

    threads = [threading.Thread(target=press, args=(d,)) for d in ("accept", "decline")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(codes.values()) == [200, 409], codes
    winner = [d for d, c in codes.items() if c == 200][0]

    d = _settle(client, run_id)
    changes = len(d["changes"])
    if winner == "accept":
        assert d["record"]["status"] == "provisioning"
        assert changes == 1
    else:
        # Declining has to leave the record exactly where it was. Comparing against the
        # status captured before either button was pressed keeps this independent of which
        # state T-3001 happens to start in.
        assert d["record"]["status"] == before["record"]["status"]
        assert changes == len(before["changes"]) == 0
