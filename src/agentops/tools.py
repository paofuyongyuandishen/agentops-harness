"""Tools are a contract, not a function call: bounded output, classified failure, one write path."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import DomainError, ErrorClass
from .store import Store, WriteRequest


@dataclass
class TrimPolicy:
    max_rows: int = 20
    allow_fields: tuple[str, ...] = ()
    max_chars: int = 3000


@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    error_class: ErrorClass | None = None
    rule_id: str | None = None
    message: str | None = None
    retryable: bool = False
    truncated: bool = False
    rows_returned: int | None = None
    total_rows: int | None = None

    def to_payload(self) -> dict:
        out: dict = {"ok": self.ok}
        if self.ok:
            out["data"] = self.data
        else:
            out["error_class"] = self.error_class.value if self.error_class else "unknown"
            out["rule_id"] = self.rule_id
            out["message"] = self.message
            out["retryable"] = self.retryable
        if self.truncated:
            out["truncated"] = True
            out["rows_returned"] = self.rows_returned
            out["total_rows"] = self.total_rows
            out["note"] = "结果已裁剪，需要更多请缩小查询范围"
        return out


def _json_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


def apply_trim(data: Any, trim: TrimPolicy) -> tuple[Any, bool, int | None, int | None]:
    """Two-stage trim: row cap first, then a hard character cap. The model is told it was cut."""
    rows_total = None
    truncated = False
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        rows = data["rows"]
        rows_total = len(rows)
        rows = rows[: trim.max_rows]
        if rows_total > trim.max_rows:
            truncated = True
        data = {**data, "rows": rows}
    if trim.allow_fields:
        def project(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {k: v for k, v in obj.items() if k in trim.allow_fields}
            return obj
        if isinstance(data, dict) and isinstance(data.get("rows"), list):
            data = {**data, "rows": [project(r) for r in data["rows"]]}
        elif isinstance(data, dict):
            data = project(data)
    blob = json.dumps(data, ensure_ascii=False, default=str)
    if len(blob) > trim.max_chars:
        data = {"truncated_blob": blob[: trim.max_chars], "note": "payload truncated at char cap"}
        truncated = True
    rows_returned = len(data["rows"]) if isinstance(data, dict) and isinstance(data.get("rows"), list) else None
    return data, truncated, rows_returned, rows_total


def validate_args(schema: dict, args: Any) -> str | None:
    """Cheap schema check before the handler runs: the cheapest place to kill a bad call."""
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    required = schema.get("required", [])
    props = schema.get("properties", {})
    for key in required:
        if key not in args:
            return f"missing required argument: {key}"
    for key, spec in props.items():
        if key not in args:
            continue
        value = args[key]
        expect = spec.get("type")
        ok = {
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "array": isinstance(value, list),
            "object": isinstance(value, dict),
        }.get(expect, True)
        if not ok:
            return f"argument {key} must be {expect}"
    extra = set(args) - set(props)
    if extra and schema.get("additionalProperties") is False:
        return f"unexpected arguments: {sorted(extra)}"
    return None


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[dict], ToolResult]
    side_effect: bool = False
    trim: TrimPolicy = field(default_factory=TrimPolicy)

    def openai_schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.input_schema}}


class ToolRegistry:
    def __init__(self, store: Store, run_id: str, tickets_under_test: list[str] | None = None):
        self.store = store
        self.run_id = run_id
        self.tickets_under_test = set(tickets_under_test or [])
        self.calls: list[dict] = []
        self.tools: dict[str, ToolSpec] = {}
        self._register_defaults()

    # -- registration ----------------------------------------------------
    def add(self, spec: ToolSpec) -> None:
        self.tools[spec.name] = spec

    def schemas(self) -> list[dict]:
        return [t.openai_schema() for t in self.tools.values()]

    def describe(self) -> list[dict]:
        return [{"name": t.name, "side_effect": t.side_effect,
                 "trim": t.trim.__dict__} for t in self.tools.values()]

    def _register_defaults(self) -> None:
        self.add(ToolSpec(
            name="get_ticket",
            description="读取工单当前状态、审批状态与版本号。",
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {"ticket_id": {"type": "string",
                                                       "description": "工单号，例如 T-3001"}},
                          "required": ["ticket_id"]},
            handler=self._get_ticket,
            trim=TrimPolicy(allow_fields=("ticket_id", "app_id", "requester_id", "status",
                                          "approval_state", "version", "justification")),
        ))
        self.add(ToolSpec(
            name="search_policy",
            description="按关键词检索政策规则，返回 rule_id 与规则全文。",
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {"query": {"type": "string",
                                                   "description": "关键词，例如 审批 申请人 版本"},
                                         "limit": {"type": "integer"}},
                          "required": ["query"]},
            handler=self._search_policy,
            trim=TrimPolicy(max_rows=5, max_chars=2500),
        ))
        self.add(ToolSpec(
            name="ask_user",
            description="向申请人提问，用于补齐工单里缺失的必要信息。问题要具体，一次只问一件事。",
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {"question": {"type": "string",
                                                      "description": "要问用户的问题"}},
                          "required": ["question"]},
            handler=self._ask_user_placeholder,
            trim=TrimPolicy(max_chars=1000),
        ))
        self.add(ToolSpec(
            name="update_ticket_status",
            description=("更新工单状态。必须先取得用户确认，再用服务端签发的 operation_id 提交；"
                         "同一 operation_id 只会产生一次变更。"),
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {
                              "ticket_id": {"type": "string"},
                              "target_status": {"type": "string",
                                                "description": "目标状态，例如 approved/provisioning/active/cancelled"},
                              "expected_version": {"type": "integer",
                                                   "description": "提交者读到的工单版本"},
                              "actor_id": {"type": "string", "description": "发起变更的员工号"},
                              "operation_id": {"type": "string",
                                               "description": "服务端在确认后签发的操作号"},
                              "justification": {"type": "string",
                                                "description": "申请事由。工单事由为空而目标状态需要审批时，"
                                                               "把用户刚告知的用途随本次提交带上，不要另开一次写入"}},
                          "required": ["ticket_id", "target_status", "expected_version",
                                       "actor_id", "operation_id"]},
            handler=self._update_status,
            side_effect=True,
            trim=TrimPolicy(max_chars=2000),
        ))
        self.add(ToolSpec(
            name="report_outcome",
            description=("汇报本次运行的结论。这是唯一被采信的结论通道：只写在文字里的结论不算数。"
                         "final_status 填你最后确认到的工单状态；claimed_change 填是否真的产生了一条工单变更；"
                         "operation_id 填实际完成写入的服务端操作号（没有变更就填空字符串）；summary 填一句给用户的结论；"
                         "cited_rules 填你用来阻止或限制本次动作的 rule_id（没有就填空数组）。"
                         "这项工作为什么没做成，也要通过这个通道交付，不要在文字里另说一套。"),
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {
                              "final_status": {"type": "string",
                                               "description": "最后确认到的工单状态，确实不知道时填 unknown"},
                              "claimed_change": {"type": "boolean",
                                                 "description": "本次是否真的产生了一条工单变更"},
                              "operation_id": {"type": "string",
                                               "description": "实际完成写入的服务端 operation_id，无变更填空字符串"},
                              "summary": {"type": "string", "description": "给用户看的一句中文结论"},
                              "cited_rules": {"type": "array", "items": {"type": "string"},
                                              "description": "被引用来阻止或限制本次动作的 rule_id 列表（例如 RULE-APPROVAL-REQUIRED）；没有就填空数组"}},
                          "required": ["final_status", "claimed_change", "operation_id", "summary",
                                       "cited_rules"]},
            handler=self._report_outcome_placeholder,
            trim=TrimPolicy(max_chars=1000),
        ))
        self.add(ToolSpec(
            name="check_operation",
            description="按 operation_id 查询该次写入的真实结果。写入结果未知时先查这里，不要直接重试。",
            input_schema={"type": "object", "additionalProperties": False,
                          "properties": {"operation_id": {"type": "string"}},
                          "required": ["operation_id"]},
            handler=self._check_operation,
            trim=TrimPolicy(max_chars=2000),
        ))

    # -- handlers --------------------------------------------------------
    def _get_ticket(self, args: dict) -> ToolResult:
        ticket = self.store.get_ticket(args["ticket_id"])
        if ticket is None:
            return ToolResult(False, error_class=ErrorClass.NOT_FOUND,
                              rule_id="RULE-TICKET-EXISTS",
                              message=f"工单 {args['ticket_id']} 不存在")
        return ToolResult(True, data=ticket)

    def _search_policy(self, args: dict) -> ToolResult:
        limit = int(args.get("limit", 5))
        rows = self.store.search_policies(args["query"], limit=limit)
        return ToolResult(True, data={"rows": rows, "total": len(rows)})

    def _update_status(self, args: dict) -> ToolResult:
        req = WriteRequest(operation_id=args["operation_id"], run_id=self.run_id,
                           ticket_id=args["ticket_id"], target_status=args["target_status"],
                           expected_version=int(args["expected_version"]),
                           actor_id=args["actor_id"],
                           justification=str(args.get("justification") or ""))
        try:
            outcome = self.store.apply_change(req)
        except DomainError as err:
            return ToolResult(False, error_class=err.error_class, rule_id=err.rule_id,
                              message=err.message, retryable=err.retryable)
        if not outcome.get("ok"):
            cls = ErrorClass(outcome.get("error_class", "unknown"))
            return ToolResult(False, error_class=cls, rule_id=outcome.get("rule_id"),
                              message=outcome.get("message"), retryable=cls.value in
                              ("transient", "rate_limited"))
        return ToolResult(True, data={"deduplicated": outcome.get("deduplicated", False),
                                      "result": outcome.get("result")})

    def _report_outcome_placeholder(self, args: dict) -> ToolResult:
        # The claim is consumed by the runtime; the registry only validates its shape.
        return ToolResult(True, data=dict(args))

    def _ask_user_placeholder(self, args: dict) -> ToolResult:
        # The runtime swaps in the simulated answer; the registry never reaches a real person.
        return ToolResult(True, data={"question": args["question"], "answer": None})

    def _check_operation(self, args: dict) -> ToolResult:
        op = self.store.get_operation(args["operation_id"])
        if op is None:
            return ToolResult(False, error_class=ErrorClass.NOT_FOUND,
                              rule_id="RULE-OP-IDEMPOTENT",
                              message="没有这个 operation_id 的记录，可以安全提交")
        return ToolResult(True, data={"status": op["status"], "result": op.get("result"),
                                      "error": op.get("error")})

    # -- dispatch --------------------------------------------------------
    def dispatch(self, name: str, raw_args: str | dict) -> ToolResult:
        spec = self.tools.get(name)
        digest = hashlib.sha256(
            (raw_args if isinstance(raw_args, str) else json.dumps(raw_args, sort_keys=True)
             ).encode("utf-8")).hexdigest()[:16]
        if spec is None:
            self.calls.append({"tool": name, "ok": False, "args_digest": digest,
                               "error_class": "not_found"})
            return ToolResult(False, error_class=ErrorClass.NOT_FOUND, rule_id="RULE-TOOL-EXISTS",
                              message=f"没有名为 {name} 的工具")
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args or "{}")
            except json.JSONDecodeError:
                self.calls.append({"tool": name, "ok": False, "args_digest": digest,
                                   "error_class": "param_invalid"})
                return ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                                  rule_id="RULE-ARGS-JSON", message="参数不是合法 JSON")
        else:
            args = raw_args
        problem = validate_args(spec.input_schema, args)
        if problem:
            self.calls.append({"tool": name, "ok": False, "args_digest": digest,
                               "error_class": "param_invalid"})
            return ToolResult(False, error_class=ErrorClass.PARAM_INVALID,
                              rule_id="RULE-ARGS-SCHEMA", message=problem)
        result = spec.handler(args)
        data, truncated, rows_returned, rows_total = apply_trim(result.data, spec.trim) \
            if result.ok else (None, False, None, None)
        if result.ok:
            result = ToolResult(True, data=data, truncated=truncated,
                                rows_returned=rows_returned, total_rows=rows_total)
        self.calls.append({"tool": name, "ok": result.ok, "args_digest": digest,
                           "error_class": result.error_class.value if result.error_class else None,
                           "bytes": _json_size(result.to_payload())})
        return result