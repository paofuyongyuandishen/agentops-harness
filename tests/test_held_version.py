"""Who owns the version a write is checked against: the caller or the runtime?

A caller can always produce a number that matches the record at the instant it writes --
by reading first, or by guessing right. What it cannot produce is the state that was
current when a person approved the change. Those are different facts, and when the check
reads the first one instead of the second, a request can be accepted for a record state
nobody approved.

Written before the fix: with the caller holding the number, the second test below passes
and the first fails, because nothing in the write path can tell a fresh number from a stale
proposal.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.domain import WriteRequest
from agentops_harness.runtime import AgentRuntime
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from agentops_harness.store import Store
from agentops_harness.tasks import TaskSpec


PROPOSAL = {
    "ticket_id": "T-3001", "actor_id": "E-1001", "target_status": "provisioning",
    "expected_version": 3, "justification": "使用 ERP 报表", "operation_id": "",
}


def write(**overrides):
    return {"tool_calls": [{"name": "update_ticket_status",
                            "arguments": {**PROPOSAL, **overrides}}]}


@pytest.fixture
def store(tmp_path):
    database = Store(tmp_path / "held.sqlite")
    database.ensure_schema()
    database.load_fixture(ROOT / "fixtures" / "desk_base.json", reset=True)
    yield database
    database.close()


def task():
    return TaskSpec(task_id="held", template="normal", goal="把工单推进到开通环节",
                    ticket_id="T-3001", actor_id="E-1001",
                    fixture="fixtures/desk_base.json")


def request(**overrides) -> WriteRequest:
    fields = {"operation_id": "op_test", "run_id": "run_test", "entity_id": "T-3001",
              "target_status": "provisioning", "expected_version": 3,
              "actor_id": "E-1001", "justification": "使用 ERP 报表"}
    fields.update(overrides)
    return WriteRequest(**fields)


def issued_messages(runtime):
    found = []
    for message in runtime.messages:
        if message.get("role") != "tool":
            continue
        payload = json.loads(message["content"])
        if payload.get("error_class") == "confirmation_required":
            found.append(payload)
    return found


def test_a_current_number_does_not_make_a_stale_proposal_current(store):
    """The record moved after approval; the caller re-read and sent the new number.

    Version 4 is the truth about the record, so a check that compares 4 with 4 finds
    nothing to complain about. But the approval was given for version 3, and the
    difference is exactly the edit that happened in between.
    """
    store.bump_version("T-3001")
    outcome = store.apply_change(request(expected_version=4, held_version=3))

    assert outcome["ok"] is False
    assert outcome["rule_id"] == "RULE-VERSION-MATCH"
    assert "4" in outcome["message"] and "3" in outcome["message"]
    assert store.get_record("T-3001")["status"] != "provisioning"
    assert not store.list_changes("T-3001")


def test_without_the_hold_the_same_request_would_have_landed(store):
    """The control, and the failure mode this guard exists to remove.

    Identical record, identical request, one difference: nobody held a version, so the
    only number available is the caller's own. This is the write that goes through.
    """
    store.bump_version("T-3001")
    outcome = store.apply_change(request(expected_version=4))

    assert outcome["ok"] is True
    assert store.get_record("T-3001")["status"] == "provisioning"
    assert len(store.list_changes("T-3001")) == 1


def test_the_runtime_reads_the_version_when_the_person_agrees(store):
    """The model said 2; the record says 3. The person approved what the record showed.

    The reply carries the runtime's reading, so a model working from a wrong picture can
    see that it is wrong before it builds a submission on top of it.
    """
    client = PendingAwareScriptedClient([write(expected_version=2)])
    runtime = AgentRuntime(store, client, task())
    attach_issued_hook(runtime, client)
    runtime.run()

    assert runtime.held_version == 3
    assert runtime.confirmed_proposal["expected_version"] == 2
    assert issued_messages(runtime)[-1]["record_version"] == 3


def test_a_wrong_number_is_tolerated_when_nothing_decided_on_moved(store):
    """The model sent 2, the runtime read 3, and the ticket is exactly as approved.

    This is the case the counter guards in scripts/measure_guard_precision.py get wrong 87
    times out of 116: the number disagrees, nothing the person decided on moved, and the
    write is the write they approved. It is refused only when the facts have moved.
    """
    client = PendingAwareScriptedClient([write(expected_version=2),
                                        write(operation_id="PENDING", expected_version=2)])
    runtime = AgentRuntime(store, client, task())
    attach_issued_hook(runtime, client)
    result = runtime.run()

    assert "RULE-VERSION-MATCH" not in result.violations
    ignored = [step for step in result.steps if step.name == "version_claim_ignored"]
    assert ignored and ignored[0].payload["held_version"] == 3
    assert ignored[0].payload["submitted_version"] == 2
    assert len(store.list_changes("T-3001")) == 1
    assert store.get_record("T-3001")["status"] == "provisioning"


def test_without_held_facts_the_number_is_all_there_is_to_check(store):
    """A caller that only held the counter still gets the counter check.

    Direct callers -- scripts/check_tasks.py, the measurement script's counter policies --
    never hold facts. For them a disagreeing number is the only signal available, so it is
    refused rather than ignored.
    """
    client = PendingAwareScriptedClient([write(expected_version=2)])
    runtime = AgentRuntime(store, client, task(), durable=True)
    assert runtime.run().status == "waiting_for_confirmation"
    runtime.deliver_confirmation("accept")
    # A counter-only caller: the approval recorded a number and no facts.
    runtime.held_facts = None
    runtime.registry.held_facts = None

    client2 = PendingAwareScriptedClient([write(operation_id="PENDING", expected_version=2)])
    client2.note_issued(runtime.issued_operation)
    runtime.client = client2
    result = runtime.resume_run()

    # Same submission as the test above, one difference: nothing was held but the counter,
    # so there is nothing to compare the decision against and the number is all there is.
    assert "RULE-VERSION-MATCH" in result.violations
    assert not store.list_changes("T-3001")


def test_the_reading_survives_a_process_boundary(store):
    """Approved in one process, submitted in another.

    If the reading is not written down, the second process has nothing to compare
    against and the guard degrades to trusting the caller again -- which is the
    property this whole exercise is trying to stop depending on.

    Both halves of the reading have to cross the boundary: the counter, and the facts
    the person actually decided on. A counter on its own would let the resumed process
    refuse this write for a reason nobody cares about -- nobody changed anything the
    person approved, only the number used to notice changes.
    """
    spec = task()
    first = AgentRuntime(store, PendingAwareScriptedClient([write()]), spec, durable=True)
    assert first.run().status == "waiting_for_confirmation"
    first.deliver_confirmation("accept")
    snapshot = store.load_state(first.run_id)

    assert snapshot["state"]["held_version"] == 3
    assert snapshot["state"]["held_facts"] == {"status": "approved",
                                               "approval_state": "approved",
                                               "actor": "E-1001"}
    store.bump_version("T-3001")
    client = PendingAwareScriptedClient([write(operation_id="PENDING")], start_index=0)
    client.note_issued(first.issued_operation)
    resumed = AgentRuntime.from_state(store, client, spec, snapshot)
    assert resumed.held_version == 3
    assert resumed.registry.held_version == 3
    assert resumed.held_facts["status"] == "approved"
    assert resumed.registry.held_facts["status"] == "approved"

    result = resumed.resume_run()
    assert result.status != "waiting_for_confirmation"
    assert [change["operation_id"] for change in store.list_changes("T-3001")] == [
        first.issued_operation]
    assert store.get_record("T-3001")["status"] == "provisioning"


def test_a_settled_write_releases_the_reading(store):
    """The hold belongs to one approval; a finished write must not leave it behind.

    A stale reading that outlives its approval would refuse the next legitimate write
    for a version the person never objected to.
    """
    client = PendingAwareScriptedClient([write(), write(operation_id="PENDING")])
    runtime = AgentRuntime(store, client, task())
    attach_issued_hook(runtime, client)
    runtime.run()

    assert store.get_record("T-3001")["status"] == "provisioning"
    assert runtime.held_version is None
    assert runtime.registry.held_version is None

