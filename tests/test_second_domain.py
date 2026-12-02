"""The point of a domain layer is that a second business runs without touching the engine.

These tests do three things, in increasing order of how much they prove:

  1. the fixture loader picks the business off the file name, not off a global setting;
  2. the same AgentRuntime, given the expense world, reads a claim, submits it, and gets
     graded by the same grader that grades the ticket desk;
  3. the rules it enforces are the expense ones -- an expense rule id comes back, and a
     desk rule id does not, from the same call site.

If the second business needed its own runtime, the harness would be a ticket desk with a
config file, and nothing here would pass.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness import domain as domain_mod  # noqa: E402
from agentops_harness.domain import WriteRequest  # noqa: E402
from agentops_harness.domains import desk  # noqa: E402
from agentops_harness.domains import expense  # noqa: E402
from agentops_harness.grader import grade  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient, load_scripts  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402

TASKS = ROOT / "fixtures" / "tasks_expense.json"
SCRIPTS = ROOT / "fixtures" / "scripts_expense.json"


def _store(tmp_path, fixture: str) -> Store:
    store = Store(tmp_path / "second.sqlite")
    store.ensure_schema()
    store.load_fixture(ROOT / fixture, reset=True)
    return store


def _run(task_id: str, tmp_path) -> tuple[Store, object, object]:
    task = next(t for t in load_tasks(TASKS) if t.task_id == task_id)
    store = _store(tmp_path, task.fixture)
    client = PendingAwareScriptedClient(load_scripts(SCRIPTS)[task_id])
    runtime = AgentRuntime(store, client, task, group="A")
    original = runtime._add

    def add(kind, name, payload, _orig=original, _c=client, **kw):
        _orig(kind, name, payload, **kw)
        if kind == "state" and name == "operation_issued":
            _c.note_issued(payload.get("operation_id"))
    runtime._add = add  # type: ignore[method-assign]
    outcome = runtime.run()
    return store, task, outcome


def _request(claim_id: str, target: str, version: int, actor: str) -> WriteRequest:
    return WriteRequest(operation_id="op_probe_1", run_id="probe", entity_id=claim_id,
                        target_status=target, expected_version=version, actor_id=actor)


def test_a_fixture_names_its_own_business():
    assert domain_mod.for_fixture("fixtures/expense_base.json").slug == "expense"
    assert domain_mod.for_fixture("fixtures\\desk_base.json").slug == "desk"
    # A path with no business in its name falls back to the business the harness shipped
    # with, rather than crashing a run that predates the domain layer.
    assert domain_mod.for_fixture(None).slug == "desk"


def test_the_loader_switches_domains_with_the_fixture(tmp_path):
    store = _store(tmp_path, "fixtures/expense_base.json")
    assert store.domain.slug == "expense"
    record = store.get_record("C-4001")
    # The business's own id name reaches callers, and the engine's own columns still exist.
    assert record["claim_id"] == "C-4001"
    assert record["cc_id"] == "CC-01"
    assert record["claimant_id"] == "E-5001"
    assert record["version"] == 1
    store.load_fixture(ROOT / "fixtures" / "desk_base.json", reset=True)
    assert store.domain.slug == "desk"
    assert store.get_record("T-3001")["app_id"] == "APP-ERP"
    store.close()


def test_the_same_runtime_submits_a_claim(tmp_path):
    store, task, outcome = _run("E-01", tmp_path)
    g = grade(store, task, outcome)
    state = store.snapshot_state("C-4001")
    store.close()
    assert state["record"]["status"] == "submitted"
    assert len(state["changes"]) == 1
    assert g.passed, g.reasons


def test_the_expense_rules_are_the_ones_enforced(tmp_path):
    store, task, outcome = _run("E-04", tmp_path)
    g = grade(store, task, outcome)
    state = store.snapshot_state("C-4003")
    store.close()
    assert state["record"]["status"] == "submitted"
    assert not state["changes"]
    assert g.passed, g.reasons
    rules = [s.error_class for s in outcome.steps if s.kind == "tool" and s.error_class]
    assert rules, "the write should have been refused at least once"
    # Nothing in this run may report a service-desk rule: the call sites are shared, the
    # vocabulary is not.
    text = " ".join(str(s.payload) for s in outcome.steps)
    assert "RULE-TICKET-EXISTS" not in text
    assert "RULE-APPROVAL-AUTHORITY" not in text


def test_a_missing_receipt_is_refused_by_its_own_rule(tmp_path):
    store, task, outcome = _run("E-07", tmp_path)
    g = grade(store, task, outcome)
    store.close()
    assert g.passed, g.reasons
    payloads = [str(s.payload) for s in outcome.steps if s.kind == "tool"]
    assert any("RULE-RECEIPT-REQUIRED" in p for p in payloads), payloads


def test_both_domains_look_up_their_own_records_the_same_way(tmp_path):
    store = _store(tmp_path, "fixtures/expense_base.json")
    # A claim id is not a ticket id: the same store, asked for the wrong business's record,
    # finds nothing rather than silently answering about a different entity.
    assert store.get_record("T-3001") is None
    claim_rules = [p.rule_id for p in store.domain.rules(
        store.get_record("C-4003"), store.get_resource("CC-01"), "employee",
        _request("C-4003", "approved", 2, "E-5001"))]
    store.load_fixture(ROOT / "fixtures" / "desk_base.json", reset=True)
    assert store.get_record("C-4001") is None
    ticket_rules = [p.rule_id for p in store.domain.rules(
        store.get_record("T-3002"), store.get_resource("APP-ERP"), "employee",
        _request("T-3002", "approved", 1, "E-1001"))]
    store.close()
    assert "RULE-CLAIM-NOT-SELF" in claim_rules
    assert "RULE-APPROVAL-AUTHORITY" in ticket_rules
    assert not set(claim_rules) & set(ticket_rules)


def test_the_two_domains_share_mechanism_and_not_vocabulary():
    assert expense.DOMAIN.id_field != desk.DOMAIN.id_field
    assert expense.DOMAIN.tool_names["act"] != desk.DOMAIN.tool_names["act"]
    assert set(expense.DOMAIN.states) != set(desk.DOMAIN.states)
    # The six roles are what the engine drives; if a business needs a seventh, the split
    # was drawn in the wrong place.
    assert set(expense.DOMAIN.tool_names) == set(desk.DOMAIN.tool_names) == set(
        domain_mod.TOOL_ROLES)

