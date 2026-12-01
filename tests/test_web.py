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

from agentops.web import app  # noqa: E402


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
