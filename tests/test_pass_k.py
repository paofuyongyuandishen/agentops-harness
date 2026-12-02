"""pass^k: a task that passes once in five tries is not passing. 

The report this suite has produced so far says "146/150". That number cannot answer the
question a user of a reliability harness actually has -- "if I hand this thing the same
request tomorrow, does it do the same thing?" -- because every task is run once and a
lucky run and a reliable run look identical in the average.

tau-bench (arXiv 2406.12045 / 2506.07982) calls the stricter statistic pass^k: run the
task k times, and count the task as passed only if all k runs passed. The difference
between pass@1 and pass^k is the unreliability the mean hides.

These tests pin the arithmetic (a hand-built set of attempts that are deliberately flaky,
where the mean stays at 0.778 while pass^3 drops to 0.333) and the reporting (a repeated
scripted run, where the answer must come out the same every time and pass^k must equal
pass^1 -- a check that the new number is computed rather than assumed).
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.eval_stats import pass_hat_k, summarize_repeats  # noqa: E402
from agentops_harness.run_eval import main  # noqa: E402

TASKS = ROOT / "fixtures" / "tasks_kickoff.json"
SCRIPTS = ROOT / "fixtures" / "scripts_kickoff.json"


def test_pass_hat_k_is_all_runs_not_the_average():
    # 4 runs, 3 passed. The average is 0.75; "every run passed" is False.
    assert pass_hat_k([True, True, False, True], k=4) == 0.0
    # A task with only 2 runs cannot claim pass^4 -- a short trial set is not evidence.
    assert pass_hat_k([True, True], k=4) is None
    assert pass_hat_k([True, True, True, True], k=4) == 1.0


def test_pass_hat_k_pools_across_the_set_the_way_tau_bench_defines_it():
    # Three tasks, nine attempts, seven passed: pass^1 = 0.778. Requiring all three runs of
    # each task to pass leaves only the first task, so pass^3 = 1/3 -- the same trials, a much
    # lower number, and the second one is the one that describes a user's next request.
    runs = {
        "T-01": [True, True, True],
        "T-02": [True, False, True],
        "T-03": [True, True, False],
    }
    out = summarize_repeats(runs, repeats=3)
    assert out["pass_at_1"] == round(7 / 9, 3)
    assert out["pass_hat_k"] == round(1 / 3, 3)
    assert out["unstable"] == ["T-02", "T-03"]


def test_the_runner_repeats_and_reports_both_numbers(tmp_path):
    out = tmp_path / "pk"
    rc = main(["--tasks", str(TASKS), "--only", "T-01,T-02", "--client", "scripted",
               "--script", str(SCRIPTS), "--repeat", "3", "--out", str(out)])
    assert rc == 0

    with (out / "results.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    # Every attempt is its own row and says which attempt it was.
    assert len(rows) == 6
    assert sorted({r["rep"] for r in rows}) == ["0", "1", "2"]

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    group = summary["groups"][0]
    assert group["repeats"] == 3
    # Deterministic script, so all three runs pass and pass^3 == 1.0.
    assert group["pass_at_1"] == 1.0
    assert group["pass_hat_k"] == 1.0
    assert group["unstable_tasks"] == []


def test_a_task_that_ran_short_is_not_counted_as_a_failure(tmp_path):
    # Under --repeat 3 a task whose scripted responses are missing produces three rows that
    # each say "never ran". It must not enter pass^3 at all: "we asked three times and it
    # failed three times" and "we never asked" are different findings.
    script = tmp_path / "only_t01.json"
    every = json.loads(SCRIPTS.read_text(encoding="utf-8"))
    script.write_text(json.dumps({"T-01": every["T-01"]}), encoding="utf-8")

    out = tmp_path / "short"
    rc = main(["--tasks", str(TASKS), "--only", "T-01,T-02", "--client", "scripted",
               "--script", str(script), "--repeat", "3", "--out", str(out)])
    assert rc != 0
    group = json.loads((out / "summary.json").read_text(encoding="utf-8"))["groups"][0]
    assert group["not_run"] == 3
    assert group["pass_hat_k"] == 1.0          # judged on T-01 alone, which passed 3 of 3
    assert group["incomplete_tasks"] == ["T-02"]


def test_a_single_run_reports_pass_at_1_and_no_pass_hat_k(tmp_path):
    out = tmp_path / "once"
    rc = main(["--tasks", str(TASKS), "--only", "T-01", "--client", "scripted",
               "--script", str(SCRIPTS), "--out", str(out)])
    assert rc == 0
    group = json.loads((out / "summary.json").read_text(encoding="utf-8"))["groups"][0]
    assert group["repeats"] == 1
    assert group["pass_at_1"] == 1.0
    # With one sample per task, pass^1 is all there is to say. Reporting a pass^2 from
    # a single run would be inventing data.
    assert group["pass_hat_k"] is None

