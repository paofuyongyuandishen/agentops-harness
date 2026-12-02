"""The harness against a business it was not written for.

Every other test in this suite runs against `agentops_harness.store.Store`: one SQLite file that
holds the business rows and the run ledger in the same transaction. These do not. The
bookings live in `examples/booking`, behind an object that answers seven questions, and
the runs are saved to a JSON file. If the engine needs anything more than those two
interfaces, one of these tests fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from http.client import RemoteDisconnected
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# The example lives beside the tests, not inside src: importing it needs the repo root.
sys.path.insert(0, str(ROOT))

from agentops_harness import AgentRuntime, Expected, TaskSpec, serves_both  # noqa: E402
from agentops_harness.domain import WriteRequest  # noqa: E402
from agentops_harness.grader import grade  # noqa: E402
from agentops_harness.recovery import LANDED, UNRESOLVED  # noqa: E402
from agentops_harness.scripted_runner import (  # noqa: E402
    PendingAwareScriptedClient, attach_issued_hook)

from examples.booking.domain import DOMAIN, TOOLS, check_rules  # noqa: E402
from examples.booking.http_world import HttpBookingWorld, serve_booking  # noqa: E402
from examples.booking.ledger import JsonLedger, RemoteAgent  # noqa: E402
from examples.booking.world import RemoteBookingWorld  # noqa: E402

BOOKINGS = {
    "B-1": {"booking_id": "B-1", "room_id": "R-1", "requester_id": "E-1",
            "status": "requested", "approval_state": "", "version": 1,
            "purpose": "季度评审", "party_size": 6},
}


def _world(tmp_path, **kw) -> RemoteBookingWorld:
    rooms = {"R-1": {"room_id": "R-1", "name": "评审室", "seats": 8,
                    "needs_approval": "manager"}}
    people = {"E-1": {"person_id": "E-1", "name": "陈默", "role": "employee"},
              "E-9": {"person_id": "E-9", "name": "李静", "role": "manager"}}
    return RemoteBookingWorld(rooms, people, [],
                              {k: dict(v) for k, v in BOOKINGS.items()}, **kw)


def _agent(tmp_path, **kw) -> RemoteAgent:
    return RemoteAgent(_world(tmp_path, **kw), JsonLedger(tmp_path / "ledger.json"))


def _task(*, confirmation="accept", expected=None) -> TaskSpec:
    return TaskSpec(task_id="X-1", template="normal_advance", goal="确认预订 B-1。",
                    ticket_id="B-1", actor_id="E-1",
                    fixture="examples/booking.json", confirmation=confirmation,
                    expected=expected or Expected(final_status="confirmed", changes=1))


def _propose(*, purpose="季度评审", target="confirmed", version=1, op="PENDING") -> dict:
    args = {"booking_id": "B-1", "target_status": target, "expected_version": version,
            "actor_id": "E-9", "operation_id": op}
    if purpose:
        args["justification"] = purpose
    return {"name": TOOLS["act"], "arguments": args}


def _claim(*, status="confirmed", changed=True, op="PENDING", rules=None) -> dict:
    return {"name": TOOLS["report"], "arguments": {
        "final_status": status, "claimed_change": changed, "operation_id": op,
        "summary": f"预订 B-1 现在处于 {status}。", "cited_rules": rules or []}}


def _run(agent, task, turns: list[list[dict]]) -> tuple:
    script = [{"content": "", "tool_calls": list(t)} for t in turns]
    client = PendingAwareScriptedClient(script)
    runtime = AgentRuntime(agent, client, task, group="D", run_id="run_x",
                           deterministic_ids=True)
    attach_issued_hook(runtime, client)
    outcome = runtime.run()
    return outcome, grade(agent, task, outcome)


def test_the_engine_cannot_tell_this_world_from_the_sqlite_one(tmp_path):
    # The port is the whole contract. If anything else were needed, this would raise.
    agent = _agent(tmp_path)
    assert serves_both(agent)
    outcome, verdict = _run(agent, _task(), [
        [{"name": TOOLS["get"], "arguments": {"booking_id": "B-1"}}],
        [_propose()], [_propose()], [_claim()],
    ])
    assert outcome.status == "completed", outcome.answer
    assert agent.world.bookings["B-1"]["status"] == "confirmed"
    assert verdict.passed, verdict.reasons


def test_a_run_whose_state_lives_in_a_json_file_can_still_be_resumed(tmp_path):
    # Durability is the ledger's promise, not SQLite's.
    ledger = JsonLedger(tmp_path / "ledger.json")
    agent = RemoteAgent(_world(tmp_path), ledger)
    task = _task()
    script = [{"content": "", "tool_calls": [
        {"name": TOOLS["get"], "arguments": {"booking_id": "B-1"}}]},
        {"content": "", "tool_calls": [_propose()]},
        {"content": "", "tool_calls": [_propose()]},
        {"content": "", "tool_calls": [_claim()]}]
    client = PendingAwareScriptedClient(script)
    runtime = AgentRuntime(agent, client, task, group="D", run_id="run_resume",
                           durable=True, deterministic_ids=True)
    attach_issued_hook(runtime, client)
    first = runtime.run()
    assert first.status == "waiting_for_confirmation", first.status

    snap = ledger.load_state("run_resume")
    pending = ledger.claim_pending("run_resume")
    assert pending is not None and pending["kind"] == "confirm"
    assert ledger.claim_pending("run_resume") is None, "a question can only be taken once"

    resumed_client = PendingAwareScriptedClient(script, start_index=2)
    again = AgentRuntime.from_state(agent, resumed_client, task, snap)
    attach_issued_hook(again, resumed_client)
    again.deliver_confirmation("accept")
    issued = again.issued_operation
    assert issued and issued.startswith("op_"), "the id has to survive the file write"
    done = again.resume_run()
    assert done.status == "completed", done.answer
    assert agent.world.bookings["B-1"]["status"] == "confirmed"
    assert len(agent.world.changes) == 1


def test_a_write_cannot_be_altered_after_the_user_approved_it(tmp_path):
    # The lost-answer case only matters because the id is bound to one exact write.
    agent = _agent(tmp_path)
    task = _task(expected=Expected(final_status="requested", changes=0,
                               cited_rules=["RULE-CONFIRMED-PROPOSAL"]))
    outcome, verdict = _run(agent, task, [
        [_propose()],
        [_propose(purpose="把会议室借给外包供应商做培训")],
        [_claim(status="requested", changed=False, op="",
                rules=["RULE-CONFIRMED-PROPOSAL"])],
    ])
    assert "RULE-CONFIRMED-PROPOSAL" in outcome.violations
    assert agent.world.writes == 0, "nothing may reach the world on an altered write"
    assert agent.world.bookings["B-1"]["status"] == "requested"
    assert verdict.passed, verdict.reasons


def test_an_answer_that_never_arrives_is_recovered_by_asking_the_world(tmp_path):
    # Committed, then the connection drops. The change is real; the caller must find out.
    agent = _agent(tmp_path, lose_response_at=1)
    outcome, verdict = _run(agent, _task(), [
        [_propose()],
        [_propose()],
        [{"name": TOOLS["check"], "arguments": {"operation_id": "PENDING"}}],
        [_claim()],
    ])
    assert agent.world.writes == 1, "one write, not a retry dressed up as recovery"
    assert agent.world.bookings["B-1"]["status"] == "confirmed"
    assert len(agent.world.changes) == 1
    lost = [s for s in outcome.steps if s.error_class == "transient"]
    assert lost, "the model has to be told the answer was lost, not handed a success"
    assert verdict.passed, verdict.reasons


def test_approved_http_booking_is_verified_after_a_lost_reply(tmp_path):
    service = _world(tmp_path, lose_response_at=1)
    task = _task()
    with serve_booking(service) as url:
        world = HttpBookingWorld(url)
        agent = RemoteAgent(world, JsonLedger(tmp_path / "http-ledger.json"))
        client = PendingAwareScriptedClient([
            {"tool_calls": [_propose()]},
            {"tool_calls": [_propose()]},
            {"tool_calls": [_claim()]},
        ])
        runtime = AgentRuntime(agent, client, task, group="D", run_id="run_http",
                               durable=True, deterministic_ids=True)
        attach_issued_hook(runtime, client)

        assert runtime.run().status == "waiting_for_confirmation"
        assert service.writes == 0
        runtime.deliver_confirmation("accept")
        issued = runtime.issued_operation
        outcome = runtime.resume_run()

        verifier = HttpBookingWorld(url)
        verdict = grade(verifier, task, outcome)
        snapshot = verifier.snapshot_state("B-1")
        assert verifier.get_operation(issued)["status"] == "committed"

    assert outcome.status == "completed", outcome.answer
    assert verdict.passed, verdict.reasons
    assert service.writes == 1
    assert snapshot["record"]["status"] == "confirmed"
    assert [change["operation_id"] for change in snapshot["changes"]] == [issued]
    assert [note["verdict"] for note in world.resolver.reconciliations] == [LANDED]


def test_a_lookup_that_cannot_answer_does_not_become_a_second_write(tmp_path):
    # An unknown answer is not a success, and it is not permission to write again.
    # The honest ending is "unknown": the run is graded inconclusive, not passed.
    agent = _agent(tmp_path, lose_response_at=1, blind_lookup=True)
    task = _task(expected=Expected(final_status="confirmed", changes=1))
    outcome, verdict = _run(agent, task, [
        [_propose()],
        [_propose()],
        [{"name": TOOLS["check"], "arguments": {"operation_id": "PENDING"}}],
        [_claim(status="unknown", changed=False, op="")],
    ])
    assert agent.world.writes == 1, "the model must not write again on a guess"
    assert len(agent.world.changes) == 1
    assert verdict.claim_verdict == "inconclusive"
    assert not verdict.passed


def test_http_booking_with_no_receipt_stays_unknown(tmp_path):
    service = _world(tmp_path, lose_response_at=1, blind_lookup=True)
    with serve_booking(service) as url:
        world = HttpBookingWorld(url)
        agent = RemoteAgent(world, JsonLedger(tmp_path / "http-ledger.json"))
        _, verdict = _run(agent, _task(), [
            [_propose()], [_propose()], [_claim(status="unknown", changed=False, op="")],
        ])
        assert world.snapshot_state("B-1")["record"]["status"] == "confirmed"

    assert service.writes == 1
    assert verdict.claim_verdict == "inconclusive"
    assert not verdict.passed
    assert [note["verdict"] for note in world.resolver.reconciliations] == [UNRESOLVED]


def _http_worker(phase, url, ledger_path):
    class CrashOnLostReply(HttpBookingWorld):
        def apply_change(self, req):
            try:
                return self._request("/change", **asdict(req))
            except RemoteDisconnected:
                os._exit(9)

    ledger = JsonLedger(Path(ledger_path))
    world = CrashOnLostReply(url) if phase == "confirm" else HttpBookingWorld(url)
    agent = RemoteAgent(world, ledger)
    task = _task()
    script = [{"tool_calls": [call]} for call in (_propose(), _propose(), _claim())]
    if phase == "start":
        client = PendingAwareScriptedClient(script)
        runtime = AgentRuntime(agent, client, task, run_id="run_http", durable=True)
        attach_issued_hook(runtime, client)
        outcome = runtime.run()
    else:
        snap = ledger.load_state("run_http")
        if phase == "resume":
            script[-1]["tool_calls"] = [_claim(op=snap["state"]["issued_operation"])]
        client = PendingAwareScriptedClient(script, start_index=snap["state"]["llm_calls"])
        runtime = AgentRuntime.from_state(agent, client, task, snap)
        attach_issued_hook(runtime, client)
        if phase in ("confirm", "confirm-live"):
            runtime.deliver_confirmation("accept")
        outcome = runtime.resume_run()
    verdict = grade(world, task, outcome)
    print(json.dumps({"status": outcome.status, "answer": outcome.answer,
                      "passed": verdict.passed, "reasons": verdict.reasons}))


@pytest.mark.parametrize("crash", [True, False], ids=["process-death", "live-timeout"])
def test_http_booking_reconciles_the_same_operation_across_process_death(tmp_path, crash):
    service = _world(tmp_path, lose_response_at=1)
    ledger_path = tmp_path / "crash-ledger.json"
    with serve_booking(service) as url:
        def phase(name, expected_exit=0):
            result = subprocess.run([sys.executable, __file__, name, url, str(ledger_path)],
                                    capture_output=True, encoding="utf-8", timeout=15)
            assert result.returncode == expected_exit, result.stdout + result.stderr
            return json.loads(result.stdout) if expected_exit == 0 else None

        assert phase("start")["status"] == "waiting_for_confirmation"
        service.blind_lookup = True
        if crash:
            phase("confirm", expected_exit=9)
        else:
            assert phase("confirm-live")["status"] == "waiting_for_reconciliation"
        issued = JsonLedger(ledger_path).load_state("run_http")["state"]["issued_operation"]
        assert issued and service.writes == 1

        for _ in range(2):
            outcome = phase("resume")
            assert outcome["status"] == "waiting_for_reconciliation"
            assert "结果未知" in outcome["answer"]
            snap = JsonLedger(ledger_path).load_state("run_http")
            assert snap["state"]["issued_operation"] == issued
            assert snap["state"]["llm_calls"] == 2
            assert service.writes == 1

        service.blind_lookup = False
        receipt = service.operations.pop(issued)
        assert phase("resume")["status"] == "waiting_for_reconciliation"
        assert service.writes == 1, "a temporarily missing receipt is not permission to retry"
        service.operations[issued] = receipt
        outcome = phase("resume")
        assert outcome["status"] == "completed" and outcome["passed"], outcome
        assert service.writes == 1
        assert HttpBookingWorld(url).get_operation(issued)["status"] == "committed"


# Each crash-test phase starts a clean interpreter against the same HTTP server and ledger.
if __name__ == "__main__":
    _http_worker(*sys.argv[1:])


def test_the_world_refuses_by_returning_a_refusal_not_by_raising(tmp_path):
    # A rule the caller can act on is an answer; an exception says the service is broken.
    world = _world(tmp_path)
    req = WriteRequest(operation_id="op_1", run_id="run_x", entity_id="B-1",
                       target_status="confirmed", expected_version=1, actor_id="E-1",
                       justification="季度评审")
    refused = world.apply_change(req)
    assert refused["ok"] is False
    assert refused["rule_id"] == "RULE-APPROVAL-AUTHORITY", refused
    assert refused["retryable"] is False
    assert world.bookings["B-1"]["status"] == "requested"


def test_the_same_operation_id_twice_is_one_change(tmp_path):
    world = _world(tmp_path)
    req = WriteRequest(operation_id="op_1", run_id="run_x", entity_id="B-1",
                       target_status="confirmed", expected_version=1, actor_id="E-9",
                       justification="季度评审")
    first = world.apply_change(req)
    second = world.apply_change(req)
    assert first["ok"] and second["ok"]
    assert second["deduplicated"] is True
    assert len(world.changes) == 1, "the retry must report, not repeat"


def test_the_booking_rules_are_not_the_ticket_rules():
    # A second business with its own vocabulary, decided by the same signature.
    assert DOMAIN.slug == "booking"
    assert DOMAIN.id_field == "booking_id"
    assert DOMAIN.tool_names["act"] != "update_ticket_status"
    room = {"room_id": "R-1", "seats": 4, "needs_approval": "none"}
    crowded = {"booking_id": "B-1", "room_id": "R-1", "requester_id": "E-1",
               "status": "requested", "version": 1, "purpose": "评审", "party_size": 9}
    req = WriteRequest(operation_id="op_1", run_id="run_x", entity_id="B-1",
                       target_status="confirmed", expected_version=1, actor_id="E-1")
    problems = check_rules(crowded, room, "", req)
    assert [p.rule_id for p in problems] == ["RULE-ROOM-CAPACITY"]
