"""Print every step of a cassette replay, to see what the harness told the model."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from agentops_harness.config import PROJECT_ROOT, load_settings
from agentops_harness.grader import grade
from agentops_harness.run_eval import _replay_script
from agentops_harness.runtime import AgentRuntime
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from agentops_harness.store import Store
from agentops_harness.tasks import load_tasks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--tasks', default=str(PROJECT_ROOT / 'fixtures' / 'tasks_m3.json'))
    ap.add_argument('--task', required=True)
    ap.add_argument('--group', default='A')
    ap.add_argument('--cassette', required=True)
    args = ap.parse_args()

    settings = load_settings()
    task = [t for t in load_tasks(args.tasks) if t.task_id == args.task][0]
    store = Store(settings.database_path)
    store.ensure_schema()
    store.load_fixture(PROJECT_ROOT / task.fixture, reset=True)
    client = PendingAwareScriptedClient(_replay_script(args.cassette))
    runtime = AgentRuntime(store, client, task, group=args.group, budget=settings.budget)
    attach_issued_hook(runtime, client)
    outcome = runtime.run()
    for step in outcome.steps:
        payload = json.dumps(step.payload, ensure_ascii=False)[:230]
        print(f"{step.index:>2} {step.kind:<6} {step.name:<22} {step.state or '':<26}"
              f" err={step.error_class or '-'} {payload}")
    print('\nanswer:', outcome.answer)
    g = grade(store, task, outcome)
    print('passed:', g.passed, '|', g.as_row()['reasons'])
    snap = store.snapshot_state(task.ticket_id)
    print('ticket:', snap)
    store.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
