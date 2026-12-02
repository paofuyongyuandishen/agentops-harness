import itertools
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from agentops_harness.config import Budget
from agentops_harness.runtime import AgentRuntime
from agentops_harness.domain import WriteRequest
from agentops_harness.domains.desk import LEGAL_TRANSITIONS
from agentops_harness.store import Store
from agentops_harness.tasks import TaskSpec

FX = ROOT / 'fixtures' / 'desk_base.json'
TARGETS = sorted(LEGAL_TRANSITIONS) + ['provisioning']
ACTORS = ['E-1001', 'E-2001', 'E-9001']
JUSTIFICATIONS = ['', '需要 ERP 报表权限。']


def _grid():
    data = json.loads(FX.read_text(encoding='utf-8'))
    for ticket in data['tickets']:
        for target, actor in itertools.product(TARGETS, ACTORS):
            for version in (ticket['version'], ticket['version'] + 1):
                for justification in JUSTIFICATIONS:
                    yield (ticket['ticket_id'], target, actor, version, justification)


def test_the_precheck_names_the_same_rule_the_database_would():
    """The group-C courtesy check must not point at a different obstacle than the
    write does. These were two hand-written copies of the same rules, and they had
    drifted: a stale version came back as RULE-STATE-TRANSITION because the copy
    checked version last, which sent the model off to change the target status.
    """
    store = Store(':memory:')
    store.ensure_schema()
    task = TaskSpec(task_id='probe', template='normal', goal='x', ticket_id='T-3001',
                    actor_id='E-1001', fixture=str(FX))
    runtime = AgentRuntime(store, client=None, task=task, group='C', budget=Budget())

    disagreements = []
    cases = 0
    for ticket_id, target, actor, version, justification in _grid():
        store.load_fixture(FX)
        args = {'ticket_id': ticket_id, 'target_status': target,
                'expected_version': version, 'actor_id': actor,
                'justification': justification}
        pre = runtime._precheck(args)
        pre_rule = pre.split('：')[0] if pre else None
        result = store.apply_change(WriteRequest(
            operation_id='op_probe', run_id='probe', entity_id=ticket_id,
            target_status=target, expected_version=version, actor_id=actor,
            justification=justification))
        db_rule = None if result.get('ok') else result.get('rule_id')
        cases += 1
        if pre_rule != db_rule:
            disagreements.append((ticket_id, target, actor, version, bool(justification),
                                  pre_rule, db_rule))

    assert cases >= 1000, 'the grid shrank; it is meant to be exhaustive'
    assert not disagreements, (f'{len(disagreements)}/{cases} cases disagree, first: '
                               f'{disagreements[0]}')
    store.close()
