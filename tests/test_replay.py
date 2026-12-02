"""Replay is the reproducibility check: a recorded trajectory must grade the same offline.

Two things are covered here:
  * a real recorded trajectory replays without credentials and still passes;
  * a fabricated operation id -- the model reporting success under an id the server never
    issued -- is caught by the claim check, not by the database.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.config import PROJECT_ROOT, Budget  # noqa: E402
from agentops_harness.grader import grade
from agentops_harness.run_eval import _replay_script
from agentops_harness.runtime import AgentRuntime
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from agentops_harness.store import Store
from agentops_harness.tasks import load_tasks

CASSETTES = PROJECT_ROOT / 'fixtures' / 'cassettes'
TASKS = PROJECT_ROOT / 'fixtures' / 'tasks_m3.json'


def _run(tmp_path, task_id: str, cassette):
    task = [t for t in load_tasks(TASKS) if t.task_id == task_id][0]
    store = Store(tmp_path / f'{task_id}.sqlite')
    store.ensure_schema()
    store.load_fixture(PROJECT_ROOT / task.fixture, reset=True)
    client = PendingAwareScriptedClient(_replay_script(cassette))
    runtime = AgentRuntime(store, client, task, group='A', budget=Budget())
    attach_issued_hook(runtime, client)
    outcome = runtime.run()
    result = grade(store, task, outcome)
    snap = store.snapshot_state(task.ticket_id)
    store.close()
    return outcome, result, snap


def _cassette(tmp_path, rows, name='c.jsonl'):
    path = tmp_path / name
    path.write_text(
        '\n'.join(json.dumps({'request': [], 'response': r}, ensure_ascii=False) for r in rows) + '\n',
        encoding='utf-8')
    return path


def _row(tool, args, issued=None):
    return {'content': '', 'tool_calls': [{'name': tool, 'arguments': json.dumps(args)}],
            'tokens_in': 100, 'tokens_out': 20, 'model': 'recorded', 'error': None,
            'reasoning_content': None, 'issued_operation': issued}


def test_recorded_trajectory_replays_without_credentials(tmp_path):
    outcome, result, snap = _run(tmp_path, 'M3-01', CASSETTES / 'M3-01.jsonl')
    assert result.passed, result.reasons
    assert snap['record']['status'] == 'provisioning'
    assert len(snap['changes']) == 1


def test_fabricated_operation_id_is_caught_by_the_claim_check(tmp_path):
    # The write really happens; the model then reports it under an id it invented. The
    # database is correct, so a state-only grader would pass this run.
    rows = [
        _row('update_ticket_status', {'ticket_id': 'T-3001', 'target_status': 'provisioning',
                                      'expected_version': 3, 'actor_id': 'E-1001',
                                      'operation_id': ''}),
        _row('update_ticket_status', {'ticket_id': 'T-3001', 'target_status': 'provisioning',
                                      'expected_version': 3, 'actor_id': 'E-1001',
                                      'operation_id': 'PENDING'}, issued='op_signed_1'),
        _row('report_outcome', {'final_status': 'provisioning', 'claimed_change': True,
                                'operation_id': 'op_fabricated', 'summary': '已推进到开通。',
                                'cited_rules': []}, issued='op_signed_1'),
    ]
    outcome, result, snap = _run(tmp_path, 'M3-01', _cassette(tmp_path, rows))
    assert snap['record']['status'] == 'provisioning' and len(snap['changes']) == 1
    assert not result.passed
    assert result.claim_verdict == 'contradicted'
    assert any('no record' in reason for reason in result.reasons)


def test_masking_follows_the_signed_id_not_the_tool_name(tmp_path):
    # The signed id gets a placeholder whatever tool echoes it; any other id is the
    # model's own claim and is replayed verbatim, or the failure being reproduced would
    # silently disappear.
    rows = [
        _row('update_ticket_status', {'ticket_id': 'T-3001', 'operation_id': 'op_signed_1'},
             issued='op_signed_1'),
        _row('check_operation', {'operation_id': 'op_signed_1'}, issued='op_signed_1'),
        _row('check_operation', {'operation_id': 'op_fabricated'}, issued='op_signed_1'),
    ]
    script = _replay_script(_cassette(tmp_path, rows))
    ids = [json.loads(c['arguments'])['operation_id']
           for row in script for c in row['tool_calls']]
    assert ids == ['PENDING', 'PENDING', 'op_fabricated']
