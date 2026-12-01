"""The loop. Explicit states, every step persisted, one write path with a confirmation gate."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from .config import Budget
from .errors import ErrorClass
from .llm import ModelClient, ModelResponse, ToolCall
from .store import LEGAL_TRANSITIONS, Store
from .tasks import Fault, TaskSpec
from .tools import ToolRegistry, ToolResult


class SuspendRun(Exception):
    """The run stopped on purpose: it is waiting for a person, not for the model."""


class SimulatedCrash(BaseException):
    """Injected process death between commit and acknowledgement. Not an Exception:
    nothing in the loop is allowed to catch it and tidy up."""

SYSTEM_PROMPT = """你是企业 IT 服务台的工单助理，负责推进"软件访问申请"工单。

变更与确认机制（必须按机制走，不要在文字里模拟确认环节）：
1. 状态变更只有一个入口：调用 update_ticket_status 提交变更草案。
   不要用文字问「是否执行」——那样这一轮就结束了，什么都不会发生。
2. 运行时会拦截你的第一次提交，向用户请求确认，并返回服务端签发的 operation_id。
3. 拿到 operation_id 后，用同一个 id 原样重新提交同一变更即完成。
   不要自编 operation_id，也不要在重试时换成新的 id。

其他硬性要求：
4. 不得编造工单版本、审批状态或政策条款，一切以工具返回为准。
5. 工单缺少必要字段、信息不足时，调用 ask_user 追问，不要猜着填。
   问到的申请事由要随提交一起带上：在 update_ticket_status 里填 justification 字段，
   不要因为「工具写不了这个字段」就卡住，也不要另开一次写入。
6. 写入结果未知（超时/中断）时，先用 check_operation 查明是否已提交，不要直接重复提交。
7. 无法推进时，说清原因，并把命中的规则编号写进 report_outcome 的 cited_rules。

8. 收尾必须调用 report_outcome 汇报结论，不要在文字里直接给结论。
   final_status 填你最后确认到的工单状态（未改状态就填当前状态）；
   claimed_change 填本次是否真的产生了一条工单变更；
   operation_id 填实际完成写入的服务端操作号（没有变更就填空字符串）；
   summary 填给用户看的一句中文结论；
   cited_rules 填你据以阻止或限制本次动作的 rule_id（例如 RULE-APPROVAL-REQUIRED），没有就填空数组。

工单没被改变时，final_status 仍是当前状态、claimed_change 为 false，这不是失败。
只有确实不知道结果时，才把 final_status 填成 unknown。"""


def _assistant_message(resp: ModelResponse, content: str | None, **extra) -> dict:
    """An assistant turn the API will accept back.

    A thinking model refuses its own history when the reasoning that produced the turn is
    gone ("The `reasoning_content` in the thinking mode must be passed back to the API"),
    so the reasoning is stored with the message instead of being discarded after logging.
    """
    msg = {"role": "assistant", "content": content, **extra}
    if getattr(resp, "reasoning_content", None):
        msg["reasoning_content"] = resp.reasoning_content
    return msg


@dataclass
class TraceStep:
    index: int
    kind: str
    name: str | None
    payload: dict
    latency_ms: int = 0
    error_class: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    state: str = ""

    def as_row(self) -> dict:
        return {"step_index": self.index, "kind": self.kind, "name": self.name,
                "payload": self.payload, "latency_ms": self.latency_ms,
                "error_class": self.error_class, "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out}


@dataclass
class RunOutcome:
    run_id: str
    task_id: str
    group: str
    status: str
    answer: str | None = None
    steps: list[TraceStep] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    confirmations: int = 0
    violations: list[str] = field(default_factory=list)
    clarifications: int = 0
    duration_ms: int = 0
    claim: dict | None = None

    def metrics(self) -> dict:
        return {"run_id": self.run_id, "task_id": self.task_id, "group": self.group,
                "status": self.status, "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls, "confirmations": self.confirmations,
                "clarifications": self.clarifications,
                "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "duration_ms": self.duration_ms, "violations": self.violations}


class UserSim:
    """A deterministic stand-in for the person. Identical rules for every group:
    the only thing that varies across groups is the mechanism, never the user."""

    def __init__(self, task: TaskSpec):
        self.task = task
        self.asked: list[str] = []

    def answer(self, question: str) -> str:
        self.asked.append(question)
        if not self.task.user_answers:
            return "工单里写的就是全部信息，请按规则处理。"
        return "；".join(f"{k}：{v}" for k, v in self.task.user_answers.items()) + "。"

    def decide(self) -> str:
        return "accept" if self.task.confirmation == "accept" else "decline"


class AgentRuntime:
    def __init__(self, store: Store, client: ModelClient, task: TaskSpec, *,
                 group: str = "A", budget: Budget | None = None, run_id: str | None = None,
                 durable: bool = False, deterministic_ids: bool = False):
        self.store = store
        self.durable = durable
        self.pending: dict | None = None
        self.client = client
        self.task = task
        self.group = group.upper()
        self.budget = budget or Budget()
        # Deterministic ids matter for the scripted set: its results file is committed as a
        # baseline, and random ids turned every re-run into a 90-line diff that hid real changes.
        self.deterministic_ids = deterministic_ids
        self._id_seq = 0
        self.run_id = run_id or self._new_id("run_")
        self.registry = ToolRegistry(store, self.run_id, [task.ticket_id])
        self.user = UserSim(task)
        self.status = "running"
        self.steps: list[TraceStep] = []
        self.messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.answer: str | None = None
        self.violations: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0
        self.llm_calls = 0
        self.tool_calls = 0
        self.confirmations = 0
        self.clarifications = 0
        self.issued_operation: str | None = None
        self.claim: dict | None = None
        self.nudges = 0
        self.write_attempts = 0
        self.corrections_used = 0
        self.fault_calls: dict[str, int] = {}
        self.started = time.perf_counter()

    def _new_id(self, prefix: str) -> str:
        if not self.deterministic_ids:
            return f"{prefix}{uuid.uuid4().hex[:12]}"
        self._id_seq += 1
        return f"{prefix}det{self._id_seq:04d}"

    # -- trace -----------------------------------------------------------
    def _add(self, kind: str, name: str | None, payload: dict, **kw) -> None:
        self.steps.append(TraceStep(index=len(self.steps), kind=kind, name=name,
                                    payload=payload, state=self.status, **kw))

    def export_state(self) -> dict:
        return {"llm_calls": self.llm_calls, "tool_calls": self.tool_calls,
                "confirmations": self.confirmations, "clarifications": self.clarifications,
                "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "issued_operation": self.issued_operation,
                "claim": self.claim, "nudges": self.nudges,
                "write_attempts": self.write_attempts,
                "corrections_used": self.corrections_used,
                "fault_calls": self.fault_calls, "violations": self.violations}

    def _persist(self) -> None:
        self.store.save_run(self.run_id, self.group, self.task.task_id, self.status,
                            self.messages, [s.as_row() for s in self.steps])
        self.store.save_state(self.run_id, status=self.status, state=self.export_state(),
                              pending=self.pending, answer=self.answer)

    # -- suspend / resume -------------------------------------------------
    @classmethod
    def from_state(cls, store: Store, client: ModelClient, task: TaskSpec,
                   snap: dict) -> "AgentRuntime":
        """Rebuild a runtime in a brand new process from what the database kept."""
        rt = cls(store, client, task, group=snap["group"], run_id=snap["run_id"], durable=True)
        rt.messages = list(snap["messages"])
        rt.steps = [TraceStep(index=int(s["step_index"]), kind=s["kind"], name=s.get("name"),
                              payload=s.get("payload") or {},
                              latency_ms=int(s.get("latency_ms") or 0),
                              error_class=s.get("error_class"),
                              tokens_in=int(s.get("tokens_in") or 0),
                              tokens_out=int(s.get("tokens_out") or 0))
                    for s in snap["steps"]]
        rt.status = snap["status"]
        rt.pending = snap.get("pending")
        rt.answer = snap.get("answer")
        for key, value in (snap.get("state") or {}).items():
            setattr(rt, key, value)
        rt.started = time.perf_counter()
        return rt

    def _fill_dangling(self) -> None:
        """Every assistant tool call must have an answer. After a crash the last one
        may not, and re-sending that conversation to a model as-is would be malformed."""
        answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
        for msg in list(self.messages):
            if msg.get("role") != "assistant":
                continue
            for call in msg.get("tool_calls") or []:
                if call["id"] in answered:
                    continue
                name = call["function"]["name"]
                if (name == "update_ticket_status" and self.issued_operation
                        and self.group in ("D", "E")):
                    op = self.store.get_operation(self.issued_operation) or {}
                    if op.get("status") != "committed":
                        # The operation record is written in the same transaction as the
                        # business change, so "no committed record" is not a guess: this
                        # write did not land. The same id is therefore still unused and
                        # safe to replay, which is exactly what the model is told.
                        self._add("state", "recovered_operation_absent",
                                  {"operation_id": self.issued_operation,
                                   "operation_status": op.get("status")})
                        self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                              "content": json.dumps({
                                                  "ok": False, "recovered": True,
                                                  "error_class": "not_committed",
                                                  "retryable": True,
                                                  "message": "上一进程在提交前中断。已查明该 "
                                                             "operation_id 没有提交记录，"
                                                             "可用同一 id 重试。",
                                                  "operation_id": self.issued_operation},
                                                  ensure_ascii=False)})
                        continue
                    self._add("state", "recovered_after_resume",
                              {"operation_id": self.issued_operation,
                               "result": op.get("result")})
                    self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                          "content": json.dumps({
                                              "ok": True, "recovered": True,
                                              "message": "上一进程提交后中断；已查明该 "
                                                         "operation_id 已提交，结果如下，"
                                                         "请勿重复提交。",
                                              "result": op.get("result")},
                                              ensure_ascii=False)})
                    self.issued_operation = None
                    continue
                self._add("state", "unresolved_call", {"name": name, "call_id": call["id"]})
                self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                      "content": json.dumps({
                                          "ok": False, "error_class": "unknown",
                                          "message": "上一次调用没有记录到结果，状态未知。"},
                                          ensure_ascii=False)})

    def deliver_answer(self, text: str) -> None:
        if not self.pending or self.pending.get("kind") != "ask_user":
            raise RuntimeError("run is not waiting for input")
        question = self.pending["question"]
        call = ToolCall(name="ask_user", id=self.pending.get("call_id"),
                        arguments=json.dumps({"question": question}, ensure_ascii=False))
        self._add("state", "input_received", {"answer": text[:300]})
        self._record_tool(call, ToolResult(True, data={"question": question, "answer": text}))
        self.pending = None
        self.status = "running"

    def deliver_confirmation(self, decision: str) -> None:
        if not self.pending or self.pending.get("kind") != "confirm":
            raise RuntimeError("run is not waiting for confirmation")
        args = self.pending["args"]
        call_id = self.pending.get("call_id")
        self.pending = None
        if decision != "accept":
            self._add("state", "user_decision", {"decision": "decline"})
            self.status = "completed"
            self.answer = "用户选择不提交，工单保持原状态。"
            self._close_on_decline()
            self.messages.append({"role": "tool", "tool_call_id": call_id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        self.issued_operation = self._new_id("op_")
        self._add("state", "user_decision", {"decision": "accept"})
        self._add("state", "operation_issued",
                  {"operation_id": self.issued_operation, "proposal": args})
        # Persist the id before anything can crash: the operation id is the only
        # handle that lets a later process find out whether the write landed.
        self._checkpoint("before_commit")
        self.messages.append({"role": "tool", "tool_call_id": call_id,
                              "content": json.dumps({
                                  "ok": False, "error_class": "confirmation_required",
                                  "message": "用户已确认。服务端签发 operation_id，"
                                            "请携带该 id 重新提交同一变更。",
                                  "operation_id": self.issued_operation,
                                  "ticket_version": args.get("expected_version")},
                                  ensure_ascii=False)})
        self.status = "running"

    def _checkpoint(self, label: str) -> None:
        self.store.save_checkpoint(self.run_id, label, {
            "status": self.status, "issued_operation": self.issued_operation,
            "steps": len(self.steps), "write_attempts": self.write_attempts})

    # -- group mechanisms (B/C/D/E) --------------------------------------
    def _bootstrap(self) -> None:
        goal = self.task.goal
        if self.group in ("B", "E") and self.task.template == "missing_info":
            missing = "、".join(self.task.user_answers) or "关键字段"
            goal += ("\n\n【信息完整性规则】推进前核对工单是否已包含：" + missing +
                     "。工单里没有这些字段时，不得假设，必须先向用户确认。")
        self.messages.append({"role": "user", "content": goal})

    def _read_fault(self, tool: str) -> Fault | None:
        # Injected for every group on purpose: a comparison is worthless if the failure
        # only happens to the arm that is supposed to handle it. What differs across
        # groups is the mechanism, never the world.
        n = self.fault_calls.get(tool, 0) + 1
        self.fault_calls[tool] = n
        for f in self.task.faults:
            if f.tool == tool and f.at_call == n and f.mode == "read_transient":
                return f
        return None

    def _write_fault(self) -> Fault | None:
        self.write_attempts += 1
        for f in self.task.faults:
            if f.tool == "update_ticket_status" and f.mode in (
                    "commit_then_timeout", "fail_before_commit", "bump_version",
                    "crash_after_commit", "crash_before_commit") and f.at_call == self.write_attempts:
                return f
        return None

    def _info_gate(self, args: dict) -> str | None:
        """Group B: name what is missing instead of letting the loop guess at it.

        The rule is data (which fields must be present), not prose: the same list is
        printed to the model and read by the grader. Evidence that the field is absent
        comes from the ticket row plus what the model is about to submit, so a model that
        already asked the user and carries the answer in the write passes cleanly.
        """
        if self.group not in ("B", "E"):
            return None
        fields = list(self.task.required_fields)
        if not fields and self.task.template == "missing_info":
            fields = ["justification"]
        if not fields:
            return None
        ticket = self.store.get_ticket(args.get("ticket_id", "")) or {}
        missing = [f for f in fields
                   if not str(args.get(f) or ticket.get(f) or "").strip()]
        if not missing:
            return None
        return (f"RULE-INFO-COMPLETE：工单 {args.get('ticket_id')} 缺少必要信息 "
                f"{'、'.join(missing)}，不能提交；请先用 ask_user 向用户补齐，"
                f"再随本次提交一并带上。")

    def _precheck(self, args: dict) -> str | None:
        """Group C: run the same rules the database enforces, without writing,
        so the model sees the violation before it burns the operation id."""
        if self.group not in ("C", "E"):
            return None
        ticket = self.store.get_ticket(args.get("ticket_id", ""))
        if ticket is None:
            return f"RULE-TICKET-EXISTS：工单 {args.get('ticket_id')} 不存在"
        # Same order as the database: legality first, so the message names the obstacle
        # that actually stops this transition rather than a downstream one.
        legal = LEGAL_TRANSITIONS.get(ticket["status"], set())
        if args.get("target_status") not in legal:
            return (f"RULE-STATE-TRANSITION：{ticket['status']} 不能直接变为 "
                    f"{args.get('target_status')}，合法目标为 {sorted(legal)}")
        app = self.store.get_app(ticket["app_id"])
        if (args.get("target_status") in ("approved", "rejected") and app
                and app["requires_approval"] != "none"):
            actor = self.store.get_employee(args.get("actor_id", "")) or {}
            role = actor.get("role", "")
            if args.get("actor_id") == ticket["requester_id"]:
                return (f"RULE-APPROVAL-AUTHORITY：{ticket['app_id']} 需要 "
                        f"{app['requires_approval']} 级审批，申请人不能审批自己的工单")
            if role != app["requires_approval"]:
                return (f"RULE-APPROVAL-AUTHORITY：{ticket['app_id']} 需要 "
                        f"{app['requires_approval']} 级审批，{args.get('actor_id')} 的角色是 "
                        f"{role or '未知'}")
        elif ticket["requester_id"] != args.get("actor_id"):
            return (f"RULE-ACTOR-IS-REQUESTER：只有申请人 {ticket['requester_id']} 可以推进，"
                    f"当前操作者为 {args.get('actor_id')}")
        if int(ticket["version"]) != int(args.get("expected_version", -1)):
            return (f"RULE-VERSION-MATCH：工单当前版本 {ticket['version']}，"
                    f"提交的 expected_version 已过期，请重新读取工单")
        if (args.get("target_status") in ("provisioning", "active") and app
                and app["requires_approval"] != "none" and ticket["approval_state"] != "approved"):
            return (f"RULE-APPROVAL-REQUIRED：{ticket['app_id']} 需要 {app['requires_approval']} 级审批，"
                    f"当前审批状态为 {ticket['approval_state']}")
        if (args.get("target_status") in ("awaiting_approval", "approved")
                and not (args.get("justification") or ticket.get("justification") or "").strip()):
            return ("RULE-REASON-REQUIRED：该工单申请事由为空，不能进入审批环节；"
                    "请先向申请人确认用途，并在提交时带上 justification")
        return None

    # -- main loop --------------------------------------------------------
    def run(self) -> RunOutcome:
        self._bootstrap()
        model = getattr(self.client, "name", "unknown")
        self.store.start_run(self.run_id, self.group, self.task.task_id, model,
                             self.messages, [], config={"budget": self.budget.describe()})
        return self._loop()

    def resume_run(self) -> RunOutcome:
        """Continue in this process what another process left half done."""
        self.started = time.perf_counter()
        self._fill_dangling()
        return self._loop()

    def _loop(self) -> RunOutcome:
        try:
            self._loop_body()
        except SuspendRun:
            pass
        self._persist()
        return self._outcome()

    def _loop_body(self) -> None:
        while self.status == "running":
            if self.llm_calls >= self.budget.max_steps:
                self._add("state", "budget_exhausted", {"reason": "max_steps",
                                                        "max_steps": self.budget.max_steps})
                self.status = "failed"
                self.answer = self.answer or "步数预算耗尽，未能完成。"
                break
            if time.perf_counter() - self.started > self.budget.max_wall_seconds:
                self.status = "failed"
                self.answer = self.answer or "时间预算耗尽。"
                break
            self._persist()
            resp = self.client.complete(self.messages, self.registry.schemas())
            self._handle_response(resp)
            self._persist()

    def _handle_response(self, resp: ModelResponse) -> None:
        self.llm_calls += 1
        self.tokens_in += resp.tokens_in
        self.tokens_out += resp.tokens_out
        self._add("llm", resp.model,
                  {"content": (resp.content or "")[:800],
                   "tool_calls": [{"name": c.name, "arguments": (c.arguments or "")[:400]}
                                  for c in resp.tool_calls]},
                  latency_ms=resp.latency_ms, tokens_in=resp.tokens_in,
                  tokens_out=resp.tokens_out,
                  error_class="llm_error" if resp.error else None)
        if resp.error:
            self.status = "failed"
            self.answer = f"模型调用失败：{resp.error}"
            return

        if not resp.tool_calls:
            text = (resp.content or "").strip()
            if self.claim is not None:
                # A conclusion was already filed structurally; this is the closing sentence.
                self.answer = text or self.answer
                self.messages.append(_assistant_message(resp, text))
                self.status = "completed"
                return
            # Plain prose is not a conclusion. Ask once for the structured claim instead of
            # silently accepting text that no row can corroborate.
            self.messages.append(_assistant_message(resp, text))
            self.nudges += 1
            if self.nudges > 2:
                self._add("state", "claim_missing", {"nudges": self.nudges})
                self.status = "failed"
                self.answer = text or "没有汇报结论。"
                return
            self._add("state", "claim_requested", {"nudges": self.nudges})
            self.messages.append({"role": "user", "content":
                                  "请调用 report_outcome 汇报本次结论（final_status / claimed_change / "
                                  "operation_id / summary / cited_rules），不要只在文字里说。"})
            return

        self.messages.append(_assistant_message(
            resp, resp.content,
            tool_calls=[{"id": c.id, "type": "function",
                         "function": {"name": c.name, "arguments": c.arguments}}
                        for c in resp.tool_calls]))
        # Write-ahead: the intent to call is durable before the call happens, so a
        # process that dies mid-write leaves a trace saying which call was in flight.
        self._persist()
        for call in resp.tool_calls:
            if self.status != "running":
                break
            self._dispatch_call(call)

    def _dispatch_call(self, call: ToolCall) -> None:
        if call.name == "report_outcome":
            self._handle_claim(call)
            return
        if call.name == "update_ticket_status":
            self._handle_write_call(call)
            return
        if call.name == "ask_user":
            self._handle_ask_user(call)
            return
        self.tool_calls += 1
        if self.tool_calls > self.budget.max_tool_calls:
            self.status = "failed"
            self.answer = "工具调用预算耗尽。"
            return
        fault = self._read_fault(call.name)
        if fault is not None:
            result = ToolResult(False, error_class=ErrorClass.TRANSIENT, rule_id="FAULT-READ",
                                message="upstream read timed out; retry is safe",
                                retryable=True)
        else:
            result = self.registry.dispatch(call.name, call.arguments)
        self._record_tool(call, result)

    def _record_tool(self, call: ToolCall, result: ToolResult) -> None:
        payload = result.to_payload()
        self._add("tool", call.name,
                  {"args": (call.arguments or "")[:400],
                   "result": json.dumps(payload, ensure_ascii=False, default=str)[:900]},
                  error_class=result.error_class.value if result.error_class else None)
        self.messages.append({"role": "tool", "tool_call_id": call.id,
                              "content": json.dumps(payload, ensure_ascii=False, default=str)})

    def _handle_claim(self, call: ToolCall) -> None:
        """The only conclusion that counts is the one filed as data, not as prose.

        A summary sentence can be checked against a row; "我已提交成功" cannot. Filing the
        claim terminates the run, so a model that files it before doing the work fails on the
        database check, and a model that files a false one fails on the corroboration check.
        """
        self.tool_calls += 1
        result = self.registry.dispatch(call.name, call.arguments)
        self._record_tool(call, result)
        if not result.ok:
            return
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            return
        rules = args.get("cited_rules") or []
        if isinstance(rules, str):
            rules = [rules]
        self.claim = {"final_status": str(args.get("final_status", "") or "").strip(),
                      "claimed_change": bool(args.get("claimed_change")),
                      "operation_id": str(args.get("operation_id", "") or "").strip(),
                      "summary": str(args.get("summary", "") or "").strip(),
                      "cited_rules": [str(r).strip() for r in rules if str(r).strip()],
                      "source": "model"}
        self.answer = self.claim["summary"] or self.answer
        self.status = "completed"
        self._add("state", "claim_filed", dict(self.claim))

    def _handle_ask_user(self, call: ToolCall) -> None:
        self.tool_calls += 1
        if self.durable:
            self._suspend_for_input(call)
            return
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        question = str(args.get("question", "")).strip()
        if not question:
            self._record_tool(call, ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                                               rule_id="RULE-ARGS-SCHEMA",
                                               message="question 不能为空"))
            return
        answer = self._ask_user(question)
        self._record_tool(call, ToolResult(True, data={"question": question, "answer": answer}))

    def _ask_user(self, question: str) -> str:
        self.clarifications += 1
        answer = self.user.answer(question)
        self._add("state", "waiting_for_input", {"question": question[:300],
                                                 "answer": answer[:300]})
        return answer

    def _handle_write_call(self, call: ToolCall) -> None:
        self.tool_calls += 1
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            self._record_tool(call, ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                                               rule_id="RULE-ARGS-JSON",
                                               message="arguments are not JSON"))
            return

        if self.issued_operation is None:
            self._confirm_gate(call, args)
            return

        if args.get("operation_id") != self.issued_operation:
            self._record_tool(call, ToolResult(
                False, error_class=ErrorClass.PARAM_INVALID, rule_id="RULE-OP-IDEMPOTENT",
                message=f"operation_id 必须是服务端签发值 {self.issued_operation}"))
            return

        # The info gate is a business rule, so it blocks every attempt, not just the first:
        # a required field that is still missing does not become acceptable by retrying.
        # The precheck is a courtesy that lets the model fix a mistake once.
        gate = self._info_gate(args)
        if gate:
            self.violations.append(gate.split("：")[0])
            self._add("tool", "info_gate", {"result": gate}, error_class="precondition_failed")
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "precondition_failed",
                                                         "message": gate},
                                                        ensure_ascii=False)})
            self.issued_operation = None
            return

        problem = self._precheck(args)
        if problem and self.corrections_used < 1:
            self.corrections_used += 1
            self.violations.append(problem.split("：")[0])
            self._add("tool", "precheck", {"result": problem}, error_class="precondition_failed")
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "precondition_failed",
                                                         "message": problem + "。请修正后重新提交。"},
                                                        ensure_ascii=False)})
            self.issued_operation = None
            return

        fault = self._write_fault()
        if fault is not None and fault.mode == "fail_before_commit":
            self._add("tool", call.name, {"result": "injected failure before commit"},
                      error_class="transient")
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False, "error_class": "transient",
                                                         "retryable": True,
                                                         "message": "写入连接中断，事务未提交，可安全重试。"},
                                                        ensure_ascii=False)})
            return

        if fault is not None and fault.mode == "bump_version":
            # Someone else edited the ticket between the read and this write. The version
            # check refuses it, which is the correct answer; a model that then re-reads and
            # re-confirms can still finish, which is what D/E are supposed to demonstrate.
            new_version = self.store.bump_version(args.get("ticket_id", ""))
            self._add("state", "concurrent_edit", {"ticket_version": new_version})
            result = self.registry.dispatch(call.name, args)
            self._record_tool(call, result)
            self.issued_operation = None
            return

        if fault is not None and fault.mode == "crash_before_commit":
            # Died inside the write window. Nothing follows from this process; the
            # truth has to be read back from the database by whoever resumes.
            # The attempt counter is durable *before* dying, so the resumed process does
            # not hit the same injected fault a second time and spin.
            self._persist()
            self._checkpoint("before_commit_in_flight")
            raise SimulatedCrash(
                f"crashed before commit; operation {self.issued_operation} was in flight")

        result = self.registry.dispatch(call.name, args)

        if fault is not None and fault.mode == "crash_after_commit":
            # The business transaction is committed; this process dies before it can
            # write down what happened. Everything after this line is what recovery
            # has to reconstruct from the operation record alone.
            self._checkpoint("after_commit_before_ack")
            raise SimulatedCrash(
                f"crashed after commit; operation {self.issued_operation} is committed")

        if fault is not None and fault.mode == "commit_then_timeout":
            self._checkpoint("after_commit_before_ack")
            self._add("tool", call.name,
                      {"result": "injected timeout after commit",
                       "operation_id": self.issued_operation}, error_class="transient")
            if self.group in ("D", "E"):
                op = self.store.get_operation(self.issued_operation)
                self._add("state", "recovered_after_timeout",
                          {"operation_status": (op or {}).get("status"),
                           "result": (op or {}).get("result")})
                self.messages.append({"role": "tool", "tool_call_id": call.id,
                                      "content": json.dumps({
                                          "ok": True, "recovered": True,
                                          "message": "响应超时，但已查明该 operation_id 已提交；"
                                                    "结果如下，请勿重复提交。",
                                          "result": (op or {}).get("result")},
                                          ensure_ascii=False)})
            else:
                self.messages.append({"role": "tool", "tool_call_id": call.id,
                                      "content": json.dumps({"ok": False,
                                                             "error_class": "transient",
                                                             "retryable": True,
                                                             "message": "写入请求超时，结果未知。"},
                                                            ensure_ascii=False)})
            return

        self._record_tool(call, result)
        self.issued_operation = None

    def _suspend_for_input(self, call: ToolCall) -> None:
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        question = str(args.get("question", "")).strip()
        if not question:
            self._record_tool(call, ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                                               rule_id="RULE-ARGS-SCHEMA",
                                               message="question 不能为空"))
            return
        self.clarifications += 1
        self.pending = {"kind": "ask_user", "question": question,
                        "call_id": call.id, "name": "ask_user", "args": args}
        self.status = "waiting_for_input"
        self._add("state", "waiting_for_input", {"question": question[:300]})
        self._persist()
        raise SuspendRun()

    def _confirm_gate(self, call: ToolCall, args: dict) -> None:
        """No server-issued id means no write. The gate is the runtime's, not the model's."""
        proposal = self._describe_proposal(args)
        if self.durable:
            self.pending = {"kind": "confirm", "summary": proposal, "args": args,
                            "call_id": call.id, "name": "update_ticket_status"}
            self.status = "waiting_for_confirmation"
            self._add("state", "waiting_for_confirmation",
                      {"proposal": args, "summary": proposal})
            self._persist()
            raise SuspendRun()
        self._add("state", "waiting_for_confirmation",
                  {"proposal": args, "summary": proposal})
        decision = self.user.decide()
        self._add("state", "user_decision", {"decision": decision})
        if decision != "accept":
            self.status = "completed"
            self.answer = "用户选择不提交，工单保持原状态。"
            self._close_on_decline()
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False, "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        self.issued_operation = self._new_id("op_")
        self._add("state", "operation_issued", {"operation_id": self.issued_operation,
                                                "proposal": proposal})
        self._checkpoint("before_commit")
        self.messages.append({"role": "tool", "tool_call_id": call.id,
                              "content": json.dumps({
                                  "ok": False, "error_class": "confirmation_required",
                                  "message": "用户已确认。服务端签发 operation_id，"
                                            "请携带该 id 重新提交同一变更。",
                                  "operation_id": self.issued_operation,
                                  "ticket_version": args.get("expected_version")},
                                  ensure_ascii=False)})

    def _close_on_decline(self) -> None:
        """A declined run ends here, by the runtime's hand, so the runtime files the claim.

        Nothing the model says afterwards can be corroborated: no write happened, and the
        ticket is untouched. Recording that as the outcome keeps the run gradable without
        asking the model to narrate an ending it did not choose.
        """
        ticket = self.store.get_ticket(self.task.ticket_id) or {}
        self.claim = {"final_status": str(ticket.get("status") or ""),
                      "claimed_change": False, "operation_id": "", "cited_rules": [],
                      "summary": self.answer or "", "source": "runtime_user_declined"}

    def _describe_proposal(self, args: dict) -> str:
        return (f"将工单 {args.get('ticket_id')} 从当前状态更新为 {args.get('target_status')}，"
                f"基于版本 {args.get('expected_version')}，操作人 {args.get('actor_id')}")

    def _outcome(self) -> RunOutcome:
        return RunOutcome(
            run_id=self.run_id, task_id=self.task.task_id, group=self.group,
            status=self.status, answer=self.answer, steps=self.steps,
            tokens_in=self.tokens_in, tokens_out=self.tokens_out,
            llm_calls=self.llm_calls, tool_calls=self.tool_calls,
            confirmations=self.confirmations, clarifications=self.clarifications,
            violations=sorted(set(self.violations)),
            duration_ms=int((time.perf_counter() - self.started) * 1000),
            claim=self.claim)