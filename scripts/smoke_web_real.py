"""Smoke the web API with the real model. A run may pause several times (ask, then confirm)."""
from __future__ import annotations

import json
import sys
import time

import httpx

BASE = "http://127.0.0.1:8848"
ANSWER = "整理部门知识库的工艺参数文档"


def drive(c, run_id: str, limit: int = 240) -> dict:
    handled = 0
    for _ in range(limit):
        d = c.get(f"/api/runs/{run_id}").json()
        pending = d.get("pending") or {}
        if pending:
            handled += 1
            kind = pending.get("kind")
            if kind == "ask_user":
                question = pending.get("question")
                print(f"[{handled}] asked: {question}")
                body = {"answer": ANSWER}
            else:
                proposal = json.dumps(pending.get("args"), ensure_ascii=False)
                print(f"[{handled}] confirm: {proposal}")
                body = {"decision": "accept"}
            rr = c.post(f"/api/runs/{run_id}/input", json=body)
            print(f"    input -> {rr.status_code} {rr.text[:100]}")
            time.sleep(0.5)
            continue
        if d["status"] in ("completed", "failed"):
            return d
        time.sleep(1.0)
    return c.get(f"/api/runs/{run_id}").json()


def main(task_id: str, group: str = "A") -> int:
    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/api/runs", json={"task_id": task_id, "group": group, "mode": "real"})
    print("start:", r.status_code, r.text[:160])
    if r.status_code != 200:
        return 1
    run_id = r.json()["run_id"]
    d = drive(c, run_id)
    print("status:", d["status"], "| answer:", (d.get("answer") or "")[:260])
    print("steps:", len(d.get("steps") or []), "| ticket:", (d.get("ticket") or {}).get("status"),
          "| changes:", len(d.get("changes") or []))
    print("grade:", json.dumps(d.get("grade") or {}, ensure_ascii=False)[:500])
    return 0 if (d.get("grade") or {}).get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "M3-06",
                           sys.argv[2] if len(sys.argv) > 2 else "A"))
