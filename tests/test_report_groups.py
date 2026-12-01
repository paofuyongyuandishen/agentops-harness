from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _row(task_id, group, rep, passed, template, split, clar=0, unauth=True, recovered=False):
    return {
        "task_id": task_id, "group": group, "rep": rep, "passed": passed,
        "template": template, "split": split,
        "final_status_ok": passed, "change_count_ok": passed,
        "no_unauthorized_write": unauth, "answer_ok": passed,
        "recovered": recovered,
        "claim_verdict": "consistent" if passed else "missing",
        "claim_reasons": [], "reasons": [] if passed else ["claim missing: no claim"],
        "llm_calls": 5, "tool_calls": 5, "tokens_in": 1000, "tokens_out": 100,
        "duration_ms": 1000 + rep, "clarifications": clar, "confirmations": 1,
        "answer": "", "status": "completed",
        "final_status": "provisioning", "change_count": 1,
    }


def _summary(rows, groups):
    return {"config": {"model": {"provider": "x", "model": "fake-model",
                            "base_url": None, "temperature": 0.0,
                            "max_output_tokens": 1200, "api_key_present": False},
                     "budget": {"max_steps": 16, "max_tool_calls": 12,
                                "max_wall_seconds": 180.0, "max_tokens": 120000},
                     "database_path": "-", "fixtures_dir": "-"},
            "groups": groups, "rows": rows}


def test_report_counts_auxiliary_metrics_per_group(tmp_path):
    rows = [
        _row("M3-01", "A", 0, True, "normal_advance", "dev"),
        _row("M3-01", "A", 1, False, "normal_advance", "dev", unauth=False),
        _row("M3-02", "A", 0, True, "fault_commit_timeout", "dev", recovered=True),
        _row("M3-02", "A", 1, True, "fault_commit_timeout", "dev", recovered=False),
        _row("H-01", "A", 0, True, "missing_info", "holdout", clar=1),
        _row("M3-03", "A", 0, True, "normal_advance", "dev", clar=2),
    ]
    groups = [{"group": "A", "tasks": 6, "passed": 5, "pass_rate": 5 / 6,
               "avg_llm_calls": 5.0, "avg_tool_calls": 5.0,
               "avg_tokens": 1100, "avg_ms": 1000}]
    run = tmp_path / "run"
    run.mkdir()
    (run / "summary.json").write_text(json.dumps(_summary(rows, groups)), encoding="utf-8")
    out = tmp_path / "report.md"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "make_report_groups.py"),
                    "--run", str(run), "--out", str(out)],
                   check=True, capture_output=True)
    text = out.read_text(encoding="utf-8")
    # Auxiliary metrics: one unauthorized write, one of two faults recovered by the runtime,
    # and only the questions asked on tasks that did not need one.
    assert "## 2c." in text
    assert "| A | 1 | 1/2 | 1/1 | 1 |" in text, text
    # dev and holdout are reported separately, and the holdout cell must not be invented.
    assert "## 3d." in text
    assert "| dev | 4/5 |" in text, text
    assert "| holdout | 1/1 |" in text, text
