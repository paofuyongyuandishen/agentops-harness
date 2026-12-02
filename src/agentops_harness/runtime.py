"""The loop. Explicit states, every step persisted, one write path with a confirmation gate."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from .config import Budget
from .domain import WriteRequest
from .errors import DomainError, ErrorClass
from .llm import ModelClient, ModelResponse, ToolCall
from .ports import LedgerWorld
from .tasks import Fault, TaskSpec
from .tools import ToolRegistry, ToolResult


class SuspendRun(Exception):
    """The run stopped on purpose: it is waiting for a person, not for the model."""


class SimulatedCrash(BaseException):
    """Injected process death between commit and acknowledgement. Not an Exception:
    nothing in the loop is allowed to catch it and tidy up."""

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
    truncated_calls: int = 0

    def metrics(self) -> dict:
        return {"run_id": self.run_id, "task_id": self.task_id, "group": self.group,
                "status": self.status, "llm_calls": self.llm_calls,
                "tool_calls": self.tool_calls, "confirmations": self.confirmations,
                "clarifications": self.clarifications,
                "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "duration_ms": self.duration_ms, "violations": self.violations,
                "truncated_calls": self.truncated_calls}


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
    def __init__(self, store: LedgerWorld, client: ModelClient, task: TaskSpec, *,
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
        # The business this store is bound to: its words, its tool names, its rules.
        self.domain = store.domain
        self.registry = ToolRegistry(store, self.run_id, [task.ticket_id])
        self.user = UserSim(task)
        self.status = "running"
        self.steps: list[TraceStep] = []
        self.messages: list[dict] = [{"role": "system", "content": self.domain.system_prompt}]
        self.answer: str | None = None
        self.violations: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0
        self.llm_calls = 0
        self.truncated_calls = 0
        self.tool_calls = 0
        self.confirmations = 0
        self.clarifications = 0
        self.issued_operation: str | None = None
        # The version the runtime read from the record at the moment the person agreed.
        # The number a model sends is a claim about the record; this one is a reading. They
        # are compared on submit, because a claim cannot tell whether the record moved.
        self.held_version: int | None = None
        # The facts the person actually approved: status, approval state, actor and whatever
        # else this business's rules read. A counter says only that the row moved; these say
        # whether what the person agreed to still holds. Both are read at the same instant.
        self.held_facts: dict | None = None
        self.confirmed_proposal: dict | None = None
        self.claim: dict | None = None
        self.nudges = 0
        self.write_attempts = 0
        self.corrections_used = 0
        self.fault_calls: dict[str, int] = {}
        # Wall clock the run has actually spent running, carried across process boundaries.
        # A resumed run does not get a fresh ceiling just because it got a fresh interpreter.
        self.wall_used_ms = 0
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
                # A count that vanishes on resume makes a report say the run wasted nothing.
                "truncated_calls": self.truncated_calls,
                "wall_used_ms": self.wall_used_ms,
                "issued_operation": self.issued_operation,
                "confirmed_proposal": self.confirmed_proposal,
                "held_version": self.held_version,
                "held_facts": self.held_facts,
                "claim": self.claim, "nudges": self.nudges,
                "write_attempts": self.write_attempts,
                "corrections_used": self.corrections_used,
                "fault_calls": self.fault_calls, "violations": self.violations}

    def _bank_wall_time(self) -> None:
        now = time.perf_counter()
        self.wall_used_ms += int((now - self.started) * 1000)
        self.started = now

    def _persist(self) -> None:
        """Write the run's whole state as one row-and-steps moment.

        Messages, counters, the pending decision and the step log used to be saved by
        different statements. A process that died between them left a run whose halves
        disagreed, and the resume picked whichever half it read first. One transaction means
        the only states a later process can find are ones this one actually was in.
        """
        self._bank_wall_time()
        self.store.save_snapshot(self.run_id, self.group, self.task.task_id, self.status,
                                 self.messages, [s.as_row() for s in self.steps],
                                 self.export_state(), pending=self.pending, answer=self.answer)

    # -- suspend / resume -------------------------------------------------
    @classmethod
    def from_state(cls, store: LedgerWorld, client: ModelClient, task: TaskSpec,
                   snap: dict) -> "AgentRuntime":
        """Rebuild a runtime in a brand new process from what the database kept."""
        # The budget is read back from the run, not defaulted: whatever ceiling the first
        # process started under is the ceiling this one has to hold the run to.
        budget = Budget.from_dict((snap.get("config") or {}).get("budget"))
        rt = cls(store, client, task, group=snap["group"], run_id=snap["run_id"],
                 budget=budget, durable=True)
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
        rt.registry.held_version = rt.held_version
        rt.registry.held_facts = rt.held_facts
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
                if (name == self.domain.tool_names["act"] and self.issued_operation
                        and (self.group in ("D", "E") or self.status == "waiting_for_reconciliation"
                             or getattr(self.store, "operation_absence_is_final", False) is not True)):
                    try:
                        args = json.loads(call["function"]["arguments"])
                    except (TypeError, ValueError):
                        args = None
                    if (isinstance(args, dict)
                            and args.get("operation_id") == self.issued_operation):
                        if not self._reconcile_dangling_write(call["id"]):
                            return
                        continue
                self._add("state", "unresolved_call", {"name": name, "call_id": call["id"]})
                self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                      "content": json.dumps({
                                          "ok": False, "error_class": "unknown",
                                          "message": "上一次调用没有记录到结果，状态未知。"},
                                          ensure_ascii=False)})

    def _reconcile_dangling_write(self, call_id: str) -> bool:
        operation_id = self.issued_operation
        try:
            op = self.store.get_operation(operation_id)
        except (DomainError, OSError):
            op = {}  # Unavailable, distinct from an authoritative absence.

        if op and op.get("operation_id") == operation_id and op.get("status") == "committed":
            payload = {"ok": True, "result": op.get("result"),
                       "message": "已查明该操作已提交，请勿重复提交。"}
            event = "recovered_after_resume"
            self._clear_confirmation()
        elif op and op.get("operation_id") == operation_id and op.get("status") == "failed":
            payload = {**(op.get("error") or {}), "ok": False, "retryable": False}
            event = "recovered_operation_failed"
            self._clear_confirmation()
        elif op is None and getattr(self.store, "operation_absence_is_final", False) is True:
            payload = {"ok": False, "error_class": "not_committed", "retryable": True,
                       "message": "已查明该操作未提交，可用同一 ID 重试。"}
            event = "recovered_operation_absent"
        else:
            self._wait_for_reconciliation()
            return False

        self.status = "running"
        self.answer = None
        self._add("state", event, {"operation_id": operation_id,
                                  "operation_status": (op or {}).get("status"),
                                  "result": payload.get("result")})
        self.messages.append({"role": "tool", "tool_call_id": call_id,
                              "content": json.dumps({**payload, "recovered": True,
                                                     "operation_id": operation_id},
                                                    ensure_ascii=False)})
        return True

    def _wait_for_reconciliation(self) -> None:
        if self.status != "waiting_for_reconciliation":
            self.status = "waiting_for_reconciliation"
            self.answer = "写入结果未知，请人工核对。可重新查询原操作。"
            self._add("state", "waiting_for_reconciliation", {"operation_id": self.issued_operation})

    def deliver_answer(self, text: str) -> None:
        if not self.pending or self.pending.get("kind") != "ask_user":
            raise RuntimeError("run is not waiting for input")
        question = self.pending["question"]
        call = ToolCall(name=self.domain.tool_names["ask"], id=self.pending.get("call_id"),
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
            self.answer = self.domain.declined_answer
            self._close_on_decline()
            self.messages.append({"role": "tool", "tool_call_id": call_id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        held = self._hold_decision(args)
        self.issued_operation = self._new_id("op_")
        self.confirmed_proposal = self._proposal_args(args)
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
                                  # The version the write will be checked against: the one
                                  # the runtime read, not the one the model reported.
                                  "record_version": held if held is not None
                                                    else args.get("expected_version")},
                                  ensure_ascii=False)})
        self.status = "running"
        self._persist()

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
            if f.tool == self.domain.tool_names["act"] and f.mode in (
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
        record_id = str(args.get(self.domain.id_field, ""))
        record = self.store.get_record(record_id) or {}
        missing = [f for f in fields
                   if not str(args.get(f) or record.get(f) or "").strip()]
        if not missing:
            return None
        return self.domain.info_gate(args, missing)

    def _precheck(self, args: dict) -> str | None:
        """Group C: run the same rules the database enforces, without writing,
        so the model sees the violation before it burns the operation id.

        The rules themselves live in the domain (store.domain.rules), not here. This used to be a
        second copy, and the two had drifted: it checked version last, so a stale read
        came back as RULE-STATE-TRANSITION and the model went off to change the target
        status when all it had to do was re-read the ticket. Calling the database's own
        function is the only way a courtesy check stays a courtesy and not a decoy.
        """
        if self.group not in ("C", "E"):
            return None
        record = self.store.get_record(str(args.get(self.domain.id_field, "")))
        resource = (self.store.get_resource(record["resource_id"])
                    if record else None)
        actor = (self.store.get_person(str(args.get("actor_id") or "")) or {}) \
            if resource else {}
        try:
            expected_version = int(args.get("expected_version", -1))
        except (TypeError, ValueError):
            expected_version = -1
        req = WriteRequest(
            operation_id=str(args.get("operation_id") or ""),
            run_id=self.run_id,
            entity_id=str(args.get(self.domain.id_field) or ""),
            target_status=str(args.get("target_status") or ""),
            expected_version=expected_version,
            actor_id=str(args.get("actor_id") or ""),
            justification=str(args.get("justification") or ""),
            held_version=self.held_version,
            held_facts=self.held_facts,
        )
        problems = self.domain.rules(record, resource, actor.get("role", ""), req)
        if not problems:
            return None
        first = problems[0]
        return f"{first.rule_id}：{first.message}"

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

    def _spent_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def _elapsed_seconds(self) -> float:
        return self.wall_used_ms / 1000 + (time.perf_counter() - self.started)

    def _check_budget(self) -> bool:
        """Stop before spending more, and name the ceiling that stopped the run.

        Steps and tool calls were checked here from the start; tokens never were, so a run
        with a 1,000-token allowance happily made fifty model calls and reported "steps
        exhausted" -- a true sentence about the wrong ceiling, which is worse than no sentence.
        """
        if self.llm_calls >= self.budget.max_steps:
            self._add("state", "budget_exhausted", {"reason": "max_steps",
                                                    "max_steps": self.budget.max_steps})
            self.status = "failed"
            self.answer = self.answer or "步数预算耗尽，未能完成。"
            return False
        if self._spent_tokens() >= self.budget.max_tokens:
            self._add("state", "budget_exhausted", {"reason": "max_tokens",
                                                    "max_tokens": self.budget.max_tokens,
                                                    "tokens_used": self._spent_tokens()})
            self.status = "failed"
            self.answer = self.answer or (f"token 预算耗尽（已用 {self._spent_tokens()}，"
                                          f"上限 {self.budget.max_tokens}），未能完成。")
            return False
        if self._elapsed_seconds() > self.budget.max_wall_seconds:
            self._add("state", "budget_exhausted", {"reason": "max_wall_seconds",
                                                    "max_wall_seconds":
                                                        self.budget.max_wall_seconds})
            self.status = "failed"
            self.answer = self.answer or "时间预算耗尽。"
            return False
        return True

    def _loop_body(self) -> None:
        while self.status == "running":
            if not self._check_budget():
                break
            self._persist()
            resp = self.client.complete(self.messages, self.registry.schemas())
            self._handle_response(resp)
            self._persist()

    def _handle_response(self, resp: ModelResponse) -> None:
        self.llm_calls += 1
        if resp.truncated:
            # Counted, not failed: the budget cut the reply off, which says nothing about the
            # model's judgement. A comparison that scores it as a model error is measuring the
            # request we sent, not the model we meant to measure.
            self.truncated_calls += 1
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
        # The reply just accounted for can itself be the last thing the allowance affords. A
        # reply that finished the run (filed the claim, took the decision) still finishes it:
        # the tokens are already spent, and failing a conclusion that was already reached
        # would only throw away what the run paid for.
        budget_stop = not self._check_budget()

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
            self.messages.append({"role": "user", "content": self.domain.claim_nudge})
            return

        if budget_stop and self.status == "running":
            # Do not dispatch: the answer was paid for, the actions it asks for were not.
            self.messages.append(_assistant_message(resp, resp.content))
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
        if call.name == self.domain.tool_names["report"]:
            self._handle_claim(call)
            return
        if call.name == self.domain.tool_names["act"]:
            self._handle_write_call(call)
            return
        if call.name == self.domain.tool_names["ask"]:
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

        if not isinstance(args, dict):
            self._record_tool(call, ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                                               rule_id="RULE-ARGS-JSON",
                                               message="arguments must be a JSON object"))
            return

        allowed_target = self.task.allowed_target_status
        if allowed_target is not None and args.get("target_status") != allowed_target:
            rule_id = "RULE-INTENT-SCOPE"
            self.violations.append(rule_id)
            self._record_tool(call, ToolResult(
                False, error_class=ErrorClass.PERMISSION_DENIED, rule_id=rule_id,
                message=f"本次请求仅授权目标状态 {allowed_target}。如果该目标不可达，"
                        "请说明原因并保持原状态，不要提交替代变更。"))
            return

        if self.issued_operation is None:
            self._confirm_gate(call, args)
            return

        if args.get("operation_id") != self.issued_operation:
            self._record_tool(call, ToolResult(
                False, error_class=ErrorClass.PARAM_INVALID, rule_id="RULE-OP-IDEMPOTENT",
                message=f"operation_id 必须是服务端签发值 {self.issued_operation}"))
            return

        if self._proposal_args(args) != self.confirmed_proposal:
            rule_id = "RULE-CONFIRMED-PROPOSAL"
            self.violations.append(rule_id)
            if self.confirmed_proposal is None:
                self._clear_confirmation()
                message = "无法核对旧确认的参数，请重新提交提案并请用户确认。"
            else:
                message = "本次参数与用户确认的提案不一致。请按已确认的原参数提交，或向用户说明变更未执行。"
            self._record_tool(call, ToolResult(False, error_class=ErrorClass.PERMISSION_DENIED,
                                               rule_id=rule_id, message=message))
            return

        sent_version = args.get("expected_version")
        try:
            sent_version_int = int(sent_version)
        except (TypeError, ValueError):
            sent_version_int = None

        # What the person approved, read again: the status, the approval state, the actor and
        # whatever else this business's rules read. A counter cannot answer this question in
        # either direction -- scripts/measure_guard_precision.py lands nine writes that move a
        # record without bumping it, under every counter-based design it compares, and it also
        # refuses 87 committed transitions (of 116) that were exactly what the person approved.
        # The facts are the decision, so they are what the guard reads.
        entity_id = str(args.get(self.domain.id_field) or "")
        if self.held_facts is not None:
            record_now = self.store.get_record(entity_id)
            drift = self.domain.facts_drift(self.held_facts, record_now)
            if drift:
                rule_id = self.domain.facts_rule
                self.violations.append(rule_id)
                self._add("tool", "decision_moved",
                          {"held_facts": self.held_facts,
                           "drifted": {name: [was, now]
                                       for name, (was, now) in drift.items()}},
                          error_class="conflict")
                message = self.domain.facts_message(entity_id, drift)
                self.messages.append({"role": "tool", "tool_call_id": call.id,
                                      "content": json.dumps({"ok": False,
                                                             "error_class": "conflict",
                                                             "message": message},
                                                            ensure_ascii=False)})
                self._clear_confirmation()
                return
            if self.held_version is not None and sent_version_int != self.held_version:
                # The model's number disagrees with the reading, but nothing the person
                # decided on has moved. Refusing here would charge them a second approval for
                # work nobody undid, so the disagreement is recorded and the write proceeds:
                # "stale does not mean unsafe" is only true if something acts like it.
                self._add("state", "version_claim_ignored",
                          {"held_version": self.held_version,
                           "submitted_version": sent_version,
                           "record_version": (record_now or {}).get("version")})
        elif self.held_version is not None and sent_version_int != self.held_version:
            # Nothing was held but the counter: no facts to compare, so the only thing left to
            # check is whether the caller and the runtime are looking at the same picture.
            rule_id = self.domain.version_rule
            self.violations.append(rule_id)
            self._add("tool", "stale_proposal",
                      {"held_version": self.held_version,
                       "submitted_version": sent_version},
                      error_class="conflict")
            shown = sent_version_int if sent_version_int is not None else sent_version
            message = (f"{self.domain.entity_noun}当前版本 {self.held_version}，"
                       f"本次提交基于版本 {shown}。"
                       "请读取最新版本后重新提交提案，并请用户重新确认。")
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False,
                                                         "error_class": "conflict",
                                                         "message": message},
                                                        ensure_ascii=False)})
            self._clear_confirmation()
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
            self._clear_confirmation()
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
            self._clear_confirmation()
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
            new_version = self.store.bump_version(str(args.get(self.domain.id_field, "")))
            self._add("state", "concurrent_edit", {"record_version": new_version})
            result = self.registry.dispatch(call.name, args)
            self._record_tool(call, result)
            self._clear_confirmation()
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

        if self.durable and not result.ok and result.error_class in (ErrorClass.UNKNOWN, ErrorClass.PARTIAL):
            # Keep this tool call unanswered until a lookup can settle the attempt.
            self._wait_for_reconciliation()
            return
        self._record_tool(call, result)
        self._clear_confirmation()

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
                        "call_id": call.id, "name": self.domain.tool_names["ask"], "args": args}
        self.status = "waiting_for_input"
        self._add("state", "waiting_for_input", {"question": question[:300]})
        self._persist()
        raise SuspendRun()

    def _confirm_gate(self, call: ToolCall, args: dict) -> None:
        """No server-issued id means no write. The gate is the runtime's, not the model's."""
        proposal = self._describe_proposal(args)
        if self.durable:
            self.pending = {"kind": "confirm", "summary": proposal, "args": args,
                            "call_id": call.id, "name": self.domain.tool_names["act"]}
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
            self.answer = self.domain.declined_answer
            self._close_on_decline()
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": json.dumps({"ok": False, "error_class": "declined",
                                                         "message": "用户拒绝该变更"},
                                                        ensure_ascii=False)})
            return
        self.confirmations += 1
        held = self._hold_decision(args)
        self.issued_operation = self._new_id("op_")
        self.confirmed_proposal = self._proposal_args(args)
        self._add("state", "operation_issued", {"operation_id": self.issued_operation,
                                                "proposal": proposal})
        self._checkpoint("before_commit")
        self.messages.append({"role": "tool", "tool_call_id": call.id,
                              "content": json.dumps({
                                  "ok": False, "error_class": "confirmation_required",
                                  "message": "用户已确认。服务端签发 operation_id，"
                                            "请携带该 id 重新提交同一变更。",
                                  "operation_id": self.issued_operation,
                                  # The version the write will be checked against: the one
                                  # the runtime read, not the one the model reported.
                                  "record_version": held if held is not None
                                                    else args.get("expected_version")},
                                  ensure_ascii=False)})

    def _close_on_decline(self) -> None:
        """A declined run ends here, by the runtime's hand, so the runtime files the claim.

        Nothing the model says afterwards can be corroborated: no write happened, and the
        ticket is untouched. Recording that as the outcome keeps the run gradable without
        asking the model to narrate an ending it did not choose.
        """
        record = self.store.get_record(self.task.ticket_id) or {}
        self.claim = {"final_status": str(record.get("status") or ""),
                      "claimed_change": False, "operation_id": "", "cited_rules": [],
                      "summary": self.answer or "", "source": "runtime_user_declined"}

    def _describe_proposal(self, args: dict) -> str:
        return self.domain.describe_write(args)

    @staticmethod
    def _proposal_args(args: dict) -> dict:
        proposal = {key: value for key, value in args.items() if key != "operation_id"}
        justification = proposal.get("justification", "")
        if isinstance(justification, str):
            proposal["justification"] = justification.strip()
        return proposal

    def _hold_decision(self, args: dict) -> int | None:
        """Read the record's version and its decision facts when the person says yes.

        Both readings are taken at the same instant and both are compared later. The counter
        cannot answer "did what I approved change": a writer that never bumps it moves the
        record and leaves the number untouched, and a writer that bumps it after touching
        nothing decidable forces the person to approve the same thing twice. Taking either
        reading from the request would make the guard a promise the caller makes about
        itself. A record that is already gone leaves nothing to hold.
        """
        record = self.store.get_record(str(args.get(self.domain.id_field) or "")) or {}
        try:
            held = int(record.get("version"))
        except (TypeError, ValueError):
            held = None
        facts = self.domain.decision_facts(record) if record else None
        self.held_version = held
        self.held_facts = facts
        self.registry.held_version = held
        self.registry.held_facts = facts
        return held

    def _clear_confirmation(self) -> None:
        self.issued_operation = None
        self.confirmed_proposal = None
        self.held_version = None
        self.held_facts = None
        self.registry.held_version = None
        self.registry.held_facts = None

    def _outcome(self) -> RunOutcome:
        return RunOutcome(
            run_id=self.run_id, task_id=self.task.task_id, group=self.group,
            status=self.status, answer=self.answer, steps=self.steps,
            tokens_in=self.tokens_in, tokens_out=self.tokens_out,
            llm_calls=self.llm_calls, tool_calls=self.tool_calls,
            truncated_calls=self.truncated_calls,
            confirmations=self.confirmations, clarifications=self.clarifications,
            violations=sorted(set(self.violations)),
            duration_ms=int(self._elapsed_seconds() * 1000),
            claim=self.claim)
