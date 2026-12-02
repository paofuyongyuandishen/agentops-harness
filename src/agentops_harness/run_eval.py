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
from .eval_stats import summarize_repeats
from .grader import grade
from .llm import OpenAICompatClient, RecordingClient, ScriptedClient, replay_cassette
from .runtime import AgentRuntime
from .scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from .store import Store
from .tasks import fixture_bases, fixture_path, load_tasks

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def build_client(kind: str, settings, cassette: str | None, script: str | None):
    """Real model, recorded cassette, or a scripted replay that can see issued ids."""
    if kind == "scripted":
        if not script:
            raise SystemExit("--script is required with --client scripted")
        return None  # built per task: a script file is keyed by task id
    if kind == "replay":
        # A recorded real-model trajectory, played back without credentials.
        if not cassette:
            raise SystemExit("--cassette is required with --client replay")
        return None  # built per task, see _replay_script()
    if cassette and not settings.model.configured:
        return ScriptedClient(replay_cassette(cassette))
    client = OpenAICompatClient(settings.model)
    if cassette:
        return RecordingClient(client, cassette)
    return client


def _replay_script(cassette: str) -> list[dict]:
    """Cassette rows, with the server-issued operation ids masked back to the placeholder.

    Only the operation id that *submits a change* is masked, and only because it is a server
    artifact: the server signed it on the original run and handed it to the model. Replaying
    a literal id would fail the re-issued id check and prove nothing about the model.

    An id the model passes to check_operation is deliberately NOT masked. That id is the
    model's own claim about what it did; masking it would hand the model the right answer.
    M3-16 is exactly that case -- the model invented an id, found no record, and still
    reported success -- and replaying it is what makes that failure reproducible offline.
    """
    rows = replay_cassette(cassette)
    for row in rows:
        issued = row.get("issued_operation") or None
        for call in row.get("tool_calls") or []:
            try:
                args = json.loads(call.get("arguments") or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(args, dict):
                continue
            current = args.get("operation_id")
            if current and current == issued:
                # The model is echoing the id the server signed for it -- whether it is
                # submitting, looking the id up, or reporting it back. That string is a
                # server artifact, not a decision; the replay must let the new process sign.
                args["operation_id"] = "PENDING"
                call["arguments"] = json.dumps(args, ensure_ascii=False)
            # Any other id -- a made-up one, or a read of an id that never existed -- is the
            # model's own claim, and replaying it verbatim is the whole point of replay.
    return rows


def run_one(task, group: str, client, store: Store, budget: Budget,
            tasks_path: str | Path | None = None):
    bases = fixture_bases(tasks_path)
    store.load_fixture(fixture_path(task, *bases, PROJECT_ROOT), reset=True)
    runtime = AgentRuntime(store, client, task, group=group, budget=budget)
    if isinstance(client, (PendingAwareScriptedClient, RecordingClient)):
        # Both the scripted client and the recorder need to know which id the server signed,
        # so a recorded trajectory can later be replayed correctly.
        attach_issued_hook(runtime, client)
    outcome = runtime.run()
    return outcome, grade(store, task, outcome)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AgentOps Harness eval runner")
    ap.add_argument("--tasks", default=str(PROJECT_ROOT / "fixtures" / "tasks_kickoff.json"),
                    help="the task file to run; a task's fixture is looked up beside it "
                         "first, then under AGENTOPS_HOME")
    ap.add_argument("--groups", default="A", help="comma separated, e.g. A,B,C,D,E")
    ap.add_argument("--client", default="scripted", choices=["scripted", "openai", "replay"])
    ap.add_argument("--script")
    ap.add_argument("--cassette")
    ap.add_argument("--repeat", type=int, default=1,
                    help="run every task k times; the report then carries pass^k as well as "
                         # argparse runs %-formatting over help strings, so a bare percent sign
                         # makes `--help` itself crash with "unsupported format character".
                         "the mean, because a task that passes 3 of 5 tries is not a 60%% task")
    ap.add_argument("--out", default=str(PROJECT_ROOT / "runs" / "report"))
    ap.add_argument("--only", default=None,
                    help="one task id, or several separated by commas")
    ap.add_argument("--split", default="all", choices=["all", "dev", "holdout"],
                    help="restrict to the development set or the held-out set")
    ap.add_argument("--model", default=None,
                    help="override AGENTOPS_MODEL for this run; the model actually used is "
                         "recorded in summary.json, so two runs stay distinguishable")
    args = ap.parse_args(argv)

    settings = load_settings()
    if args.model:
        settings.model.model = args.model
    if not Path(args.tasks).exists():
        # In a checkout the default path exists, so this only fires for an installed copy
        # or a typo. Saying which file was wanted -- and how to point it somewhere -- is the
        # difference between a five-second fix and a traceback through the store.
        print(f"找不到任务文件：{args.tasks}。\n"
              "从仓库目录运行，或用 --tasks 指向一个任务文件；"
              "fixture 会先在该文件旁边查找，其次在 AGENTOPS_HOME 下查找。",
              file=sys.stderr)
        return 2
    tasks = load_tasks(args.tasks)
    everything = {t.task_id for t in tasks}
    scripts = (json.loads(Path(args.script).read_text(encoding="utf-8"))
               if args.client == "scripted" and args.script else {})
    if args.split != "all":
        tasks = [t for t in tasks if t.split == args.split]
    if args.only:
        wanted = [t.strip() for t in args.only.split(",") if t.strip()]
        # An id that is not in the file at all is a typo, not a filter. Running the rest and
        # exiting non-zero for "1 failed case" would be true and useless: the caller asked
        # for a set of tasks, and the honest answer is that this set does not exist.
        unknown = [t for t in wanted if t not in everything]
        if unknown:
            print(f"这些任务 id 不在 {args.tasks} 里：{', '.join(unknown)}"
                  f"（该文件共 {len(everything)} 个任务）", file=sys.stderr)
            return 2
        tasks = [t for t in tasks if t.task_id in set(wanted)]
        if not tasks:
            in_split = ", ".join(sorted(everything))
            print(f"--only {', '.join(wanted)} 与 --split {args.split} 取交集之后一个任务都不剩。"
                  f"任务集里有：{in_split}", file=sys.stderr)
            return 2
    groups = [g.strip().upper() for g in args.groups.split(",") if g.strip()]
    # An empty run must not leave a report behind. A results.csv with a header and no rows
    # reads, to every downstream script and to any human skimming, as "zero failures".
    # Better to have written nothing at all and said why.
    if not tasks or not groups:
        print("没有任何任务或组可以跑，本次不算一次运行，不写报告。", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_dir = out_dir / "_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []

    for group in groups:
        for task in tasks:
            for rep in range(args.repeat):
                # One database per run. A shared file means a second eval started while the
                # first is still going will reset the fixture underneath it, and both will
                # report nonsense -- the first time this happened, a tool result recorded
                # "committed" and the same query later said "no such record".
                run_db = db_dir / f"{task.task_id}_{group}_{rep}.sqlite"
                store = Store(run_db)
                store.ensure_schema()
                client = build_client(args.client, settings, args.cassette, args.script)
                if args.client == "replay":
                    client = PendingAwareScriptedClient(_replay_script(args.cassette))
                if client is None:
                    entry = scripts.get(task.task_id)
                    if entry is None:
                        store.close()
                        rows.append({"task_id": task.task_id, "group": group, "run_id": "-",
                                     "passed": False, "rep": rep, "ran": False,
                                     "reasons": ["no scripted responses for this task"]})
                        continue
                    client = PendingAwareScriptedClient(entry)
                try:
                    outcome, g = run_one(task, group, client, store, settings.budget,
                                     tasks_path=args.tasks)
                except DomainError as err:
                    store.close()
                    rows.append({"task_id": task.task_id, "group": group, "run_id": "-",
                                 "passed": False, "ran": False, "reasons": [err.message],
                                 "rep": rep})
                    continue
                m = outcome.metrics()
                row = {**g.as_row(), **{k: m[k] for k in ("llm_calls", "tool_calls",
                                                          "tokens_in", "tokens_out",
                                                          "duration_ms", "clarifications",
                                                          "confirmations", "truncated_calls")}}
                row["rep"] = rep
                row["ran"] = True
                row["template"] = task.template
                row["split"] = task.split
                row["answer"] = (outcome.answer or "")[:200]
                row["status"] = outcome.status
                # What the database actually holds, so a report never has to show a dash
                # where the only interesting number is.
                snap = store.snapshot_state(task.ticket_id)
                row["final_status"] = (snap["record"] or {}).get("status")
                row["change_count"] = len(snap["changes"])
                rows.append(row)
                store.close()

    # The column set is the union over every row, in first-seen order. Taking it from
    # rows[0] meant that whichever sample happened to come first decided the schema: a run
    # whose first sample never started wrote a report with no status column at all, and a
    # reader had no way to tell a skipped sample from a passing one.
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    with (out_dir / "results.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, restval="")
        w.writeheader()
        for row in rows:
            w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                        for k, v in row.items()})

    summary: dict = defaultdict(lambda: {"tasks": 0, "ran": 0, "not_run": 0, "passed": 0,
                                         "llm_calls": 0, "tool_calls": 0, "tokens": 0, "ms": 0})
    # Per task, the outcome of each attempt in attempt order. The mean over attempts is already
    # in "passed"; pass^k needs the sequence, because "3 of 5" and "3 of 3" are the same average
    # and a completely different thing to hand a user.
    attempts: dict = defaultdict(lambda: defaultdict(list))
    for row in rows:
        s = summary[row["group"]]
        # Touching the list first registers the task even when no attempt ran. A task that was
        # asked for and never executed must show up as unjudged in pass^k, not vanish from it:
        # a headline computed over three of five tasks is the same lie as an empty report.
        seq = attempts[row["group"]][row["task_id"]]
        if row.get("ran", True):
            seq.append(bool(row["passed"]))
        s["tasks"] += 1
        # A sample that never ran is not a failed attempt. Counting it as one drags the pass
        # rate down for a reason the agent had no part in; dropping it altogether overstates
        # the coverage. Both numbers are reported, and the rate uses the honest denominator.
        if row.get("ran", True):
            s["ran"] += 1
        else:
            s["not_run"] += 1
        s["passed"] += 1 if row["passed"] else 0
        s["llm_calls"] += row.get("llm_calls", 0) or 0
        s["tool_calls"] += row.get("tool_calls", 0) or 0
        s["tokens"] += (row.get("tokens_in", 0) or 0) + (row.get("tokens_out", 0) or 0)
        s["ms"] += row.get("duration_ms", 0) or 0
    table = []
    for group, s in sorted(summary.items()):
        ran = s["ran"]
        repeats = summarize_repeats(dict(attempts.get(group, {})), args.repeat)
        table.append({"group": group, "tasks": s["tasks"], "ran": ran,
                      "not_run": s["not_run"], "passed": s["passed"],
                      "pass_rate": round(s["passed"] / ran, 3) if ran else 0,
                      "repeats": args.repeat,
                      "pass_at_1": repeats["pass_at_1"],
                      "pass_hat_k": repeats["pass_hat_k"],
                      "unstable_tasks": repeats["unstable"],
                      "incomplete_tasks": repeats["incomplete"],
                      "avg_llm_calls": round(s["llm_calls"] / ran, 1) if ran else 0,
                      "avg_tool_calls": round(s["tool_calls"] / ran, 1) if ran else 0,
                      "avg_tokens": round(s["tokens"] / ran) if ran else 0,
                      "avg_ms": round(s["ms"] / ran) if ran else 0})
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