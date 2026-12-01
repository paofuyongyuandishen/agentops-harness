"""The web layer is a thin shell over the same runtime; prove it with a scripted run."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ["AGENTOPS_WEB_RUNS"] = str(ROOT / "runs" / "_webtest")

from fastapi.testclient import TestClient  # noqa: E402

from agentops.web import PAGE, app  # noqa: E402


def _wait(client, run_id, on_pending=None,limit=60):
    for _ in range(limit):
        d = client.get(f"/api/runs/{run_id}").json()
        pending = d.get("pending") or {}
        if pending and on_pending:
            on_pending(d, pending)
            on_pending = None
        if d["status"] in ("completed", "failed") and not pending:
            return d
        time.sleep(0.2)
    raise AssertionError("run never settled")


def test_scripted_run_completes_through_the_api():
    client = TestClient(app)
    assert len(client.get("/api/tasks").json()["tasks"]) >= 8
    r = client.post("/api/runs", json={"task_id": "T-01", "group": "A", "mode": "scripted"})
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]

    def accept(d, pending):
        assert pending["kind"] == "confirm"
        rr = client.post(f"/api/runs/{run_id}/input", json={"decision": "accept"})
        assert rr.status_code == 200, rr.text

    d = _wait(client, run_id, accept)
    assert d["status"] == "completed", d.get("answer")
    assert d["grade"]["passed"] is True, d["grade"]["reasons"]
    assert d["ticket"]["status"] == "provisioning"
    assert len(d["changes"]) == 1
    # the trace is what the page renders: it must name the write and the issued id
    names = [s["name"] for s in d["steps"] if s["kind"] == "state"]
    assert "operation_issued" in names


def test_input_is_refused_when_nothing_is_pending():
    client = TestClient(app)
    run_id = client.post("/api/runs", json={"task_id": "T-01", "group": "A",
                                            "mode": "scripted"}).json()["run_id"]
    d = _wait(client, run_id, lambda d, p: client.post(
        f"/api/runs/{run_id}/input", json={"decision": "accept"}))
    assert d["status"] == "completed"
    again = client.post(f"/api/runs/{run_id}/input", json={"decision": "accept"})
    assert again.status_code == 409


def test_unknown_task_is_a_404():
    client = TestClient(app)
    assert client.post("/api/runs", json={"task_id": "NOPE", "mode": "scripted"}).status_code == 404
    assert client.get("/api/runs/run_missing").status_code == 404

def _run(client, task_id, group="A"):
    """Start a scripted run and accept whatever confirmation it asks for."""
    run_id = client.post("/api/runs", json={"task_id": task_id, "group": group,
                                            "mode": "scripted"}).json()["run_id"]
    _wait(client, run_id, lambda d, p: client.post(
        f"/api/runs/{run_id}/input", json={"decision": "accept"}))
    return run_id


def test_compare_puts_two_runs_side_by_side():
    """The demo has to switch between two traces; the comparison is computed, not eyeballed."""
    client = TestClient(app)
    a = _run(client, "T-01", "A")
    b = _run(client, "T-01", "B")
    d = client.get(f"/api/compare?a={a}&b={b}").json()
    assert d["same_task"] is True
    left, right = d["runs"]
    assert [x["task_id"] for x in (left, right)] == ["T-01", "T-01"]
    # both got to the same database state through their own recorded steps
    assert left["ticket_status"] == right["ticket_status"] == "provisioning"
    assert left["change_count"] == right["change_count"] == 1
    assert left["passed"] is True and right["passed"] is True
    assert left["claim_verdict"] == "consistent"
    # the fields the demo actually talks about must be present, not guessed by the page
    for key in ("checked_operation", "recovered", "llm_calls", "tool_calls", "tokens", "answer"):
        assert key in left and key in right


def test_compare_flags_runs_of_different_tasks():
    client = TestClient(app)
    a = _run(client, "T-01", "A")
    b = _run(client, "T-02", "A")
    d = client.get(f"/api/compare?a={a}&b={b}").json()
    assert d["same_task"] is False
    assert client.get("/api/compare?a=run_missing&b=" + b).status_code == 404

def test_page_script_keeps_its_escapes():
    """PAGE must stay a raw string.

    Dropping the r prefix turns every \" in the inline script into a bare quote, so the
    page still renders and the browser silently refuses to run it. That failure is
    invisible to an API test, so assert on the escaping itself.
    """
    assert 'value=\\"' in PAGE, "inline script lost its quote escapes; PAGE needs to be a raw string"
    assert r"pick(\u0027" in PAGE, "inline script lost its \\u0027 escapes"
    # the compare button and its endpoint must both be wired into the page
    assert 'id="cmp"' in PAGE and "/api/compare" in PAGE
