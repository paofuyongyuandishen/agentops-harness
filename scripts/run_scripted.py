"""Entry point: run the kickoff set with scripted responses. Works without a model key."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.scripted_runner import run_scripted_set  # noqa: E402


def main() -> int:
    rows = run_scripted_set(
        ROOT / "fixtures" / "tasks_kickoff.json",
        ROOT / "fixtures" / "scripts_kickoff.json",
        out_dir=ROOT / "runs" / "m1",
    )
    bad = 0
    for row in rows:
        mark = "PASS" if row["passed"] else "FAIL"
        if not row["passed"]:
            bad += 1
        print(f"{row['task_id']:<6} {row['template']:<22} {mark}  {row['reasons']}")
    print(f"\n{len(rows) - bad}/{len(rows)} passed")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
