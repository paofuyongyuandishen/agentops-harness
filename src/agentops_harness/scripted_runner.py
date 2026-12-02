"""Run kickoff scripts. A script may say operation_id: PENDING; the harness fills in the
id the server actually issued, which is what a real model would copy from the tool result."""
from __future__ import annotations

import json
from pathlib import Path

from .llm import ModelResponse, ToolCall


class PendingAwareScriptedClient:
    name = "scripted"

    def __init__(self, script: list[dict], start_index: int = 0):
        self.script = list(script)
        # A resumed run must continue the script where the previous process stopped;
        # a real model would regenerate from the messages, which are persisted.
        self.index = int(start_index)
        self.issued: str | None = None

    def note_issued(self, operation_id: str | None) -> None:
        if operation_id:
            self.issued = operation_id

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        if self.index >= len(self.script):
            return ModelResponse(content="脚本已用尽。", model="scripted")
        entry = self.script[self.index]
        self.index += 1
        calls = []
        for i, c in enumerate(entry.get("tool_calls", [])):
            # A hand-written script stores arguments as an object; a recorded cassette stores
            # the raw JSON string the model emitted. Accept both, otherwise replaying a
            # recorded trajectory dies before it proves anything.
            raw = c.get("arguments", {})
            args = dict(json.loads(raw) if isinstance(raw, str) else raw)
            if args.get("operation_id") == "PENDING":
                args["operation_id"] = self.issued or "MISSING"
            elif args.get("operation_id") == "RETRY":
                # A naive retry: the model invents a fresh id instead of reusing the issued one.
                args["operation_id"] = f"op_naive_{self.index}_{i}"
            calls.append(ToolCall(name=c["name"], arguments=json.dumps(args, ensure_ascii=False),
                                  id=c.get("id") or f"call_{self.index}_{i}"))
        return ModelResponse(content=entry.get("content"), tool_calls=calls,
                             tokens_in=entry.get("tokens_in", 120),
                             tokens_out=entry.get("tokens_out", 45),
                             model="scripted", error=entry.get("error"),
                             reasoning_content=entry.get("reasoning_content"))


def load_scripts(path: str | Path) -> dict[str, list[dict]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def attach_issued_hook(runtime, client: PendingAwareScriptedClient) -> None:
    """Let the script see the operation id the server actually issued.

    A real model copies that id out of the tool result; a script has to be told, otherwise
    every scripted run would fail the RULE-OP-IDEMPOTENT guard for the wrong reason.
    """
    original = runtime._add

    def add(kind, name, payload, _orig=original, _c=client, **kw):
        _orig(kind, name, payload, **kw)
        if kind == "state" and name == "operation_issued":
            _c.note_issued(payload.get("operation_id"))

    runtime._add = add  # type: ignore[method-assign]


def run_scripted_set(tasks_path, scripts_path, group="A", db_path=None, out_dir=None,
                     out_name="scripted"):
    from .config import Budget, load_settings
    from .grader import grade
    from .runtime import AgentRuntime
    from .store import Store
    from .tasks import load_tasks

    settings = load_settings()
    tasks = load_tasks(tasks_path)
    scripts = load_scripts(scripts_path)
    db_path = db_path or settings.database_path
    fixture_dir = Path(tasks_path).resolve().parent
    rows: list[dict] = []
    for task in tasks:
        script = scripts.get(task.task_id)
        if script is None:
            continue
        store = Store(db_path)
        store.ensure_schema()
        store.load_fixture(fixture_dir / Path(task.fixture).name, reset=True)
        client = PendingAwareScriptedClient(script)
        # Deterministic ids: this run's results file is committed as the M1 baseline. With
        # random ids every execution rewrote 90 lines of JSON and buried real diffs.
        runtime = AgentRuntime(store, client, task, group=group, budget=Budget(),
                               run_id="run_det_" + task.task_id.replace("-", ""),
                               deterministic_ids=True)
        attach_issued_hook(runtime, client)
        outcome = runtime.run()
        g = grade(store, task, outcome)
        row = {**g.as_row(), **outcome.metrics()}
        row.pop("duration_ms", None)   # wall clock is not reproducible; nothing grades on it
        row["template"] = task.template
        state = store.snapshot_state(task.ticket_id)
        row["final_status"] = (state["record"] or {}).get("status")
        row["change_count"] = len(state["changes"])
        row["expected_changes"] = task.expected.changes
        row["requires_clarification"] = task.expected.requires_clarification
        act_tool = store.domain.tool_names["act"]
        row["rejected_writes"] = sum(1 for s in outcome.steps
                                     if s.kind == "tool" and s.name == act_tool
                                     and s.error_class)
        row["answer"] = (outcome.answer or "")[:200]
        row["trace"] = [{"kind": s.kind, "name": s.name, "error": s.error_class,
                         "payload": json.dumps(s.payload, ensure_ascii=False, default=str)[:220]}
                        for s in outcome.steps]
        rows.append(row)
        store.close()

    rows_sorted = sorted(rows, key=lambda r: r["task_id"])
    if out_dir:
        p = Path(out_dir)
        p.mkdir(parents=True, exist_ok=True)
        (p / f"{out_name}_results.json").write_text(
            json.dumps(rows_sorted, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows_sorted