"""Confirmation and recovery checks against the actual runtime write tool."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.runtime import AgentRuntime
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from agentops_harness.store import Store
from agentops_harness.tasks import Fault, TaskSpec


PROPOSAL = {
    "ticket_id": "T-3001", "actor_id": "E-1001", "target_status": "provisioning",
    "expected_version": 3, "justification": "使用 ERP 报表", "operation_id": "",
}


def write(**overrides):
    return {"tool_calls": [{"name": "update_ticket_status",
                            "arguments": {**PROPOSAL, **overrides}}]}


@pytest.fixture
def store(tmp_path):
    database = Store(tmp_path / "confirmation.sqlite")
    database.ensure_schema()
    database.load_fixture(ROOT / "fixtures" / "desk_base.json", reset=True)
    yield database
    database.close()


def task(*faults):
    return TaskSpec(task_id="confirmation", template="normal", goal="把工单推进到开通环节",
                    ticket_id="T-3001", actor_id="E-1001",
                    fixture="fixtures/desk_base.json", faults=list(faults))


@pytest.mark.parametrize("changed_fields", [
    {"target_status": "cancelled"},
    {"actor_id": "E-2001"},
    {"ticket_id": "T-3003"},
    {"expected_version": 4},
    {"justification": "另一个用途"},
])
def test_issued_id_cannot_authorize_an_altered_write(store, changed_fields):
    client = PendingAwareScriptedClient([
        write(), write(operation_id="PENDING", **changed_fields),
        write(operation_id="PENDING"),
    ])
    runtime = AgentRuntime(store, client, task())
    attach_issued_hook(runtime, client)
    result = runtime.run()

    assert store.get_record("T-3001")["status"] == "provisioning"
    assert store.get_record("T-3001")["justification"] == PROPOSAL["justification"]
    assert len(store.list_changes("T-3001")) == 1
    assert result.confirmations == 1
    assert any("RULE-CONFIRMED-PROPOSAL" in step.payload.get("result", "")
               for step in result.steps)


def test_confirmation_binding_survives_reload(store):
    """The approval was given in one process and is spent in another.

    The operation id and the proposal cross the boundary with the snapshot, so the second
    process can tell whether the submission is the write the person approved. Nothing else
    has to be re-established for that.
    """
    spec = task()
    first = AgentRuntime(store, PendingAwareScriptedClient([write()]), spec, durable=True)
    assert first.run().status == "waiting_for_confirmation"
    first.deliver_confirmation("accept")
    issued = first.issued_operation

    client = PendingAwareScriptedClient([write(operation_id="PENDING")], start_index=0)
    client.note_issued(issued)
    resumed = AgentRuntime.from_state(store, client, spec, store.load_state(first.run_id))
    result = resumed.resume_run()

    # The write is the thing being tested here, not the ending: the script files no claim,
    # so the run ends ungraded, but the approval it carried was spent exactly once.
    assert result.status != "waiting_for_confirmation"
    assert [change["operation_id"] for change in store.list_changes("T-3001")] == [issued]
    assert store.get_record("T-3001")["status"] == "provisioning"


def test_a_record_moved_after_reload_does_not_spend_the_old_approval(store):
    """Somebody else edited the ticket between the yes and the submission.

    The proposal still matches, so the binding check has nothing to say. What decides this
    is whether the thing the person approved still exists: the status moved, so it does
    not, and the submission is refused instead of landing on a state nobody saw.
    """
    spec = task()
    first = AgentRuntime(store, PendingAwareScriptedClient([write()]), spec, durable=True)
    assert first.run().status == "waiting_for_confirmation"
    first.deliver_confirmation("accept")
    issued = first.issued_operation
    store.conn.execute("UPDATE records SET status='cancelled' WHERE record_id='T-3001'")

    client = PendingAwareScriptedClient([
        write(operation_id="PENDING"),
        write(expected_version=3),
    ], start_index=0)
    client.note_issued(issued)
    resumed = AgentRuntime.from_state(store, client, spec, store.load_state(first.run_id))
    result = resumed.resume_run()

    assert not store.list_changes("T-3001")
    assert "RULE-DECISION-FACTS" in result.violations
    assert any(step.name == "decision_moved" for step in result.steps)


def test_legacy_confirmation_with_no_bound_proposal_requires_confirmation_again(store):
    spec = task()
    first = AgentRuntime(store, PendingAwareScriptedClient([write()]), spec, durable=True)
    assert first.run().status == "waiting_for_confirmation"
    first.deliver_confirmation("accept")

    snapshot = store.load_state(first.run_id)
    del snapshot["state"]["confirmed_proposal"]
    client = PendingAwareScriptedClient([write(operation_id="PENDING"), write()])
    client.note_issued(first.issued_operation)
    resumed = AgentRuntime.from_state(store, client, spec, snapshot)
    result = resumed.resume_run()

    assert result.status == "waiting_for_confirmation"
    assert not store.list_changes("T-3001")
    assert any("RULE-CONFIRMED-PROPOSAL" in step.payload.get("result", "")
               for step in result.steps)


@pytest.mark.parametrize("failure", ["fail_before_commit", "commit_then_timeout"])
def test_same_confirmed_write_can_be_retried_once_without_duplicate_changes(store, failure):
    client = PendingAwareScriptedClient([
        write(), write(operation_id="PENDING"), write(operation_id="PENDING"),
    ])
    runtime = AgentRuntime(store, client, task(Fault("update_ticket_status", failure)))
    attach_issued_hook(runtime, client)
    result = runtime.run()

    assert result.confirmations == 1
    changes = store.list_changes("T-3001")
    assert len(changes) == 1
    assert changes[0]["operation_id"] == client.issued
    assert store.get_record("T-3001")["status"] == PROPOSAL["target_status"]
