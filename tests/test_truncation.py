"""A reply cut off by max_tokens is a fact about the request, not about the model.

The 1200-token output budget was roomy for a chat model and too small for a thinking one: it
spent the whole allowance reasoning and returned nothing, so the runtime recorded "the model
would not file a conclusion" three times and failed the run. That verdict was about our
request. The counter is what lets a comparison separate the two.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.llm import ModelResponse  # noqa: E402
from agentops_harness.runtime import AgentRuntime  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tasks import load_tasks  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"
TASKS = ROOT / "fixtures" / "tasks_kickoff.json"


class _TruncatedClient:
    """Always returns a reply that hit the cap: no content, no tool call."""

    name = "truncated"

    def complete(self, messages, tools):
        return ModelResponse(content="", tool_calls=[], tokens_in=900, tokens_out=1200,
                             model="truncated", truncated=True)


class _SameButUncut(_TruncatedClient):
    """Same empty reply, but the provider did not stop it: the model really said nothing."""

    def complete(self, messages, tools):
        return ModelResponse(content="", tool_calls=[], tokens_in=900, tokens_out=12,
                             model="quiet", truncated=False)


def _run(tmp_path, client):
    task = next(t for t in load_tasks(TASKS) if t.task_id == "T-01")
    store = Store(tmp_path / "trunc.sqlite")
    store.ensure_schema()
    store.load_fixture(FIXTURE, reset=True)
    runtime = AgentRuntime(store, client, task, group="A")
    outcome = runtime.run()
    store.close()
    return outcome


def test_a_capped_reply_is_counted(tmp_path):
    outcome = _run(tmp_path, _TruncatedClient())
    assert outcome.truncated_calls == outcome.llm_calls > 0
    assert outcome.metrics()["truncated_calls"] == outcome.llm_calls


def test_a_quiet_model_is_not_called_truncated(tmp_path):
    outcome = _run(tmp_path, _SameButUncut())
    assert outcome.truncated_calls == 0
    assert outcome.llm_calls > 0


def test_the_counter_survives_even_when_the_run_fails_anyway(tmp_path):
    # Truncation is recorded, not excused: the run still fails, and both facts are in the
    # outcome so a report can say "failed, and the budget was the reason" instead of guessing.
    outcome = _run(tmp_path, _TruncatedClient())
    assert outcome.status == "failed"
    assert outcome.truncated_calls > 0
