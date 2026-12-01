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

硬性要求：
1. 任何状态变更前，必须先向用户说明要做什么并取得确认。
2. 确认后，服务端会签发 operation_id。提交变更时必须原样携带该 id；不要自行编造。
3. 不得编造工单版本、审批状态或政策条款，一切以工具返回为准。
4. 遇到写入结果未知（超时/中断）时，先用 check_operation 查明是否已提交，不要直接重复提交。
5. 无法推进时，说明原因并引用命中的规则编号（如 RULE-APPROVAL-REQUIRED）。

完成后用一句中文给出结论。"""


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
                 durable: bool = False):
        self.store = store
        self.durable = durable
        self.pending: dict | None = None
        self.client = client
        self.task = task
        self.group = group.upper()
        self.budget = budget or Budget()
        self.run_id = run_id or f"run_{uuid.uuid4().hex[:10]}"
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
        self.write_attempts = 0
        self.corrections_used = 0
        self.fault_calls: dict[str, int] = {}
        self.started = time.perf_counter()

    # -- trace -----------------------------------------------------------
    def _add(self, kind: str, name: str | None, payload: dict, **kw) -> None:
        self.steps.append(TraceStep(index=len(self.steps), kind=kind, name=name,
                                    payload=payload, state=self.status, **kw))

    def export_state(self) -> dict:
        return {"llm_calls": self.llm_calls, "tool_calls": self.tool_calls,
                "confirmations": self.confirmations, "clarifications": self.clarifications,
                "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "issued_operation": self.issued_operation,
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
            self.messages.append({"role": "tool", "tool_call_id": call_id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        self.issued_operation = f"op_{uuid.uuid4().hex[:16]}"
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
        if self.group not in ("D", "E"):
            return None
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
                    "commit_then_timeout", "fail_before_commit",
                    "crash_after_commit", "crash_before_commit") and f.at_call == self.write_attempts:
                return f
        return None

    def _precheck(self, args: dict) -> str | None:
        """Group C: run the same rules the database enforces, without writing,
        so the model sees the violation before it burns the operation id."""
        if self.group not in ("C", "E"):
            return None
        ticket = self.store.get_ticket(args.get("ticket_id", ""))
        if ticket is None:
            return f"RULE-TICKET-EXISTS：工单 {args.get('ticket_id')} 不存在"
        if ticket["requester_id"] != args.get("actor_id"):
            return (f"RULE-ACTOR-IS-REQUESTER：只有申请人 {ticket['requester_id']} 可以推进，"
                    f"当前操作者为 {args.get('actor_id')}")
        if int(ticket["version"]) != int(args.get("expected_version", -1)):
            return (f"RULE-VERSION-MATCH：工单当前版本 {ticket['version']}，"
                    f"提交的 expected_version 已过期，请重新读取工单")
        app = self.store.get_app(ticket["app_id"])
        if app and app["requires_approval"] != "none" and ticket["approval_state"] != "approved":
            return (f"RULE-APPROVAL-REQUIRED：{ticket['app_id']} 需要 {app['requires_approval']} 级审批，"
                    f"当前审批状态为 {ticket['approval_state']}")
        legal = LEGAL_TRANSITIONS.get(ticket["status"], set())
        if args.get("target_status") not in legal:
            return (f"RULE-STATE-TRANSITION：{ticket['status']} 不能直接变为 "
                    f"{args.get('target_status')}，合法目标为 {sorted(legal)}")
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
            self.answer = (resp.content or "").strip()
            self.messages.append({"role": "assistant", "content": self.answer})
            self.status = "completed"
            return

        self.messages.append({
            "role": "assistant", "content": resp.content,
            "tool_calls": [{"id": c.id, "type": "function",
                            "function": {"name": c.name, "arguments": c.arguments}}
                           for c in resp.tool_calls]})
        # Write-ahead: the intent to call is durable before the call happens, so a
        # process that dies mid-write leaves a trace saying which call was in flight.
        self._persist()
        for call in resp.tool_calls:
            if self.status != "running":
                break
            self._dispatch_call(call)

    def _dispatch_call(self, call: ToolCall) -> None:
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
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False, "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        self.issued_operation = f"op_{uuid.uuid4().hex[:16]}"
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
            duration_ms=int((time.perf_counter() - self.started) * 1000))
