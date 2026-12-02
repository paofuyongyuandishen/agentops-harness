"""Entry point: one command produces per-task rows and a per-group summary."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.run_eval import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
