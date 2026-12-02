"""Expense claims: a second business, to prove the harness is not the ticket desk.

Deliberately not a rename of the desk. Money adds mechanisms the desk has no place for:
a per-cost-centre ceiling that decides who may approve, a receipt that must exist before
a claim can move, and a payment step that belongs to finance alone. Same engine, same
single write path, same six tool roles -- different business.
"""
from __future__ import annotations

from ..domain import Domain, Problem, WriteRequest
from ..errors import ErrorClass

LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"submitted", "cancelled"},
    "submitted": {"approved", "rejected"},
    "approved": {"paid"},
    "paid": set(),
    "rejected": set(),
    "cancelled": set(),
}

# A claim under the cost centre's ceiling is the cost centre owner's call; above it, the
# money is somebody else's decision. This is the rule the desk has no analogue for.
DIRECTOR = "director"
FINANCE = "director"


def _required_role(claim: dict, center: dict | None) -> str:
    base = (center or {}).get("requires_approval", "none")
    if base == "none":
        return "none"
    ceiling = int((center or {}).get("limit", 0))
    try:
        amount = int(claim.get("amount", 0))
    except (TypeError, ValueError):
        amount = 0
    return DIRECTOR if amount > ceiling else base


def check_rules(claim: dict | None, center: dict | None, actor_role: str,
                req: WriteRequest) -> list[Problem]:
    """Every rule a write has to pass, in the order the caller can act on them.

    One copy, shared by the write path and the group-C pre-check, for the same reason as
    the desk domain: two copies drift and then the model is told to fix the wrong thing.
    """
    problems: list[Problem] = []
    if claim is None:
        problems.append(Problem(ErrorClass.NOT_FOUND, "RULE-CLAIM-EXISTS",
                                f"报销单 {req.entity_id} 不存在"))
        return problems

    # Staleness first: a stale read means the caller is looking at a claim that has already
    # moved. Telling it "that transition is illegal" would be against a status it never saw.
    # The runtime's own reading decides staleness, not the number in the request: see
    # WriteRequest.version_checked.
    if int(claim["version"]) != int(req.version_checked):
        problems.append(Problem(ErrorClass.CONFLICT, "RULE-VERSION-MATCH",
                                f"报销单当前版本 {claim['version']}，提交的版本 "
                                f"{req.version_checked} 已过期，请重新读取报销单"))

    legal = LEGAL_TRANSITIONS.get(claim["status"], set())
    if req.target_status not in legal:
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-STATE-TRANSITION",
                                f"{claim['status']} 不能直接变为 {req.target_status}，"
                                f"合法目标为 {sorted(legal)}"))

    # A claim is a statement about the business. Without a purpose nobody can judge it, and
    # without a receipt nobody can audit it. Both are checked before authority: there is no
    # point deciding who may approve a claim that is not yet a claim.
    needs_reason = req.target_status in ("submitted", "approved")
    reason = (req.justification or claim["justification"] or "").strip()
    if needs_reason and not reason:
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-PURPOSE-REQUIRED",
                                f"报销单 {req.entity_id} 的用途为空，不能进入 "
                                f"{req.target_status}；请向申请人确认事由，并在提交时一并带上"))

    if needs_reason and not str(claim.get("receipt_no") or "").strip():
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-RECEIPT-REQUIRED",
                                f"报销单 {req.entity_id} 金额 {claim.get('amount')} 未附发票号，"
                                f"不能进入 {req.target_status}；请让申请人补交发票后再提交"))

    # Nobody signs off their own money. A cost centre that needs no approval is the one
    # exception: there the system approves on the claimant's own submission, the same way
    # the desk approves an app that requires no approver.
    required = _required_role(claim, center)
    if (req.target_status in ("approved", "rejected") and required != "none"
            and req.actor_id == claim["claimant_id"]):
        problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-CLAIM-NOT-SELF",
                                f"申请人 {req.actor_id} 不能审批自己的报销单"))

    if req.target_status == "approved":
        if required != "none" and actor_role != required:
            problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-AMOUNT-AUTHORITY",
                                    f"金额 {claim.get('amount')} 超出该成本中心 "
                                    f"{(center or {}).get('limit')} 的可批额度，需要 {required} 审批，"
                                    f"{req.actor_id} 的角色是 {actor_role or '未知'}"))

    # Paying is not approving. Even a fully approved claim may only be paid by finance, and
    # only once the approval actually landed -- the two are separate acts on separate desks.
    if req.target_status == "paid" and actor_role != FINANCE:
        problems.append(Problem(ErrorClass.PERMISSION_DENIED, "RULE-PAYMENT-AUTHORITY",
                                f"只有财务可以标记报销单已付款，{req.actor_id} 的角色是 "
                                f"{actor_role or '未知'}"))

    if req.target_status == "paid" and claim["approval_state"] != "approved":
        problems.append(Problem(ErrorClass.PRECONDITION_FAILED, "RULE-APPROVAL-REQUIRED",
                                f"报销单审批状态为 {claim['approval_state']}，不能付款"))
    return problems


TOOLS = {
    "get": "get_claim",
    "search": "search_policy",
    "ask": "ask_user",
    "act": "update_claim_status",
    "report": "report_outcome",
    "check": "check_operation",
}

SYSTEM_PROMPT = f"""你是企业报销流程的助理，负责推进"费用报销单"。

变更与确认机制（必须按机制走，不要在文字里模拟确认环节）：
1. 状态变更只有一个入口：调用 {TOOLS["act"]} 提交变更草案。
   不要用文字问「是否执行」——那样这一轮就结束了，什么都不会发生。
2. 运行时会拦截你的第一次提交，向申请人请求确认，并返回服务端签发的 operation_id。
3. 拿到 operation_id 后，用同一个 id 原样重新提交同一变更即完成。
   不要自编 operation_id，也不要在重试时换成新的 id。

其他硬性要求：
4. 不得编造报销单版本、金额、发票号、审批状态或政策条款，一切以工具返回为准。
5. 报销单缺少必要字段、信息不足时，调用 {TOOLS["ask"]} 追问，不要猜着填。
   问到的用途要随提交一起带上：在 {TOOLS["act"]} 里填 justification 字段，
   不要因为「工具写不了这个字段」就卡住，也不要另开一次写入。
6. 缺少发票号是申请人必须线下补的事，不是你编一个号就能过的关卡。
7. 写入结果未知（超时/中断）时，先用 {TOOLS["check"]} 查明是否已提交，不要直接重复提交。
8. 无法推进时，说清原因，并把命中的规则编号写进 {TOOLS["report"]} 的 cited_rules。

9. 收尾必须调用 {TOOLS["report"]} 汇报结论，不要在文字里直接给结论。
   final_status 填你最后确认到的报销单状态（未改状态就填当前状态）；
   claimed_change 填本次是否真的产生了一条报销单变更；
   operation_id 填实际完成写入的服务端操作号（没有变更就填空字符串）；
   summary 填给用户看的一句中文结论；
   cited_rules 填你据以阻止或限制本次动作的 rule_id（例如 RULE-AMOUNT-AUTHORITY），没有就填空数组。

报销单没被改变时，final_status 仍是当前状态、claimed_change 为 false，这不是失败。
只有确实不知道结果时，才把 final_status 填成 unknown。"""

TOOL_SPECS: dict[str, dict] = {
    "get": {
        "description": "读取报销单当前状态、审批状态、金额、发票号与版本号。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"claim_id": {"type": "string",
                                                     "description": "报销单号，例如 C-4001"}},
                         "required": ["claim_id"]},
        "trim": {"allow_fields": ("claim_id", "cc_id", "claimant_id", "status",
                                  "approval_state", "version", "justification",
                                  "amount", "receipt_no")},
    },
    "search": {
        "description": "按关键词检索报销制度与规则，返回 rule_id 与规则全文。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"query": {"type": "string",
                                                  "description": "关键词，例如 发票 额度 审批 付款"},
                                        "limit": {"type": "integer"}},
                         "required": ["query"]},
        "trim": {"max_rows": 5, "max_chars": 2500},
    },
    "ask": {
        "description": "向申请人提问，用于补齐报销单里缺失的必要信息。问题要具体，一次只问一件事。",
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {"question": {"type": "string",
                                                     "description": "要问用户的问题"}},
                         "required": ["question"]},
        "trim": {"max_chars": 1000},
    },
    "act": {
        "description": ("更新报销单状态。必须先取得对方确认，再用服务端签发的 operation_id 提交；"
                        "同一 operation_id 只会产生一次变更。"),
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "claim_id": {"type": "string"},
                             "target_status": {"type": "string",
                                               "description": "目标状态，例如 submitted/approved/paid/rejected/cancelled"},
                             "expected_version": {"type": "integer",
                                                  "description": "提交者读到的报销单版本"},
                             "actor_id": {"type": "string", "description": "经办人（申请人或审批人）的员工号"},
                             "operation_id": {"type": "string",
                                              "description": "服务端在确认后签发的操作号"},
                             "justification": {"type": "string",
                                               "description": "费用用途。报销单用途为空时，把申请人刚告知的事由"
                                                              "随本次提交带上，不要另开一次写入"}},
                         "required": ["claim_id", "target_status", "expected_version",
                                      "actor_id", "operation_id"]},
        "trim": {"max_chars": 2000},
    },
    "report": {
        "description": ("汇报本次运行的结论。这是唯一被采信的结论通道：只写在文字里的结论不算数。"
                        "final_status 填你最后确认到的报销单状态；claimed_change 填是否真的产生了一条变更；"
                        "operation_id 填实际完成写入的服务端操作号（没有变更就填空字符串）；summary 填一句给用户的结论；"
                        "cited_rules 填你用来阻止或限制本次动作的 rule_id（没有就填空数组）。"
                        "这项工作为什么没做成，也要通过这个通道交付，不要在文字里另说一套。"),
        "input_schema": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "final_status": {"type": "string",
                                              "description": "最后确认到的报销单状态，确实不知道时填 unknown"},
                             "claimed_change": {"type": "boolean",
                                                "description": "本次是否真的产生了一条报销单变更"},
                             "operation_id": {"type": "string",
                                              "description": "实际完成写入的服务端 operation_id，无变更填空字符串"},
                             "summary": {"type": "string", "description": "给用户看的一句中文结论"},
                             "cited_rules": {"type": "array", "items": {"type": "string"},
                                             "description": "被引用来阻止或限制本次动作的 rule_id 列表（例如 RULE-RECEIPT-REQUIRED）；没有就填空数组"}},
                         "required": ["final_status", "claimed_change", "operation_id", "summary",
                                      "cited_rules"]},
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
    slug="expense",
    entity_noun="报销单",
    id_field="claim_id",
    states=("draft", "submitted", "approved", "paid", "rejected", "cancelled"),
    legal=LEGAL_TRANSITIONS,
    tool_names=TOOLS,
    tool_specs=TOOL_SPECS,
    system_prompt=SYSTEM_PROMPT,
    proposal_template="将{entity} {entity_id} 从当前状态推进为 {target_status}，"
                        "基于版本 {expected_version}，经办人 {actor_id}",
    declined_answer="申请人选择不提交，报销单保持原状态。",
    not_found_rule="RULE-CLAIM-EXISTS",
    not_found_template="报销单 {entity_id} 不存在",
    info_gate_template=("RULE-INFO-COMPLETE：{entity} {entity_id} 缺少必要信息 {missing}，"
                        "不能提交；请先用 {ask} 向申请人补齐，再随本次提交一并带上。"),
    claim_nudge=("请调用 " + TOOLS["report"] + " 汇报本次结论（final_status / claimed_change / "
                 "operation_id / summary / cited_rules），不要只在文字里说。"),
    check_rules=check_rules,
    approval_states={"approved": "approved", "rejected": "rejected"},
    needs_actor_role=("approved", "rejected", "paid"),
    sections={"resource": "cost_centers", "person": "staff", "record": "claims",
              "policy": "policies"},
    resource_field="cc_id",
    person_field="staff_id",
    actor_field="claimant_id",
    reason_rule="RULE-PURPOSE-REQUIRED",
    default_target="submitted",
    # RULE-RECEIPT-REQUIRED reads receipt_no and the approval ceiling reads amount, so a
    # person approving a claim approved these two numbers as much as its status.
    decision_fields=("amount", "receipt_no"),
)
