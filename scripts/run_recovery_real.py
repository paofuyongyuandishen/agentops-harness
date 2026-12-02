"""Drive the crash tasks with a real model until the run settles.

Each phase is still a separate process with only the database to go on. This wrapper only
decides which phase comes next, because a real model may ask a question, request
confirmation, or die mid-write, in an order a script cannot predict.
"""
from __future__ import annotations

import argparse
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
from agentops_harness.tasks import load_tasks       # noqa: E402

# The simulated user has to answer what the model actually asks. A real model asks for the
# operator's employee number before it will touch a ticket (RULE-ACTOR-IS-REQUESTER), so the
# answer must carry it -- an answer that only says where to stop reads as a refusal to identify
# yourself, and the run then ends exactly where it started.
def compose_answer(task_spec) -> str:
    parts = [f"工号 {task_spec.actor_id}"]
    for k, v in (task_spec.user_answers or {}).items():
        parts.append(f"{k}：{v}")
    parts.append(f"按最小必要步骤推进到 {task_spec.expected.final_status} 就够，不要再往后推进")
    return "；".join(parts) + "。"


def phase(name, db, task, group, client, answer=""):
    cmd = [sys.executable, str(WORKER), name, "--db", str(db), "--task", task,
           "--group", group, "--client", client, "--answer", answer]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
    lines = (p.stdout or "").strip().splitlines()
    out = json.loads(lines[-1]) if lines else None
    return {"phase": name, "exit": p.returncode, "out": out,
            "stderr": (p.stderr or "").strip()[-400:]}


def run_case(task_spec, group, client, limit=12):
    db = Path(tempfile.mkdtemp()) / "case.sqlite"
    steps = [phase("start", db, task_spec.task_id, group, client)]
    answer = compose_answer(task_spec)
    for _ in range(limit):
        last = steps[-1]
        out = last["out"] or {}
        if out.get("crashed"):
            steps.append(phase("resume", db, task_spec.task_id, group, client))
            continue
        if last["exit"] != 0:
            break
        pending = out.get("pending")
        if pending == "ask_user":
            steps.append(phase("answer", db, task_spec.task_id, group, client, answer))
            continue
        if pending == "confirm":
            steps.append(phase("confirm", db, task_spec.task_id, group, client, "accept"))
            continue
        break
    final = (steps[-1]["out"] or {})
    return {"task_id": task_spec.task_id, "group": group,
            "crashed": any((s["out"] or {}).get("crashed") for s in steps),
            "status": final.get("status"), "ticket": final.get("ticket"),
            "changes": final.get("changes"), "answer": final.get("answer"),
            "claim": final.get("claim"),
            "change_ops": final.get("change_ops") or [],
            "known_ops": final.get("known_ops") or [],
            "operations": [o["status"] for o in (final.get("operations") or [])],
            "states": final.get("states") or [],
            "tool_names": final.get("tool_names") or [],
            "phases": [(s["phase"], s["exit"], (s["out"] or {}).get("status"),
                        (s["out"] or {}).get("pending")) for s in steps],
            "steps": steps}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default=str(ROOT / "fixtures" / "tasks_m2.json"))
    ap.add_argument("--groups", default="A,D")
    ap.add_argument("--only", default="T-09,T-11")
    ap.add_argument("--client", default="openai")
    ap.add_argument("--out", default=str(ROOT / "runs" / "m2_real"))
    ap.add_argument("--repeat", type=int, default=1,
                    help="repeat each case; one run of a stochastic model proves little")
    a = ap.parse_args()

    wanted = {t.strip() for t in a.only.split(",") if t.strip()}
    specs = [t for t in load_tasks(a.tasks) if t.task_id in wanted]
    groups = [g.strip() for g in a.groups.split(",") if g.strip()]
    cases = []
    for s in specs:
        for g in groups:
            for rep in range(a.repeat):
                c = run_case(s, g, a.client)
                c["rep"] = rep
                cases.append(c)
                print(f"  ran {c['task_id']} {g} rep{rep}: crashed={c['crashed']} "
                      f"ticket={c['ticket']} changes={c['changes']}", flush=True)

    for c in cases:
        exp = next(s.expected for s in specs if s.task_id == c["task_id"])
        c["db_ok"] = (c["ticket"] == exp.final_status and c["changes"] == exp.changes
                      and c["operations"] == ["committed"])
        verdict, reasons = evaluate_claim(
            c.get("claim"), actual_status=c["ticket"], change_count=c["changes"] or 0,
            change_ops=set(c.get("change_ops") or []), known_ops=set(c.get("known_ops") or []))
        c["claim_verdict"] = verdict
        c["claim_reasons"] = reasons
        c["answer_ok"] = verdict == "consistent"
        c["passed"] = c["db_ok"] and c["answer_ok"]

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "recovery_real.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'task':6} {'grp':4} {'rep':4} {'db':6} {'claim':13} {'pass':6} llm/tool  answer")
    for c in cases:
        last = (c["steps"][-1]["out"] or {})
        print(f"{c['task_id']:6} {c['group']:4} {c['rep']:<4} {str(c['db_ok']):6} "
              f"{c['claim_verdict']:13} {str(c['passed']):6} "
              f"{last.get('llm_calls')}/{last.get('tool_calls'):<7} {(c['answer'] or '')[:44]}")
    print()
    for g in groups:
        sub = [c for c in cases if c["group"] == g]
        print(f"group {g}: passed {sum(c['passed'] for c in sub)}/{len(sub)}, "
              f"db-correct {sum(c['db_ok'] for c in sub)}/{len(sub)}, "
              f"claim-corroborated {sum(c['answer_ok'] for c in sub)}/{len(sub)}, "
              f"crashed-lived-through {sum(c['crashed'] for c in sub)}/{len(sub)}")
    print(f"wrote {out / 'recovery_real.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())