"""Tools are a contract, not a function call: bounded output, classified failure, one write path.

What the six tools are called, what they say, and which fields they expose comes from the
domain. The registry keeps the parts that are the same everywhere: argument validation,
output trimming, failure classification, and a digest of every call.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .domain import TOOL_ROLES, WriteRequest
from .errors import DomainError, ErrorClass
from .ports import World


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
    def __init__(self, store: World, run_id: str, tickets_under_test: list[str] | None = None):
        self.store = store
        self.run_id = run_id
        self.domain = store.domain
        # The version and the decision facts the runtime read when it issued the operation
        # id. The registry only carries them into the request so the world can compare; it
        # decides nothing itself.
        self.held_version: int | None = None
        self.held_facts: dict | None = None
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
        """Six jobs, six specs. The names and the wording are the domain's."""
        handlers = {
            "get": self._get_record,
            "search": self._search_policy,
            "ask": self._ask_user_placeholder,
            "act": self._update_status,
            "report": self._report_outcome_placeholder,
            "check": self._check_operation,
        }
        for role in TOOL_ROLES:
            spec = self.domain.tool_specs[role]
            self.add(ToolSpec(
                name=self.domain.tool_names[role],
                description=spec["description"],
                input_schema=spec["input_schema"],
                handler=handlers[role],
                side_effect=(role == "act"),
                trim=TrimPolicy(**spec.get("trim", {})),
            ))

    # -- handlers --------------------------------------------------------
    def _get_record(self, args: dict) -> ToolResult:
        record_id = args[self.domain.id_field]
        record = self.store.get_record(record_id)
        if record is None:
            return ToolResult(False, error_class=ErrorClass.NOT_FOUND,
                              rule_id=self.domain.not_found_rule,
                              message=self.domain.not_found(record_id))
        return ToolResult(True, data=record)

    def _search_policy(self, args: dict) -> ToolResult:
        limit = int(args.get("limit", 5))
        rows = self.store.search_policies(args["query"], limit=limit)
        return ToolResult(True, data={"rows": rows, "total": len(rows)})

    def _update_status(self, args: dict) -> ToolResult:
        req = WriteRequest(operation_id=args["operation_id"], run_id=self.run_id,
                           entity_id=args[self.domain.id_field],
                           target_status=args["target_status"],
                           expected_version=int(args["expected_version"]),
                           actor_id=args["actor_id"],
                           justification=str(args.get("justification") or ""),
                           held_version=self.held_version,
                           held_facts=self.held_facts)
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
        try:
            result = spec.handler(args)
        except DomainError as err:
            # A world that cannot answer says so by raising (see ports.World). That is a
            # tool result, not a run-ending crash: the model has to be told the state is
            # unknown so it can stop, instead of the process dying with the answer in flight.
            result = ToolResult(False, error_class=err.error_class, rule_id=err.rule_id,
                                message=err.message, retryable=err.retryable)
        data, truncated, rows_returned, rows_total = apply_trim(result.data, spec.trim) \
            if result.ok else (None, False, None, None)
        if result.ok:
            result = ToolResult(True, data=data, truncated=truncated,
                                rows_returned=rows_returned, total_rows=rows_total)
        self.calls.append({"tool": name, "ok": result.ok, "args_digest": digest,
                           "error_class": result.error_class.value if result.error_class else None,
                           "bytes": _json_size(result.to_payload())})
        return result
