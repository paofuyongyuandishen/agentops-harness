"""Produce the raw transcripts the M2 report quotes. Each phase is a separate process."""
from __future__ import annotations
import json, os, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts" / "durable_worker.py"


def run(phase, db, group, task, answer=""):
    cmd = [sys.executable, str(WORKER), phase, "--db", str(db), "--task", task,
           "--group", group, "--answer", answer]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
    lines = (p.stdout or "").strip().splitlines()
    return {"phase": phase, "exit": p.returncode,
            "out": json.loads(lines[-1]) if lines else None}


def crash_scenario(group, task):
    db = Path(tempfile.mkdtemp()) / "s.sqlite"
    steps = [run("start", db, group, task), run("confirm", db, group, task, "accept"),
             run("resume", db, group, task)]
    if steps[-1]["exit"] != 0:
        steps.append(run("resume", db, group, task))
    return {"task": task, "group": group, "steps": steps}


def question_scenario():
    db = Path(tempfile.mkdtemp()) / "q.sqlite"
    return {"task": "T-10", "group": "D", "steps": [
        run("start", db, "D", "T-10"),
        run("answer", db, "D", "T-10", "期望开通时间：下周一；使用范围：工艺部 12 人"),
        run("confirm", db, "D", "T-10", "accept")]}


data = {
    "crash_after_commit_D": crash_scenario("D", "T-09"),
    "crash_after_commit_A": crash_scenario("A", "T-09"),
    "crash_before_commit_D": crash_scenario("D", "T-11"),
    "crash_before_commit_A": crash_scenario("A", "T-11"),
    "question_D": question_scenario(),
}
out_dir = ROOT / "runs" / "m2"
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "persistence_transcript.json").write_text(
    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

for key, sc in data.items():
    print("==", key)
    for s in sc["steps"]:
        o = s["out"] or {}
        print("  ", s["phase"], "exit", s["exit"],
              "status", o.get("status"), "pending", o.get("pending"),
              "ticket", o.get("ticket"), "changes", o.get("changes"),
              "states", o.get("states"))
