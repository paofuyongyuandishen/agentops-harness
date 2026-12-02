"""Inspect one real-model run: every message, tool call and grade reason."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from agentops_harness.config import load_settings  # noqa: E402
from agentops_harness.grader import grade  # noqa: E402
from agentops_harness.llm import OpenAICompatClient  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--task', required=True)
    ap.add_argument('--group', default='A')
    ap.add_argument('--tasks', default=str(ROOT / 'fixtures' / 'tasks_kickoff.json'))
    ap.add_argument('--db', default=str(ROOT / 'runs' / 'probe.sqlite'))
    a = ap.parse_args()

    settings = load_settings()
    tasks = {t.task_id: t for t in load_tasks(a.tasks)}
    task = tasks[a.task]
    store = Store(Path(a.db))
    store.ensure_schema()
    store.load_fixture(ROOT / task.fixture, reset=True)
    client = OpenAICompatClient(settings.model)
    runtime = AgentRuntime(store, client, task, group=a.group, budget=settings.budget)
    outcome = runtime.run()
    g = grade(store, task, outcome)

    print('=== TASK', task.task_id, '| group', a.group, '===')
    print('goal:', task.goal)
    print('ticket:', task.ticket_id, 'actor:', task.actor_id)
    print()
    for step in outcome.steps:
        print(f'[{step.index}] {step.kind} {step.name or ""} state={step.state} err={step.error_class}')
        body = json.dumps(step.payload, ensure_ascii=False, default=str)
        print('    ' + (body[:700] + (' ...' if len(body) > 700 else '')))
    print()
    print('=== FINAL ANSWER ===')
    print(outcome.answer)
    print()
    print('=== GRADE passed=%s ===' % g.passed)
    for r in g.reasons:
        print('  -', r)
    print()
    print('=== DB ===')
    print(json.dumps(store.snapshot_state(task.ticket_id), ensure_ascii=False))
    print('changes:', json.dumps(store.list_changes(task.ticket_id), ensure_ascii=False, default=str))
    store.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
