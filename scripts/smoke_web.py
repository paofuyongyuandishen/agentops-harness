"""Smoke the web API: start a scripted run, confirm, poll until it settles."""
from __future__ import annotations

import json
import time

import httpx

BASE = "http://127.0.0.1:8848"


def _drive(c, task_id, group, decision="accept"):
    run_id = c.post("/api/runs", json={"task_id": task_id, "group": group,
                                       "mode": "scripted"}).json()["run_id"]
    asked = False
    for _ in range(40):
        d = c.get(f"/api/runs/{run_id}").json()
        pend = d.get("pending") or {}
        if pend.get("kind") == "confirm" and not asked:
            asked = True
            c.post(f"/api/runs/{run_id}/input", json={"decision": decision})
        if d["status"] in ("completed", "failed") and not pend:
            return run_id, d
        time.sleep(0.5)
    raise SystemExit("run never settled: " + run_id)


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=30)
    print("tasks:", len(c.get("/api/tasks").json()["tasks"]))
    run_id, d = _drive(c, "T-01", "A")
    print("final:", json.dumps({k: d[k] for k in ("status", "answer")}, ensure_ascii=False)[:300])
    print("steps:", len(d["steps"]), "grade:", json.dumps(d["grade"], ensure_ascii=False)[:300])
    print("record:", (d.get("record") or {}).get("status"), "changes:", len(d.get("changes") or []))
    # the demo needs two runs of the same task side by side; prove the endpoint both ways
    other, _ = _drive(c, "T-01", "B")
    cmp = c.get("/api/compare", params={"a": run_id, "b": other})
    print("compare:", cmp.status_code, json.dumps(cmp.json(), ensure_ascii=False)[:400])
    if cmp.status_code != 200 or not cmp.json().get("same_task"):
        return 3
    left, right = cmp.json()["runs"]
    for x in (left, right):
        print(" ", x["group"], x["record_status"], x["change_count"], x["passed"],
              "checked_operation=", x["checked_operation"], "recovered=", x["recovered"])
    return 0 if d["grade"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
