"""Smoke the web API: start a scripted run, confirm, poll until it settles."""
from __future__ import annotations

import json
import time

import httpx

BASE = "http://127.0.0.1:8848"


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=30)
    print("tasks:", len(c.get("/api/tasks").json()["tasks"]))
    r = c.post("/api/runs", json={"task_id": "T-01", "group": "A", "mode": "scripted"})
    print("start:", r.status_code, r.text[:120])
    run_id = r.json()["run_id"]
    waited_conf = 0
    for _ in range(40):
        d = c.get(f"/api/runs/{run_id}").json()
        pend = d.get("pending") or {}
        if pend.get("kind") == "confirm" and not waited_conf:
            waited_conf = 1
            rr = c.post(f"/api/runs/{run_id}/input", json={"decision": "accept"})
            print("confirm:", rr.status_code, rr.text[:120])
        if d["status"] in ("completed", "failed") and not pend:
            print("final:", json.dumps({k: d[k] for k in ("status", "answer")}, ensure_ascii=False)[:300])
            print("steps:", len(d["steps"]), "grade:", json.dumps(d["grade"], ensure_ascii=False)[:300])
            print("ticket:", (d.get("ticket") or {}).get("status"), "changes:", len(d.get("changes") or []))
            return 0 if d["grade"]["passed"] else 1
        time.sleep(0.5)
    print("TIMEOUT", json.dumps(d, ensure_ascii=False)[:500])
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
