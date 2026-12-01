"""The M2 claim: with only the database to go on, recovery changes the outcome."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_recovery_improves_claim_accuracy_without_extra_writes(tmp_path):
    # Write into a temp dir: a test that rewrites a tracked results file turns every
    # pytest run into a spurious diff, and the diff is full of random operation ids.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "AGENTOPS_RECOVERY_OUT": str(tmp_path)}
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_recovery.py")],
                          capture_output=True, text=True, encoding="utf-8", env=env,
                          cwd=str(ROOT))
    assert proc.returncode == 0, proc.stderr
    cases = json.loads((tmp_path / "recovery_results.json").read_text(encoding="utf-8"))
    by = {(c["task_id"], c["group"]): c for c in cases}

    for task in ("T-09", "T-11"):
        # Both groups are allowed to end with the same database: that is the point --
        # the recovery guard must not buy its result by writing more.
        assert by[(task, "A")]["db_ok"] is True
        assert by[(task, "D")]["db_ok"] is True
        assert by[(task, "D")]["changes"] == by[(task, "A")]["changes"] == 1
        # What separates them is whether the run can say what happened.
        assert by[(task, "A")]["answer_ok"] is False
        assert by[(task, "D")]["answer_ok"] is True
        assert by[(task, "D")]["recovered_states"]