"""Start the trace viewer: python scripts/serve_web.py --port 8848"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agentops_harness.web import serve  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8848)
    ap.add_argument("--allow-public", action="store_true",
                    help="listen on a non-loopback address; the page has no authentication")
    args = ap.parse_args()
    serve(args.host, args.port, allow_public=args.allow_public)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
