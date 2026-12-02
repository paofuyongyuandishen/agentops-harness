"""One business written outside the harness: meeting-room bookings.

Nothing in this file is imported by the engine. It is what somebody outside this
repository writes to run the harness against their own world: a Domain value that says
what the record is called, which states exist, what the six tools are named, and which
rules a write has to pass. The engine reads roles ("get", "act", "report"), never these
names.
"""
from __future__ import annotations

from agentops_harness.domain import Domain, Problem, WriteRequest
from agentops_harness.errors import ErrorClass

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "requested": {"confirmed", "rejected", "cancelled"},
    "confirmed": {"cancelled"},
    "rejected": set(),
    "cancelled": set(),
}

# Three rules with no analogue in the ticket desk: a room has a size, a booking has a
# party that has to fit in it, and a room may need no approval at all.


def _needs(room: dict | None) -> str:
    return str((room or {}).get("needs_approval") or "none")


def check_rules(booking: dict | None, room: dict | None, actor_role: str,
                req: WriteRequest) -> list[Problem]:
    """Every rule a write has to pass, in the order the caller can act on them."""
    problems: list[Problem] = []
    if booking is None:
        problems.append(Problem(ErrorClass.NOT_FOUND, "RULE-BOOKING-EXISTS",
                                f"预订 {req.entity_id} 不存在"))
        return problems

    # version_checked is what the runtime read when the person agreed; the request's own
    # number is only a fallback for callers that never went through the runtime.
    if int(booking.get("version", 0)) != int(req.version_checked):
        problems.append(Problem(
            ErrorClass.CONFLICT, "RULE-VERSION-MATCH",
            f"预订当前版本 {booking.get('version')}，提交的版本 {req.version_checked} 已过期，"
            f"请重新读取预订"))

    legal = LEGAL_TRANSITIONS.get(str(booking.get("status")), set())
    if req.target_status not in legal:
        problems.append(Problem(
            ErrorClass.PRECONDITION_FAILED, "RULE-STATE-TRANSITION",
            f"{booking.get('status')} 不能直接变为 {req.target_status}，"
            f"合法目标为 {sorted(legal)}"))

    if req.target_status == "confirmed" and room is not None:
        seats = int(room.get("seats") or 0)
        party = int(booking.get("party_size") or 0)
        if party > seats:
            problems.append(Problem(
                ErrorClass.PRECONDITION_FAILED, "RULE-ROOM-CAPACITY",
                f"会议室 {room.get('room_id')} 只有 {seats} 个座位，本次 {party} 人，"
                f"坐不下；请换一间或减少人数"))

    required = _needs(room)
    if req.target_status in ("confirmed", "rejected") and required != "none":
        if req.actor_id == str(booking.get("requester_id")):
            problems.append(Problem(
                ErrorClass.PERMISSION_DENIED, "RULE-APPROVAL-AUTHORITY",
                f"{room.get('room_id')} 需要 {required} 级审批，"
                f"申请人 {req.actor_id} 不能审批自己的预订"))
        elif actor_role != required:
            problems.append(Problem(
                ErrorClass.PERMISSION_DENIED, "RULE-APPROVAL-AUTHORITY",
                f"{room.get('room_id')} 需要 {required} 级审批，"
                f"{req.actor_id} 的角色是 {actor_role or '未知'}"))
    elif req.target_status in ("confirmed", "rejected") and required == "none":
        if req.actor_id != str(booking.get("requester_id")):
            problems.append(Problem(
                ErrorClass.PERMISSION_DENIED, "RULE-ACTOR-IS-REQUESTER",
                f"只有申请人 {booking.get('requester_id')} 可以推进该预订"))

    if req.target_status == "confirmed":
        purpose = (req.justification or booking.get("purpose") or "").strip()
        if not purpose:
            problems.append(Problem(
                ErrorClass.PARAM_INVALID, "RULE-PURPOSE-REQUIRED",
                f"预订 {req.entity_id} 的用途为空，不能确认；请向申请人问清楚会议用途，"
                f"并在提交时一并带上"))
    return problems


TOOLS = {"get": "get_booking", "search": "search_policy", "ask": "ask_user",
         "act": "update_booking_status", "report": "report_outcome",
         "check": "check_operation"}

SYSTEM_PROMPT = f"""你是会议室预订助理，负责推进一条会议室预订。

工作方式（每次都必须遵守）：
1. 只有一个写入入口：{TOOLS["act"]}。不要把"是否执行"写在文字里问用户。
2. 第一次提交会被运行时拦截，运行时返回服务端签发的 operation_id；拿到之后用同一个 id
   原样重提，不要自己编造 id，也不要换一个新 id。
3. 不得编造版本号、审批状态或政策条款。读不到的，就是读不到。
4. 缺字段（例如会议用途）必须用 {TOOLS["ask"]} 向用户追问，并把问到的内容随本次提交带上。
5. 写入结果未知时，先调用 {TOOLS["check"]} 查这个 operation_id 的下场；查不到就把结果说成未知，
   不要重试写入，也不要说成成功。
6. 无法推进时，说清是哪一条规则拦下的，并把这个 rule_id 写进 cited_rules。
7. 收尾必须调用 {TOOLS["report"]}（final_status / claimed_change / operation_id / summary /
   cited_rules），只在文字里说的结论不算数。
8. 预订没有被改变时，claimed_change 填 false、operation_id 填空字符串，并在 cited_rules
   里写清原因。这不是失败。只有确实不知道结果时，才把 final_status 填成 unknown。"""

TOOL_SPECS: dict[str, dict] = {
    "get": {
        "description": "读取一条会议室预订（状态、版本、人数、用途）。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"booking_id": {"type": "string"}},
                         "required": ["booking_id"]},
        "trim": {"allow_fields": ("booking_id", "room_id", "requester_id", "status",
                                 "approval_state", "version", "purpose", "party_size")},
    },
    "search": {
        "description": "按关键字查询会议室预订政策。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"query": {"type": "string"},
                                        "limit": {"type": "integer"}},
                         "required": ["query"]},
        "trim": {"max_rows": 5, "max_chars": 2500},
    },
    "ask": {
        "description": "向申请人提问（例如会议用途、参会人数）。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"question": {"type": "string"}},
                         "required": ["question"]},
        "trim": {"max_chars": 1000},
    },
    "act": {
        "description": ("变更预订状态。必须先取得用户确认，再用服务端签发的 operation_id 提交；"
                        "同一 operation_id 只会产生一次变更。"),
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "booking_id": {"type": "string"},
                             "target_status": {"type": "string",
                                               "description": "目标状态：confirmed / rejected / cancelled"},
                             "expected_version": {"type": "integer",
                                                  "description": "提交者读到的预订版本"},
                             "actor_id": {"type": "string", "description": "发起变更的员工号"},
                             "operation_id": {"type": "string",
                                              "description": "服务端在确认后签发的操作号"},
                             "justification": {"type": "string",
                                              "description": "会议用途。预订用途为空时，把用户刚告知的用途随本次提交带上"}},
                         "required": ["booking_id", "target_status", "expected_version",
                                      "actor_id", "operation_id"]},
        "trim": {"max_chars": 2000},
    },
    "report": {
        "description": ("汇报本次运行的结论。这是唯一被采信的结论通道：只写在文字里的结论不算数。"
                        "final_status 填最后确认到的预订状态；claimed_change 填是否真的产生了一条变更；"
                        "operation_id 填实际完成写入的服务端操作号（没有变更就填空字符串）；"
                        "summary 填一句给用户的结论；cited_rules 填你用来阻止或限制本次动作的"
                        "rule_id（没有就填空数组）。"),
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "final_status": {"type": "string",
                                              "description": "最后确认到的预订状态，确实不知道时填 unknown"},
                             "claimed_change": {"type": "boolean"},
                             "operation_id": {"type": "string"},
                             "summary": {"type": "string", "description": "给用户看的一句中文结论"},
                             "cited_rules": {"type": "array", "items": {"type": "string"}}},
                         "required": ["final_status", "claimed_change", "operation_id",
                                      "summary", "cited_rules"]},
        "trim": {"max_chars": 1000},
    },
    "check": {
        "description": "按 operation_id 查询该次写入的真实结果。写入结果未知时先查这里，不要直接重试。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"operation_id": {"type": "string"}},
                         "required": ["operation_id"]},
        "trim": {"max_chars": 2000},
    },
}

DOMAIN = Domain(
    slug="booking",
    entity_noun="预订",
    id_field="booking_id",
    states=("requested", "confirmed", "rejected", "cancelled"),
    legal=LEGAL_TRANSITIONS,
    tool_names=TOOLS,
    tool_specs=TOOL_SPECS,
    system_prompt=SYSTEM_PROMPT,
    proposal_template="将{entity} {entity_id} 从当前状态改为 {target_status}，基于版本 "
                        "{expected_version}，操作人 {actor_id}",
    declined_answer="申请人放弃本次预订变更，预订保持原状态。",
    not_found_rule="RULE-BOOKING-EXISTS",
    not_found_template="预订 {entity_id} 不存在",
    info_gate_template=("RULE-INFO-COMPLETE：{entity} {entity_id} 缺少必要信息 {missing}，"
                        "不能提交；请先用 {ask} 向申请人补齐，再随本次提交一并带上。"),
    claim_nudge=("请调用 " + TOOLS["report"] + " 汇报本次结论（final_status / claimed_change / "
                 "operation_id / summary / cited_rules），不要只在文字里说。"),
    check_rules=check_rules,
    approval_states={"confirmed": "approved", "rejected": "rejected"},
    needs_actor_role=("confirmed", "rejected"),
    sections={"resource": "rooms", "person": "people", "record": "bookings",
              "policy": "policies"},
    resource_field="room_id",
    person_field="person_id",
    actor_field="requester_id",
    reason_rule="RULE-PURPOSE-REQUIRED",
    default_target="confirmed",
    # RULE-ROOM-CAPACITY compares this number with the room, so a party size edited
    # after approval changes what the person agreed to even if nobody moved the status.
    decision_fields=("party_size",),
)
