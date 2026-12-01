"""Drive an existing run to completion: answer questions, accept confirmations."""
from __future__ import annotations

import json
import sys
import time

import httpx

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from smoke_web_real import drive  # noqa: E402


def main(run_id: str) -> int:
    c = httpx.Client(base_url="http://127.0.0.1:8848", timeout=30)
    d = drive(c, run_id)
    print("status:", d["status"], "| answer:", (d.get("answer") or "")[:260])
    print("ticket:", (d.get("ticket") or {}).get("status"), "| changes:", len(d.get("changes") or []))
    print("grade:", json.dumps(d.get("grade") or {}, ensure_ascii=False)[:400])
    return 0 if (d.get("grade") or {}).get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
