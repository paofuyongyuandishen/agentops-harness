"""Build and install the wheel, then run no-key checks outside the checkout."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel-dir", type=Path, help="copy the wheel here after all checks pass")
    args = parser.parse_args()
    env = dict(os.environ)
    for name in ("PYTHONPATH", "PYTHONHOME", "AGENTOPS_HOME"):
        env.pop(name, None)
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")

    with tempfile.TemporaryDirectory(prefix="agentops-wheel-") as directory:
        temp = Path(directory)
        work = temp / "work"
        work.mkdir()
        wheels = temp / "wheels"

        def run(*command):
            subprocess.run(command, cwd=work, env=env, check=True)

        run(sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", wheels, ROOT)
        wheel, = wheels.glob("agentops_harness-*.whl")
        venv.EnvBuilder(with_pip=True).create(temp / "venv")
        bin_dir = temp / "venv" / ("Scripts" if os.name == "nt" else "bin")
        suffix = ".exe" if os.name == "nt" else ""
        python = bin_dir / ("python" + suffix)
        cli = bin_dir / ("agentops-harness" + suffix)
        run(python, "-m", "pip", "install", f"{wheel}[dev]")
        run(python, "-I", "-c",
            "import sys, pathlib, agentops_harness as h; "
            "assert pathlib.Path(h.__file__).is_relative_to(sys.prefix)")
        run(cli, "version")

        for relative in ("fixtures/tasks_m3.json", "fixtures/desk_base.json",
                         "fixtures/cassettes/M3-01.jsonl", "tests/test_external_agent.py"):
            target = work / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        shutil.copytree(ROOT / "examples" / "booking", work / "examples" / "booking",
                        ignore=shutil.ignore_patterns("out", "__pycache__"))

        run(cli, "eval", "--tasks", "fixtures/tasks_m3.json", "--only", "M3-01",
            "--groups", "A", "--client", "replay", "--cassette", "fixtures/cassettes/M3-01.jsonl",
            "--out", "replay")
        rows = json.loads((work / "replay" / "summary.json").read_text(encoding="utf-8"))["rows"]
        if len(rows) != 1 or not rows[0]["passed"]:
            raise RuntimeError(f"Expected a passing recorded trajectory, got {rows}")
        run(python, "-m", "pytest", "-q", "tests/test_external_agent.py", "-k", "http_booking")
        if args.wheel_dir:
            args.wheel_dir.mkdir(parents=True, exist_ok=True)
            print(f"Verified wheel: {shutil.copy2(wheel, args.wheel_dir)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
