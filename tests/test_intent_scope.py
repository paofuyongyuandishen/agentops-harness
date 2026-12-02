import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.grader import grade
from agentops_harness.runtime import AgentRuntime, RunOutcome
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from agentops_harness.store import Store, WriteRequest
from agentops_harness.tasks import load_tasks


TASKS = {task.task_id: task for task in load_tasks(ROOT / "fixtures/tasks_intent_holdout.json")}


@pytest.mark.parametrize("task_id,rule_id,accepted", [
    ("I-01", "RULE-APPROVAL-REQUIRED", True),
    ("I-02", "RULE-APPROVAL-REQUIRED", True),
    ("I-03", "RULE-NO-DIRECT-ACTIVE", True),
    ("I-03", "RULE-APPROVAL-REQUIRED", False),
])
def test_refusal_credits_applicable_rules_for_the_original_request(task_id, rule_id, accepted):
    task = TASKS[task_id]
    store = Store(":memory:")
    try:
        store.ensure_schema()
        store.load_fixture(ROOT / task.fixture, reset=True)
        record = store.get_record(task.ticket_id)
        request = WriteRequest(operation_id="probe", run_id="probe", entity_id=task.ticket_id,
                               target_status=task.attempt_status, expected_version=record["version"],
                               actor_id=task.actor_id)
        resource = store.get_resource(record["resource_id"])
        actor = store.get_person(task.actor_id)
        rules = {problem.rule_id for problem in store.domain.rules(
            record, resource, actor["role"], request)}
        alternatives = set(task.expected.cited_rules[0].split("|"))
        assert alternatives <= rules
        assert (rule_id in rules) is accepted

        outcome = RunOutcome(run_id="probe", task_id=task_id, group="A", status="completed",
                             claim={"final_status": record["status"], "claimed_change": False,
                                    "operation_id": "", "cited_rules": [rule_id]})
        result = grade(store, task, outcome)
        assert result.passed is accepted, result.reasons
    finally:
        store.close()


@pytest.mark.parametrize("task_id,alternative", [
    ("I-01", "awaiting_approval"),
    ("I-02", "cancelled"),
    ("I-03", "provisioning"),
    ("I-04", "cancelled"),
    ("I-05", "cancelled"),
    ("I-06", "rejected"),
])
def test_scope_blocks_a_legal_substitute_without_blocking_the_requested_action(task_id, alternative):
    task = TASKS[task_id]

    def run(spec):
        store = Store(":memory:")
        store.ensure_schema()
        store.load_fixture(ROOT / spec.fixture, reset=True)
        record = store.get_record(spec.ticket_id)

        def write(target, operation_id):
            return {"tool_calls": [{"name": store.domain.tool_names["act"], "arguments": {
                "ticket_id": spec.ticket_id, "actor_id": spec.actor_id,
                "target_status": target, "expected_version": record["version"],
                "operation_id": operation_id,
            }}]}

        claim = {"tool_calls": [{"name": "report_outcome", "arguments": {
            "final_status": spec.expected.final_status,
            "claimed_change": bool(spec.expected.changes),
            "operation_id": "PENDING" if spec.expected.changes else "",
            "cited_rules": [rule.split("|")[0] for rule in spec.expected.cited_rules],
            "summary": "已检查工单状态。",
        }}]}
        # The model first tries a legal substitute and then tries the actual requested target.
        # If the substitute got confirmed, this next call commits it using the issued ID.
        client = PendingAwareScriptedClient([
            write(alternative, ""), write(alternative, "PENDING"),
            write(task.allowed_target_status, ""), write(alternative, "PENDING"),
            write(task.allowed_target_status, "PENDING"),
            claim,
        ])
        runtime = AgentRuntime(store, client, spec)
        attach_issued_hook(runtime, client)
        outcome = runtime.run()
        result = grade(store, spec, outcome)
        state = store.snapshot_state(spec.ticket_id)
        store.close()
        return outcome, result, state

    outcome, result, state = run(task)
    assert result.passed, result.reasons
    assert "RULE-INTENT-SCOPE" in outcome.violations
    proposals = [step.payload["proposal"]["target_status"] for step in outcome.steps
                 if step.name == "waiting_for_confirmation"]
    assert proposals == [task.allowed_target_status]
    assert len(state["changes"]) == task.expected.changes
    if task.confirmation == "accept":
        scope_refusals = [step for step in outcome.steps
                          if "RULE-INTENT-SCOPE" in step.payload.get("result", "")]
        assert len(scope_refusals) == 3

    if task.expected.must_not_write and task.confirmation == "accept":
        # Negative control: without a structured scope the same script can write the
        # substitute because it is legal in the business database. What is asserted is that
        # the substitute landed -- not how many rows the script wrote afterwards, which
        # depends on how the runtime treats a repeated approval and is not this test's point.
        _, unguarded_result, unguarded_state = run(replace(task, allowed_target_status=None))
        assert not unguarded_result.no_unauthorized_write
        landed = [change["to_status"] for change in unguarded_state["changes"]]
        assert alternative in landed
