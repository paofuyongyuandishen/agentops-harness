"""Run the task set against one group and write a report. One command, no notebook."""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

from .config import Budget, load_settings
from .errors import DomainError
from .grader import grade
from .llm import OpenAICompatClient, RecordingClient, ScriptedClient, replay_cassette
from .runtime import AgentRuntime
from .scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from .store import Store
from .tasks import load_tasks

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def build_client(kind: str, settings, cassette: str | None, script: str | None):
    """Real model, recorded cassette, or a scripted replay that can see issued ids."""
    if kind == "scripted":
        if not script:
            raise SystemExit("--script is required with --client scripted")
        return None  # built per task: a script file is keyed by task id
    if cassette and not settings.model.configured:
        return ScriptedClient(replay_cassette(cassette))
    client = OpenAICompatClient(settings.model)
    if cassette:
        return RecordingClient(client, cassette)
    return client


def run_one(task, group: str, client, store: Store, budget: Budget):
    store.load_fixture(PROJECT_ROOT / task.fixture, reset=True)
    runtime = AgentRuntime(store, client, task, group=group, budget=budget)
    if isinstance(client, PendingAwareScriptedClient):
        attach_issued_hook(runtime, client)
    outcome = runtime.run()
    return outcome, grade(store, task, outcome)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AgentOps Harness eval runner")
    ap.add_argument("--tasks", default=str(PROJECT_ROOT / "fixtures" / "tasks_kickoff.json"))
    ap.add_argument("--groups", default="A", help="comma separated, e.g. A,B,C,D,E")
    ap.add_argument("--client", default="scripted", choices=["scripted", "openai"])
    ap.add_argument("--script")
    ap.add_argument("--cassette")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--out", default=str(PROJECT_ROOT / "runs" / "report"))
    ap.add_argument("--only", default=None, help="single task id")
    ap.add_argument("--split", default="all", choices=["all", "dev", "holdout"],
                    help="restrict to the development set or the held-out set")
    args = ap.parse_args(argv)

    settings = load_settings()
    tasks = load_tasks(args.tasks)
    scripts = (json.loads(Path(args.script).read_text(encoding="utf-8"))
               if args.client == "scripted" and args.script else {})
    if args.split != "all":
        tasks = [t for t in tasks if t.split == args.split]
    if args.only:
        tasks = [t for t in tasks if t.task_id == args.only]
    groups = [g.strip().upper() for g in args.groups.split(",") if g.strip()]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []

    for group in groups:
        for task in tasks:
            for rep in range(args.repeat):
                store = Store(settings.database_path)
                store.ensure_schema()
                client = build_client(args.client, settings, args.cassette, args.script)
                if client is None:
                    entry = scripts.get(task.task_id)
                    if entry is None:
                        store.close()
                        rows.append({"task_id": task.task_id, "group": group, "run_id": "-",
                                     "passed": False, "rep": rep,
                                     "reasons": ["no scripted responses for this task"]})
                        continue
                    client = PendingAwareScriptedClient(entry)
                try:
                    outcome, g = run_one(task, group, client, store, settings.budget)
                except DomainError as err:
                    store.close()
                    rows.append({"task_id": task.task_id, "group": group, "run_id": "-",
                                 "passed": False, "reasons": [err.message], "rep": rep})
                    continue
                m = outcome.metrics()
                row = {**g.as_row(), **{k: m[k] for k in ("llm_calls", "tool_calls",
                                                          "tokens_in", "tokens_out",
                                                          "duration_ms", "clarifications",
                                                          "confirmations")}}
                row["rep"] = rep
                row["template"] = task.template
                row["answer"] = (outcome.answer or "")[:200]
                row["status"] = outcome.status
                # What the database actually holds, so a report never has to show a dash
                # where the only interesting number is.
                snap = store.snapshot_state(task.ticket_id)
                row["final_status"] = (snap["ticket"] or {}).get("status")
                row["change_count"] = len(snap["changes"])
                rows.append(row)
                store.close()

    with (out_dir / "results.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["task_id"])
        w.writeheader()
        for row in rows:
            w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                        for k, v in row.items()})

    summary: dict = defaultdict(lambda: {"tasks": 0, "passed": 0, "llm_calls": 0,
                                         "tool_calls": 0, "tokens": 0, "ms": 0})
    for row in rows:
        s = summary[row["group"]]
        s["tasks"] += 1
        s["passed"] += 1 if row["passed"] else 0
        s["llm_calls"] += row.get("llm_calls", 0) or 0
        s["tool_calls"] += row.get("tool_calls", 0) or 0
        s["tokens"] += (row.get("tokens_in", 0) or 0) + (row.get("tokens_out", 0) or 0)
        s["ms"] += row.get("duration_ms", 0) or 0
    table = []
    for group, s in sorted(summary.items()):
        table.append({"group": group, "tasks": s["tasks"], "passed": s["passed"],
                      "pass_rate": round(s["passed"] / s["tasks"], 3) if s["tasks"] else 0,
                      "avg_llm_calls": round(s["llm_calls"] / s["tasks"], 1) if s["tasks"] else 0,
                      "avg_tool_calls": round(s["tool_calls"] / s["tasks"], 1) if s["tasks"] else 0,
                      "avg_tokens": round(s["tokens"] / s["tasks"]) if s["tasks"] else 0,
                      "avg_ms": round(s["ms"] / s["tasks"]) if s["tasks"] else 0})
    (out_dir / "summary.json").write_text(
        json.dumps({"config": settings.describe(), "groups": table, "rows": rows},
                   ensure_ascii=False, indent=2), encoding="utf-8")

    if args.client == "scripted" and len(groups) > 1:
        print("\n警告：脚本化响应在所有组之间是同一份，组间差异按构造必然为零。" \
              "本次输出只证明运行时分流没写错，不能当作策略对照结果；" \
              "对照必须用 --client openai 跑真实模型。", file=sys.stderr)

    print(json.dumps(table, ensure_ascii=False, indent=2))
    failed = [r for r in rows if not r["passed"]]
    if failed:
        print(f"\n{len(failed)} failed case(s):", file=sys.stderr)
        for r in failed[:10]:
            print(f"  {r['group']} {r['task_id']}: {r.get('reasons')}", file=sys.stderr)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())