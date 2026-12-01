"""M2: the run must survive process death. Every phase here is a separate interpreter."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts" / "durable_worker.py"
PY = sys.executable


def phase(name: str, db: Path, task: str = "T-09", group: str = "D",
          answer: str = "") -> subprocess.CompletedProcess:
    cmd = [PY, str(WORKER), name, "--db", str(db), "--task", task,
           "--group", group, "--answer", answer]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          env=env, cwd=str(ROOT))


def payload(proc: subprocess.CompletedProcess) -> dict:
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_confirmation_survives_process_death_and_recovery_finds_the_commit(tmp_path):
    db = tmp_path / "m2.sqlite"
    first = phase("start", db)
    assert first.returncode == 0, first.stderr
    assert payload(first)["status"] == "waiting_for_confirmation"

    second = phase("confirm", db, answer="accept")
    assert second.returncode == 9, second.stdout + second.stderr
    assert payload(second)["crashed"] is True

    third = phase("resume", db)
    assert third.returncode == 0, third.stderr
    out = payload(third)
    assert out["ticket"] == "provisioning"
    assert out["changes"] == 1
    assert out["states"].count("recovered_after_resume") == 1
    assert [o["status"] for o in out["operations"]] == ["committed"]


def test_without_recovery_the_run_reports_unknown_and_still_writes_once(tmp_path):
    db = tmp_path / "m2a.sqlite"
    assert phase("start", db, group="A").returncode == 0
    assert phase("confirm", db, group="A").returncode == 9
    out = payload(phase("resume", db, group="A"))
    assert out["changes"] == 1
    assert out["states"].count("unresolved_call") == 1
    assert out["states"].count("recovered_after_resume") == 0


def test_question_survives_restart_and_the_answer_continues_the_same_run(tmp_path):
    db = tmp_path / "m2q.sqlite"
    first = phase("start", db, task="T-10")
    assert first.returncode == 0, first.stderr
    out1 = payload(first)
    assert out1["status"] == "waiting_for_input"
    assert out1["pending"] == "ask_user"

    second = phase("answer", db, task="T-10", answer="期望开通时间：下周一；使用范围：工艺部 12 人")
    out2 = payload(second)
    # The answer arrived, the model proposed the change, and the run suspends again
    # for the human confirmation -- a second suspension, also across process death.
    assert out2["status"] == "waiting_for_confirmation"
    assert out2["pending"] == "confirm"
    assert out2["changes"] == 0
    assert out2["states"].count("waiting_for_input") == 1
    assert out2["states"].count("input_received") == 1

    third = phase("confirm", db, task="T-10", answer="accept")
    out3 = payload(third)
    assert third.returncode == 0, third.stderr
    assert out3["status"] == "completed"
    assert out3["ticket"] == "provisioning"
    assert out3["changes"] == 1
    assert out3["states"].count("waiting_for_input") == 1
    assert out3["states"].count("input_received") == 1
    assert [o["status"] for o in out3["operations"]] == ["committed"]


def test_crash_before_commit_recovery_retries_with_the_same_id(tmp_path):
    db = tmp_path / "m2b.sqlite"
    assert phase("start", db, task="T-11").returncode == 0
    crashed = phase("confirm", db, task="T-11", answer="accept")
    assert crashed.returncode == 9, crashed.stdout + crashed.stderr
    assert payload(crashed)["crashed"] is True

    out = payload(phase("resume", db, task="T-11"))
    assert out["ticket"] == "provisioning"
    assert out["changes"] == 1
    # Recovery had to *prove* nothing was committed before replaying the operation id.
    assert out["states"].count("recovered_operation_absent") == 1
    assert [o["status"] for o in out["operations"]] == ["committed"]
