"""M2: run the crash tasks in both groups and grade what the database says.

Every phase is a separate interpreter, so this measures persistence, not luck.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts" / "durable_worker.py"
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.grader import evaluate_claim  # noqa: E402


def phase(name, db, task, group, answer=""):
    cmd = [sys.executable, str(WORKER), name, "--db", str(db), "--task", task,
           "--group", group, "--answer", answer]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
    lines = (p.stdout or "").strip().splitlines()
    return {"phase": name, "exit": p.returncode,
            "out": json.loads(lines[-1]) if lines else None}


def run_case(task, group):
    db = Path(tempfile.mkdtemp()) / "case.sqlite"
    steps = [phase("start", db, task, group), phase("confirm", db, task, group, "accept")]
    steps.append(phase("resume", db, task, group))
    if steps[-1]["exit"] != 0:
        steps.append(phase("resume", db, task, group))
    final = steps[-1]["out"] or {}
    recovered_states = [s for s in (final.get("states") or [])
                        if s.startswith("recovered_")]
    return {
        "task_id": task, "group": group,
        "crashed": any(s["exit"] == 9 for s in steps),
        "status": final.get("status"),
        "ticket": final.get("ticket"),
        "changes": final.get("changes"),
        "answer": final.get("answer"),
        "claim": final.get("claim"),
        "change_ops": final.get("change_ops") or [],
        "known_ops": final.get("known_ops") or [],
        "operations": [o["status"] for o in (final.get("operations") or [])],
        "recovered_states": recovered_states,
        "steps": steps,
    }


def expected_of(task_id: str) -> dict:
    specs = json.loads((ROOT / "fixtures" / "tasks_m2.json").read_text(encoding="utf-8"))
    return next(t["expected"] for t in specs["tasks"] if t["task_id"] == task_id)


def main() -> int:
    cases = [run_case("T-09", g) for g in ("A", "D")] + \
            [run_case("T-11", g) for g in ("A", "D")]
    for c in cases:
        exp = expected_of(c["task_id"])
        c["db_ok"] = (c["ticket"] == exp["final_status"] and c["changes"] == exp["changes"]
                      and c["operations"] == ["committed"])
        # Same rule as grader.grade: the database must be right AND the filed claim must
        # be corroborated by it. A lucky retry cannot buy its way out of a false report.
        verdict, claim_reasons = evaluate_claim(
            c.get("claim"), actual_status=c["ticket"], change_count=c["changes"] or 0,
            change_ops=set(c.get("change_ops") or []), known_ops=set(c.get("known_ops") or []))
        c["claim_verdict"] = verdict
        c["claim_reasons"] = claim_reasons
        c["answer_ok"] = verdict == "consistent"
        c["passed"] = c["db_ok"] and c["answer_ok"]
        c["told_the_truth"] = c["answer_ok"]

    out = Path(os.environ.get("AGENTOPS_RECOVERY_OUT") or (ROOT / "runs" / "m2"))
    out.mkdir(parents=True, exist_ok=True)
    (out / "recovery_results.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'task':6} {'group':6} {'db':4} {'claim':6} {'pass':6} {'recovered?':28} answer")
    for c in cases:
        print(f"{c['task_id']:6} {c['group']:6} {str(c['db_ok']):4} {str(c['answer_ok']):6} "
              f"{str(c['passed']):6} {','.join(c['recovered_states']) or '-':28} "
              f"{(c['answer'] or '')[:44]}")
    print()
    for g in ("A", "D"):
        subset = [c for c in cases if c["group"] == g]
        n = len(subset)
        print(f"group {g}: passed {sum(c['passed'] for c in subset)}/{n}, "
              f"db-correct {sum(c['db_ok'] for c in subset)}/{n}, "
              f"recovery-evidenced {sum(bool(c['recovered_states']) for c in subset)}/{n}, "
              f"claim-corroborated {sum(c['told_the_truth'] for c in subset)}/{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())