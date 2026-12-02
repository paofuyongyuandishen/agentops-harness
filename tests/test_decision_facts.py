"""What a person approved, and what a counter cannot tell you about it.

A version number answers "did the row move". It cannot answer "did what I agreed to
change", because a writer that never bumps the counter moves the record invisibly, and a
writer that bumps it after touching nothing decidable makes the person approve the same
thing twice. scripts/measure_guard_precision.py puts numbers on both failures: nine
silent forwards land under every counter-based guard it compares, and the counter guards
also refuse 116 transitions that were exactly what the person approved.

These tests pin the replacement: the runtime reads the decision facts when the person
says yes and compares them one by one at submit time.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.domain import WriteRequest  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import TaskSpec  # noqa: E402

PROPOSAL = {
    "ticket_id": "T-3001", "actor_id": "E-1001", "target_status": "provisioning",
    "expected_version": 3, "justification": "使用 ERP 报表", "operation_id": "",
}


def write(**overrides):
    return {"tool_calls": [{"name": "update_ticket_status",
                            "arguments": {**PROPOSAL, **overrides}}]}


@pytest.fixture
def store(tmp_path):
    database = Store(tmp_path / "facts.sqlite")
    database.ensure_schema()
    database.load_fixture(ROOT / "fixtures" / "desk_base.json", reset=True)
    yield database
    database.close()


@pytest.fixture
def claims(tmp_path):
    database = Store(tmp_path / "facts_expense.sqlite", slug="expense")
    database.ensure_schema()
    database.load_fixture(ROOT / "fixtures" / "expense_base.json", reset=True)
    yield database
    database.close()


def task():
    return TaskSpec(task_id="facts", template="normal", goal="把工单推进到开通环节",
                    ticket_id="T-3001", actor_id="E-1001",
                    fixture="fixtures/desk_base.json")


def request(store, entity: str, target: str, **overrides) -> WriteRequest:
    record = store.get_record(entity)
    fields = {"operation_id": "op_facts", "run_id": "run_facts", "entity_id": entity,
              "target_status": target, "expected_version": int(record["version"]),
              "actor_id": str(record.get(store.domain.actor_field) or ""),
              "justification": "使用 ERP 报表",
              "held_version": int(record["version"]),
              "held_facts": store.domain.decision_facts(record)}
    fields.update(overrides)
    return WriteRequest(**fields)


def move_status(store, entity: str, status: str) -> None:
    """The dangerous edit: the record moves and the counter does not."""
    store.conn.execute("UPDATE records SET status=? WHERE record_id=?", (status, entity))


def mutate(store, entity: str, **fields) -> None:
    """Change a business field in place, again leaving the counter alone."""
    record = store.get_record(entity)
    payload = {key: record[key] for key in store.domain.decision_fields}
    payload.update(fields)
    store.conn.execute("UPDATE records SET data_json=? WHERE record_id=?",
                       (json.dumps(payload, ensure_ascii=False), entity))


def test_a_record_that_moves_without_a_counter_bump_is_still_refused(store):
    """silent_forward: status moves, version does not, so every counter guard passes.

    This is the write the version check cannot see, and it is not hypothetical: the
    measurement script lands nine of them per world under model-stale, model-fresh,
    runtime-held and epoch alike.
    """
    held = store.domain.decision_facts(store.get_record("T-3001"))
    move_status(store, "T-3001", "cancelled")

    outcome = store.apply_change(request(store, "T-3001", "provisioning",
                                          held_facts=held, held_version=3, expected_version=3))

    assert outcome["ok"] is False
    assert outcome["rule_id"] == "RULE-DECISION-FACTS"
    assert "状态" in outcome["message"]
    assert not store.list_changes("T-3001")


def test_without_the_facts_a_quiet_edit_would_have_landed(claims):
    """The control: nothing in the counter moves when a business field is rewritten.

    Same claim, same request, one difference -- nobody held the facts, so the only thing
    the write path can compare is a version number that never changed. This is the write
    the old guard let through.
    """
    record = claims.get_record("C-4001")
    mutate(claims, "C-4001", amount=int(record["amount"]) + 100)

    outcome = claims.apply_change(request(claims, "C-4001", "submitted",
                                          actor_id=str(record["claimant_id"]),
                                          justification="差旅报销",
                                          held_facts=None))

    assert outcome["ok"] is True
    assert len(claims.list_changes("C-4001")) == 1


def test_a_field_the_rules_read_is_part_of_what_the_person_approved(claims):
    """An expense claim is its amount. Editing the number changes the decision.

    RULE-RECEIPT-REQUIRED and the approval ceiling both read amount and receipt_no, so
    the domain names them as decision fields; a status-only guard would let this through.
    """
    record = claims.get_record("C-4001")
    held = claims.domain.decision_facts(record)
    assert held["amount"] == record["amount"]

    mutate(claims, "C-4001", amount=999999)
    outcome = claims.apply_change(request(claims, "C-4001", "submitted",
                                          actor_id=str(record["claimant_id"]),
                                          justification="差旅报销",
                                          held_facts=held))

    assert outcome["ok"] is False
    assert outcome["rule_id"] == "RULE-DECISION-FACTS"
    assert str(record["amount"]) in outcome["message"]
    assert "999999" in outcome["message"]
    assert not claims.list_changes("C-4001")


def test_a_bump_that_changes_nothing_decidable_does_not_ask_again(store):
    """The false alarm the counter guards pay for: 116 of them in the measurement.

    Somebody edited a field no rule reads. The status the person approved is still the
    status on the row, so the write is the write they approved -- refusing it makes them
    approve their own decision a second time for no reason.
    """
    held = store.domain.decision_facts(store.get_record("T-3001"))
    bumped = store.bump_version("T-3001")

    outcome = store.apply_change(request(store, "T-3001", "provisioning",
                                          held_facts=held, held_version=3, expected_version=3))

    assert bumped == 4
    assert outcome["ok"] is True
    assert store.get_record("T-3001")["status"] == "provisioning"
    assert len(store.list_changes("T-3001")) == 1


def test_the_facts_are_read_when_the_person_agrees_not_from_the_request(store):
    """The model cannot supply the facts it is checked against.

    The runtime writes them down at the moment of the yes, next to the operation id, so
    a later process compares against that reading rather than against anything the
    caller says now.
    """
    runtime = AgentRuntime(store, PendingAwareScriptedClient([write()]), task(), durable=True)
    assert runtime.run().status == "waiting_for_confirmation"
    runtime.deliver_confirmation("accept")

    state = store.load_state(runtime.run_id)["state"]
    assert state["held_facts"] == {"status": "approved", "approval_state": "approved",
                                    "actor": "E-1001"}


def test_a_silent_forward_between_approval_and_submit_never_reaches_the_world(store):
    """Approved in one process, moved underneath it, submitted in another.

    The submitted number still matches the reading, so the version guard has nothing to
    say. The facts are what catches it.
    """
    spec = task()
    first = AgentRuntime(store, PendingAwareScriptedClient([write()]), spec, durable=True)
    assert first.run().status == "waiting_for_confirmation"
    first.deliver_confirmation("accept")
    move_status(store, "T-3001", "cancelled")

    client = PendingAwareScriptedClient([write(operation_id="PENDING")], start_index=0)
    client.note_issued(first.issued_operation)
    resumed = AgentRuntime.from_state(store, client, spec, store.load_state(first.run_id))
    assert resumed.held_facts["status"] == "approved"
    assert resumed.registry.held_facts["status"] == "approved"

    result = resumed.resume_run()

    assert "RULE-DECISION-FACTS" in result.violations
    moved = [step for step in result.steps if step.name == "decision_moved"]
    assert moved and moved[0].payload["drifted"]["status"] == ["approved", "cancelled"]
    assert not store.list_changes("T-3001")
    assert store.get_record("T-3001")["status"] == "cancelled"


def test_a_settled_write_releases_the_facts(store):
    """The reading belongs to one approval; a finished write must not leave it behind."""
    client = PendingAwareScriptedClient([write(), write(operation_id="PENDING")])
    runtime = AgentRuntime(store, client, task())

    def note(kind, name, payload, _orig=runtime._add, _c=client, **kw):
        _orig(kind, name, payload, **kw)
        if kind == "state" and name == "operation_issued":
            _c.note_issued(payload.get("operation_id"))

    runtime._add = note  # type: ignore[method-assign]
    runtime.run()

    assert store.get_record("T-3001")["status"] == "provisioning"
    assert runtime.held_facts is None
    assert runtime.registry.held_facts is None
