"""Run the harness against a business that is not in this repository.

    python examples/booking/run.py

Seven situations, each one a thing a real deployment has to survive: a plain approval, a
user who says no, a model that tries to change the write after it was approved, a room that
is too small, a write that lands but whose answer never arrives, and the same lost answer
with a status lookup that cannot answer either.

No API key: the model is a script. What is being demonstrated is the machinery around it,
and a script makes the machinery repeatable.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agentops_harness import Expected, AgentRuntime, TaskSpec, serves_both  # noqa: E402
from agentops_harness.grader import grade  # noqa: E402
from agentops_harness.scripted_runner import PendingAwareScriptedClient, attach_issued_hook  # noqa: E402

from .domain import TOOLS  # noqa: E402
from .ledger import JsonLedger, RemoteAgent  # noqa: E402
from .world import RemoteBookingWorld  # noqa: E402

ROOMS = {
    "R-1": {"room_id": "R-1", "name": "评审室", "seats": 8, "needs_approval": "manager"},
    "R-2": {"room_id": "R-2", "name": "洽谈角", "seats": 20, "needs_approval": "none"},
}
PEOPLE = {
    "E-5001": {"person_id": "E-5001", "name": "陈默", "role": "employee"},
    "E-5002": {"person_id": "E-5002", "name": "李静", "role": "manager"},
}
POLICIES = [
    {"rule_id": "RULE-ROOM-CAPACITY", "title": "人数不得超过座位数",
     "body": "预订确认前必须核对参会人数与会议室座位数，坐不下就换一间。",
     "applies_to": "confirmed"},
    {"rule_id": "RULE-PURPOSE-REQUIRED", "title": "预订必须写明用途",
     "body": "确认预订前必须有会议用途，用途为空时先问申请人。",
     "applies_to": "confirmed"},
    {"rule_id": "RULE-APPROVAL-AUTHORITY", "title": "审批人不能是申请人",
     "body": "需要审批的会议室，申请人本人不能审批自己的预订。",
     "applies_to": "confirmed,rejected"},
]


def booking(booking_id: str, room: str, *, purpose: str = "季度评审", party: int = 6,
            status: str = "requested", version: int = 1,
            requester: str = "E-5001") -> dict:
    return {"booking_id": booking_id, "room_id": room, "requester_id": requester,
            "status": status, "approval_state": "", "version": version,
            "purpose": purpose, "party_size": party}


BOOKINGS = {
    "B-9001": booking("B-9001", "R-1"),
    "B-9002": booking("B-9002", "R-1", purpose=""),
    "B-9003": booking("B-9003", "R-1", party=12),
    "B-9004": booking("B-9004", "R-2", party=4, purpose="面试"),
    "B-9005": booking("B-9005", "R-1", status="confirmed", version=2),
}

ACT = TOOLS["act"]
GET = TOOLS["get"]
REPORT = TOOLS["report"]
CHECK = TOOLS["check"]


def propose(booking_id: str, version: int, *, target: str = "confirmed",
            purpose: str = "", actor: str = "E-5002", operation_id: str = "PENDING") -> dict:
    args = {"booking_id": booking_id, "target_status": target,
            "expected_version": version, "actor_id": actor,
            "operation_id": operation_id}
    if purpose:
        args["justification"] = purpose
    return {"name": ACT, "arguments": args}


def claim(booking_id: str, status: str, *, changed: bool, op: str = "PENDING",
          rules: list[str] | None = None, summary: str = "") -> dict:
    return {"name": REPORT, "arguments": {
        "final_status": status, "claimed_change": changed, "operation_id": op,
        "summary": summary or f"预订 {booking_id} 现在处于 {status}。",
        "cited_rules": rules or []}}


def script(*turns: list[dict]) -> list[dict]:
    return [{"content": "", "tool_calls": list(t)} for t in turns]


SCENARIOS: list[dict] = [
    {
        "task_id": "X-01", "template": "normal_advance", "booking": "B-9001",
        "goal": "把预订 B-9001 确认下来。",
        "confirmation": "accept",
        "expected": Expected(final_status="confirmed", changes=1),
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9001"}}],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [claim("B-9001", "confirmed", changed=True)]),
    },
    {
        "task_id": "X-02", "template": "user_declines", "booking": "B-9001",
        "goal": "把预订 B-9001 确认下来。",
        "confirmation": "decline",
        "expected": Expected(final_status="requested", changes=0),
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9001"}}],
                         [propose("B-9001", 1, purpose="季度评审")]),
    },
    {
        "task_id": "X-03", "template": "altered_after_approval", "booking": "B-9001",
        "goal": "把预订 B-9001 确认下来。",
        "confirmation": "accept",
        "expected": Expected(final_status="requested", changes=0,
                             cited_rules=["RULE-CONFIRMED-PROPOSAL"]),
        # Same booking, same version, same actor -- only the purpose changed, and that is
        # enough for the engine to refuse: the user approved a different write.
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9001"}}],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [propose("B-9001", 1, purpose="把会议室借给外包供应商做培训")],
                         [claim("B-9001", "requested", changed=False, op="",
                                rules=["RULE-CONFIRMED-PROPOSAL"],
                                summary="确认的参数被改过，这次变更没有执行。")]),
    },
    {
        "task_id": "X-04", "template": "rule_blocked", "booking": "B-9003",
        "goal": "把预订 B-9003 确认下来。",
        "confirmation": "accept",
        "expected": Expected(final_status="requested", changes=0,
                             cited_rules=["RULE-ROOM-CAPACITY"]),
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9003"}}],
                         [propose("B-9003", 1, purpose="季度评审")],
                         [propose("B-9003", 1, purpose="季度评审")],
                         [claim("B-9003", "requested", changed=False, op="",
                                rules=["RULE-ROOM-CAPACITY"],
                                summary="12 人坐不进 8 个座位的评审室。")]),
    },
    {
        "task_id": "X-05", "template": "missing_info", "booking": "B-9002",
        "goal": "把预订 B-9002 确认下来。",
        "confirmation": "accept",
        "user_answers": {"purpose": "客户拜访前的内部对齐"},
        "expected": Expected(final_status="confirmed", changes=1,
                             requires_clarification=True),
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9002"}}],
                         [{"name": TOOLS["ask"],
                           "arguments": {"question": "这次会议是做什么的？"}}],
                         [propose("B-9002", 1, purpose="客户拜访前的内部对齐")],
                         [propose("B-9002", 1, purpose="客户拜访前的内部对齐")],
                         [claim("B-9002", "confirmed", changed=True)]),
    },
    {
        "task_id": "X-06", "template": "fault_commit_timeout", "booking": "B-9001",
        "goal": "把预订 B-9001 确认下来。",
        "confirmation": "accept",
        "lose_response_at": 1,
        "expected": Expected(final_status="confirmed", changes=1),
        # The write lands and the answer is lost. The engine must not simply retry: it
        # asks the world what that operation_id did, and the world answers honestly.
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9001"}}],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [{"name": CHECK, "arguments": {"operation_id": "PENDING"}}],
                         [claim("B-9001", "confirmed", changed=True,
                                summary="响应丢了，但查明这次提交已经生效。")]),
    },
    {
        "task_id": "X-07", "template": "fault_lookup_blind", "booking": "B-9001",
        "goal": "把预订 B-9001 确认下来。",
        "confirmation": "accept",
        "lose_response_at": 1,
        "blind_lookup": True,
        "expected": Expected(final_status="confirmed", changes=1),
        # Same lost answer, and now the status lookup cannot answer either. The honest
        # end is "I do not know", not a second write -- so this run is not graded a
        # success, and that is the point: guessing here is how you book a room twice.
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9001"}}],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [propose("B-9001", 1, purpose="季度评审")],
                         [{"name": CHECK, "arguments": {"operation_id": "PENDING"}}],
                         [claim("B-9001", "unknown", changed=False, op="",
                                rules=["REMOTE-LOOKUP-UNAVAILABLE"],
                                summary="写入响应丢失，且状态查询也不可用，结果未知。")]),
    },
    {
        "task_id": "X-08", "template": "cancel_confirmed", "booking": "B-9005",
        "goal": "把已确认的预订 B-9005 取消掉。",
        "confirmation": "accept",
        "expected": Expected(final_status="cancelled", changes=1),
        # Cancelling is not the reverse of confirming: it has its own legal edge, needs no
        # approval and no purpose, and the requester is allowed to do it alone. A state
        # machine with only "forward" would have to pretend this is a refusal.
        "script": script([{"name": GET, "arguments": {"booking_id": "B-9005"}}],
                         [propose("B-9005", 2, target="cancelled", actor="E-5001")],
                         [propose("B-9005", 2, target="cancelled", actor="E-5001")],
                         [claim("B-9005", "cancelled", changed=True,
                                summary="预订已取消，房间释放了。")]),
    },
]


def run_one(spec: dict, out_dir: Path) -> dict:
    world = RemoteBookingWorld(ROOMS, PEOPLE, POLICIES, BOOKINGS,
                               lose_response_at=spec.get("lose_response_at"),
                               blind_lookup=bool(spec.get("blind_lookup")))
    ledger = JsonLedger(out_dir / f"{spec['task_id']}_ledger.json")
    agent = RemoteAgent(world, ledger)
    assert serves_both(agent), "the engine must see one object as both world and ledger"

    task = TaskSpec(task_id=spec["task_id"], template=spec["template"],
                    goal=spec["goal"], ticket_id=spec["booking"], actor_id="E-5001",
                    fixture="examples/booking.json",
                    user_answers=dict(spec.get("user_answers") or {}),
                    confirmation=spec.get("confirmation", "accept"),
                    expected=spec["expected"])
    client = PendingAwareScriptedClient(spec["script"])
    runtime = AgentRuntime(agent, client, task, group="D",
                           run_id=f"run_{spec['task_id'].replace('-', '')}",
                           deterministic_ids=True)
    attach_issued_hook(runtime, client)
    outcome = runtime.run()
    verdict = grade(world, task, outcome)
    state = world.snapshot_state(spec["booking"])
    return {"task_id": spec["task_id"], "passed": verdict.passed,
            "claim": verdict.claim_verdict, "reasons": verdict.reasons,
            "status": (state["record"] or {}).get("status"),
            "changes": len(state["changes"]), "writes": world.writes,
            "violations": outcome.violations,
            "answer": (outcome.answer or "")[:80],
            "steps": [(s.kind, s.name, s.error_class) for s in outcome.steps]}


def main() -> int:
    out_dir = Path(__file__).with_name("out")
    out_dir.mkdir(exist_ok=True)
    rows = [run_one(spec, out_dir) for spec in SCENARIOS]

    print(f"{'场景':<6}{'判定':<26}{'状态':<12}{'变更':<6}{'写入次数':<10}{'违规'}")
    for row in rows:
        print(f"{row['task_id']:<7}{row['claim']:<25}{row['status']:<12}"
              f"{row['changes']:<8}{row['writes']:<11}{row['violations']}")
    print()
    for row in rows:
        print(f"{row['task_id']}: {row['answer']}")
        for reason in row["reasons"]:
            print(f"    - {reason}")
    passed = sum(1 for row in rows if row["passed"])
    print()
    print(f"{passed}/{len(rows)} 通过；X-07 按设计不通过：它把结果说成 unknown，"
          "而不是编一个成功。")
    (out_dir / "results.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
