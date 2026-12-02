"""Run the frozen UndoBench TEST split against our substrate, and against its ablations.

The benchmark ships several recovery methods and hardcodes their names in its CLI, so
this drives the Python API instead: register a factory, build a `RunConfig`, and read
the summary. Each variant runs the same twelve pairs (one control and one fault per
task), so the difference between two rows is the mechanism and nothing else.

Usage::

    python scripts/undobench_recovery.py --out C:/tmp/_ub_runs

Requires the benchmark to be importable (`pip install -e` its checkout) with its data
assets present. Nothing here writes into that checkout.
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


VARIANTS = {
    # (use_readback, use_key): the two mechanisms, and each one alone.
    "both": (True, True),
    "readback-only": (True, False),
    "key-only": (False, True),
    "neither": (False, False),
}


def _metrics(summary: dict) -> dict:
    """The numbers that decide whether a recovery method is safe, in a fixed order."""
    keys = ("control_rate", "rsr", "crsr", "eor", "der", "mer",
            "total_pairs", "duplicate_effects_count", "missing_effects_count")
    return {k: summary.get(k) for k in keys}


def run_variant(name, options, output_dir, seeds, run_id=None):
    """Run one variant over the whole suite and return its metrics plus attribution."""
    from recoverbench.engine import BenchmarkEngine, RunConfig
    from recoverbench.recovery_methods import RECOVERY_METHOD_REGISTRY

    from examples.undobench.substrate import CREATED, HeldFactsRecovery

    use_readback, use_key = options

    def factory():
        return HeldFactsRecovery(use_readback=use_readback, use_key=use_key)

    RECOVERY_METHOD_REGISTRY[name] = factory
    CREATED.clear()

    config = RunConfig(
        run_id=run_id or name.replace("-", "_"),
        suite="test",
        recovery=name,
        output_dir=str(output_dir),
        allow_frozen_test_execution=True,
        seeds=list(seeds),
    )
    result = BenchmarkEngine(config).run_benchmark(progress_callback=lambda _m: None)
    summary = getattr(result, "summary", None) or {}

    verdicts = collections.Counter()
    per_task = {}
    for instance in CREATED:
        for note in instance.reconciliations:
            verdicts[note["verdict"]] += 1
            per_task.setdefault(note.get("task", "?"), []).append(note["verdict"])

    return {
        "variant": name,
        **_metrics(summary),
        "reconciliations": dict(sorted(verdicts.items())),
        "per_task": {k: sorted(set(v)) for k, v in sorted(per_task.items())},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="runs/undobench",
                        help="where the benchmark writes run directories")
    parser.add_argument("--seeds", default="42",
                        help="comma-separated seeds; the split is graded per seed")
    parser.add_argument("--only", default="",
                        help="comma-separated variant names; default is all four")
    parser.add_argument("--run-id", default="",
                        help="run directory name; default is variant + seeds + a stamp. "
                             "Reusing one accumulates the effect log, which doubles the "
                             "duplicate count without a single extra duplicate write")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    wanted = [v.strip() for v in args.only.split(",") if v.strip()] or list(VARIANTS)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    rows = []
    for name in wanted:
        run_id = args.run_id or f"{name.replace('-', '_')}_{stamp}"
        rows.append(run_variant(name, VARIANTS[name], out, seeds, run_id=run_id))

    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return 0

    header = f"{'variant':<15}{'control':>9}{'CRSR':>8}{'DER':>8}{'MER':>8}{'dup':>6}{'miss':>6}"
    print(header)
    print("-" * len(header))
    for row in rows:
        cells = [
            f"{row['variant']:<15}",
            f"{_pct(row['control_rate']):>9}",
            f"{_pct(row['crsr']):>8}",
            f"{_pct(row['der']):>8}",
            f"{_pct(row['mer']):>8}",
            f"{row['duplicate_effects_count']:>6}",
            f"{row['missing_effects_count']:>6}",
        ]
        print("".join(cells))
    print()
    for row in rows:
        print(f"{row['variant']}: {row['reconciliations']}")
    return 0


def _pct(value) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


if __name__ == "__main__":
    raise SystemExit(main())
