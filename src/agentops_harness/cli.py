"""The console entry point for an installed copy.

    agentops-harness eval --tasks tasks.json --groups A --client scripted --script s.json
    agentops-harness serve --port 8848
    agentops-harness version

Only what an installed copy can do without knowing this repository: paths are all passed
in. The scripts under `scripts/` stay, because they also know where the repository's own
fixtures are and how to build the reports checked into `docs/`.
"""
from __future__ import annotations

import argparse
import sys


def _serve(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="agentops-harness serve")
    # Loopback by default. The page shows whole traces, tool arguments and state, so it is
    # a debugging tool for one machine, not something to put on an interface.
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8848)
    args = ap.parse_args(argv)
    from .web import serve

    serve(args.host, args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="agentops-harness")
    ap.add_argument("command", choices=("eval", "serve", "version"))
    known, rest = ap.parse_known_args(argv)
    if known.command == "version":
        from . import __version__

        print(__version__)
        return 0
    if known.command == "eval":
        from .run_eval import main as run_eval_main

        return run_eval_main(rest)
    return _serve(rest)


if __name__ == "__main__":
    raise SystemExit(main())
