"""One process, one phase. A crash is real process death, not an exception handler.

Phases: start -> (suspends on confirmation or question) -> confirm|answer -> resume.
The resumed phase always runs in a brand new interpreter with only the database to go on.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.config import Budget, load_settings        # noqa: E402
from agentops_harness.llm import OpenAICompatClient               # noqa: E402
from agentops_harness.runtime import AgentRuntime, SimulatedCrash  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook  # noqa: E402
from agentops_harness.store import Store                          # noqa: E402
from agentops_harness.tasks import load_tasks                     # noqa: E402


def build_client(scripts: dict, task_id: str, snap: dict | None, group: str = "A",
                 kind: str = "scripted"):
    # A real-model phase has no script to resume into: the new interpreter rebuilds the
    # conversation from the database and asks the model what to do next, which is the whole
    # point of running this side for real.
    if kind == "openai":
        return OpenAICompatClient(load_settings().model)
    done = len([s for s in (snap or {}).get("steps", []) if s.get("kind") == "llm"])
    base = task_id.split(":")[0]
    key = next((k for k in (task_id, base) if k in scripts), None)
    if key is None:
        raise KeyError(f"no script for {task_id} (or {base})")
    client = PendingAwareScriptedClient(scripts[key], start_index=done)
    if snap:
        client.note_issued((snap.get("state") or {}).get("issued_operation"))
    return client


def echo(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["start", "confirm", "answer", "resume"])
    ap.add_argument("--db", required=True)
    ap.add_argument("--task", default="T-09")
    ap.add_argument("--group", default="D")
    ap.add_argument("--run-id", default="run_m2")
    ap.add_argument("--answer", default="")
    ap.add_argument("--tasks", default=str(ROOT / "fixtures" / "tasks_m2.json"))
    ap.add_argument("--scripts", default=str(ROOT / "fixtures" / "scripts_m2.json"))
    ap.add_argument("--client", default="scripted", choices=["scripted", "openai"])
    a = ap.parse_args()

    store = Store(a.db)
    store.ensure_schema()
    task = next(t for t in load_tasks(a.tasks) if t.task_id == a.task)
    scripts = json.loads(Path(a.scripts).read_text(encoding="utf-8"))
    snap = store.load_state(a.run_id)

    try:
        if a.phase == "start":
            store.load_fixture(ROOT / "fixtures" / Path(task.fixture).name, reset=True)
            client = build_client(scripts, f"{a.task}:{a.group}", None, a.group, a.client)
            rt = AgentRuntime(store, client, task, group=a.group, budget=Budget(),
                              run_id=a.run_id, durable=True)
            if isinstance(client, PendingAwareScriptedClient):
                attach_issued_hook(rt, client)
            rt.run()
        else:
            if snap is None:
                echo({"error": "no persisted run"})
                return 3
            client = build_client(scripts, f"{a.task}:{a.group}", snap, a.group, a.client)
            rt = AgentRuntime.from_state(store, client, task, snap)
            if isinstance(client, PendingAwareScriptedClient):
                attach_issued_hook(rt, client)
            if a.phase == "confirm":
                rt.deliver_confirmation(a.answer or "accept")
            elif a.phase == "answer":
                rt.deliver_answer(a.answer)
            rt.resume_run()
    except SimulatedCrash as exc:
        echo({"phase": a.phase, "crashed": True, "detail": str(exc)})
        os._exit(9)

    snap = store.load_state(a.run_id) or {}
    state = store.snapshot_state(task.ticket_id)
    st = snap.get("state") or {}
    echo({
        "phase": a.phase,
        "llm_calls": st.get("llm_calls"),
        "tool_calls": st.get("tool_calls"),
        "write_attempts": st.get("write_attempts"),
        "status": snap.get("status"),
        "answer": snap.get("answer"),
        "pending": (snap.get("pending") or {}).get("kind"),
        "ticket": (state.get("record") or {}).get("status"),
        "changes": len(state.get("changes") or []),
        "states": [s.get("name") for s in (snap.get("steps") or []) if s.get("kind") == "state"],
        # Tool names, not just a count: the point of the recovery mechanism is which round
        # trips it removes, and a count cannot tell check_operation from get_ticket.
        "tool_names": [s.get("name") for s in (snap.get("steps") or []) if s.get("kind") == "tool"],
        "operations": [{"operation_id": r["operation_id"], "status": r["status"]}
                       for r in store.conn.execute(
                           "SELECT operation_id, status FROM operations").fetchall()],
        # The resumed process has nothing but the database: whatever it told the user
        # must have been persisted too, or the phase boundary would hide a lie.
        "claim": st.get("claim"),
        "change_ops": [c.get("operation_id") for c in (state.get("changes") or [])
                       if c.get("operation_id")],
        "known_ops": [r["operation_id"] for r in store.conn.execute(
            "SELECT operation_id FROM operations").fetchall()],
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())