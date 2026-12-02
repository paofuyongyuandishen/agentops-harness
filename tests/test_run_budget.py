"""A budget is a promise about this run, and a resumed run is the same run.

Two things were untrue about that promise. A token budget was recorded in the database and
never read again, so a run that spent its allowance kept calling the model -- the run that
prompted these tests was set to one token and made three model calls for 6,300 tokens. And
the budget itself was not part of what a new process loaded, so resuming with a custom
budget silently resumed with the defaults, along with a truncated-call counter that reset
to zero. Both are the same mistake: the run's own facts were treated as the caller's
arguments.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.config import Budget  # noqa: E402
from agentops_harness.llm import ModelResponse, ToolCall  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"
TASKS = ROOT / "fixtures" / "tasks_m2.json"


class _RelentlessClient:
    """Always answers with another tool call, and bills 600 tokens each way for it."""

    name = "relentless"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        return ModelResponse(
            content="",
            tool_calls=[ToolCall(name="get_ticket",
                                 arguments=json.dumps({"ticket_id": "T-3001"}))],
            tokens_in=600, tokens_out=600, model="relentless")


def _store(tmp_path, name="budget.sqlite") -> Store:
    store = Store(tmp_path / name)
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    return store


def _task(task_id: str):
    return next(t for t in load_tasks(TASKS) if t.task_id == task_id)


def test_a_spent_token_budget_stops_the_next_call(tmp_path):
    # Room for dozens of steps and tool calls: the only thing that can stop this run is the
    # token allowance, so the number of model calls is a direct reading of whether it did.
    budget = Budget(max_steps=50, max_tool_calls=500, max_tokens=1000)
    store = _store(tmp_path)
    client = _RelentlessClient()
    runtime = AgentRuntime(store, client, _task("T-10"), group="A", budget=budget)
    outcome = runtime.run()
    store.close()

    assert outcome.status == "failed"
    # The first reply alone overspends 1,000 (600 + 600). Asking again spends the caller's
    # money on a run that has already been decided, and the answer cannot be graded.
    assert outcome.llm_calls == 1, outcome.metrics()
    assert client.calls == 1


def test_the_run_says_which_budget_stopped_it(tmp_path):
    budget = Budget(max_steps=50, max_tool_calls=500, max_tokens=1000)
    store = _store(tmp_path, "budget2.sqlite")
    runtime = AgentRuntime(store, _RelentlessClient(), _task("T-10"), group="A", budget=budget)
    outcome = runtime.run()
    store.close()

    reasons = [s.payload.get("reason") for s in outcome.steps
               if s.kind == "state" and s.name == "budget_exhausted"]
    assert reasons == ["max_tokens"], [s.name for s in outcome.steps]
    assert "token" in (outcome.answer or "")


class _CappedAskingClient:
    """Suspends on the first step, having hit the output cap on the way."""

    name = "capped"

    def complete(self, messages, tools):
        return ModelResponse(
            content="",
            tool_calls=[ToolCall(name="ask_user",
                                 arguments=json.dumps({"question": "期望开通时间是什么时候？"},
                                                        ensure_ascii=False))],
            tokens_in=900, tokens_out=1200, model="capped", truncated=True)


def test_a_resumed_run_keeps_the_budget_and_the_counts_it_had(tmp_path):
    # A custom budget is not a preference of this process: it is what the run is allowed to
    # spend, and the truncation count is part of what the run already cost. A new process
    # that resumes it inherits both, or the report describes a different run than the one
    # the operator started.
    budget = Budget(max_steps=3, max_tool_calls=4, max_wall_seconds=30.0, max_tokens=5000)
    db = tmp_path / "resume.sqlite"
    store = Store(db)
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    task = _task("T-10")
    runtime = AgentRuntime(store, _CappedAskingClient(), task, group="A", budget=budget,
                           run_id="run_budget", durable=True)
    first = runtime.run()
    assert first.status == "waiting_for_input"
    assert first.truncated_calls == 1
    store.close()

    # A second process: only the database to go on.
    store2 = Store(db)
    snap = store2.load_state("run_budget")
    assert snap is not None
    restored = AgentRuntime.from_state(store2, _CappedAskingClient(), task, snap)
    assert restored.budget.describe() == budget.describe()
    assert restored.truncated_calls == 1
    assert restored.tokens_in == 900 and restored.tokens_out == 1200
    store2.close()
