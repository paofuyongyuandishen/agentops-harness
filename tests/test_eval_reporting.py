"""M1: an eval report has to describe the run it actually did.

Three ways the old runner lied without failing:

1. A filter that matched nothing produced zero rows and exit 0. A CI job that mistyped a task
   id went green having evaluated nothing -- the worst kind of green, because it is
   indistinguishable from a passing run.
2. An id that does not exist in the task set was silently dropped, so "M3-01,NOPE" ran one
   task and reported as if that was the plan.
3. The CSV header was taken from the first row's keys. A row that never ran (no scripted
   responses, a domain error) has fewer keys than a graded row, so the report either lost
   columns or raised mid-write -- and either way the summary counted a sample that never
   happened as a sample that failed.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.run_eval import main  # noqa: E402

TASKS = ROOT / "fixtures" / "tasks_kickoff.json"
SCRIPTS = ROOT / "fixtures" / "scripts_kickoff.json"


def test_a_filter_that_matches_no_task_fails_loudly(tmp_path, capsys):
    out = tmp_path / "empty"
    rc = main(["--tasks", str(TASKS), "--only", "T-99", "--client", "scripted",
               "--script", str(SCRIPTS), "--out", str(out)])
    err = capsys.readouterr().err
    assert rc != 0
    assert "T-99" in err
    # Nothing was evaluated, so there is nothing to report. Writing an empty results.csv
    # would let a later report read it as "zero failures".
    assert not (out / "results.csv").exists()


def test_the_ids_that_do_not_exist_are_named(tmp_path, capsys):
    rc = main(["--tasks", str(TASKS), "--only", "T-01,T-88", "--client", "scripted",
               "--script", str(SCRIPTS), "--out", str(tmp_path / "partial")])
    err = capsys.readouterr().err
    assert rc != 0
    assert "T-88" in err
    # The existing id must not be quietly run while the run exits non-zero for a different
    # reason: the message has to say which one was the problem.
    assert "T-01" not in err.split("T-88")[0].replace("T-01,T-88", "")


def test_a_partly_skipped_run_still_writes_a_whole_report(tmp_path):
    script = tmp_path / "only_t01.json"
    every = json.loads(SCRIPTS.read_text(encoding="utf-8"))
    script.write_text(json.dumps({"T-01": every["T-01"]}), encoding="utf-8")

    out = tmp_path / "mixed"
    rc = main(["--tasks", str(TASKS), "--only", "T-01,T-02", "--client", "scripted",
               "--script", str(script), "--out", str(out)])
    assert rc != 0  # T-02 could not run, so this is not a clean run

    with (out / "results.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["task_id"] for r in rows] == ["T-01", "T-02"]
    # The column set is the union, not whatever the first row happened to carry.
    assert {"template", "status", "passed", "reasons"} <= set(rows[0].keys())

    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    group = summary["groups"][0]
    assert group["tasks"] == 2
    assert group["passed"] == 1
    # A sample that never ran is not a failed attempt; the report has to say so, or a
    # pass_rate silently mixes "the agent was wrong" with "the harness never asked".
    assert group["not_run"] == 1
    assert group["ran"] == 1

def test_the_help_text_renders(capsys):
    """`--help` used to raise: argparse keeps the string, then %-formats it.

    One unescaped "60%" in the --repeat description was enough to make the first command a
    new user is likely to try exit with a ValueError instead of printing usage.
    """
    from agentops_harness import run_eval

    with pytest.raises(SystemExit) as exit_info:
        run_eval.main(["--help"])

    assert exit_info.value.code == 0
    printed = capsys.readouterr().out
    assert "--repeat" in printed
    assert "60% task" in printed

