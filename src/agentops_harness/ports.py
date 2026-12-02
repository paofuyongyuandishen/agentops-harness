"""The three things the harness asks of anything it runs against.

An agent does not need this repository to use them. What it needs is an object that
answers the questions below: what is in the world, and what has been recorded about a run.
`Store` is one implementation of both; it is not the only possible one, and nothing in
`agentops_harness` should be able to tell the difference between it and a world that lives behind
an HTTP client.

Two rules make an implementation usable, and both are about honesty rather than shape:

1. **A write is decided where the state is.** `apply_change` must check the rules against
   the row it is about to change, inside the same transaction, and return the refusal
   instead of raising. Reading a record here and deciding there is how two callers both
   believe a version is current.
2. **An unknown answer is not a success.** A remote world whose call timed out must
   answer `get_operation` with the record it actually has, not with the one the caller
   hoped for. The engine recovers by reading this, so a polite guess here becomes a
   duplicate write.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .domain import Domain, WriteRequest


@runtime_checkable
class World(Protocol):
    """The business state: what exists, and the single path that changes it.

    `domain` is the vocabulary this world speaks (record noun, states, tool names, rules).
    It is an attribute rather than an argument because a world without a business has
    nothing to say about what a valid write is.
    """

    domain: Domain

    def get_record(self, record_id: str) -> dict | None:
        """The record, with its own business fields flattened to the top level.

        None means "not here", not "could not ask". A world that cannot answer must
        raise: an agent that reads a network failure as a missing record will file a
        report saying the record does not exist."""

    def get_resource(self, resource_id: str) -> dict | None:
        """The thing the record is about (a ticket's app, a claim's cost centre)."""

    def get_person(self, person_id: str) -> dict | None:
        """Whoever asks or approves. A rule about authority needs this person's role."""

    def search_policies(self, query: str, limit: int = 5) -> list[dict]:
        """Rules the agent may cite. Returning rows is being helpful; returning the
        wrong rows as if they matched is not, so a miss should come back thin."""

    def apply_change(self, req: WriteRequest) -> dict:
        """The only write. Returns {"ok": True, "result": ...} or {"ok": False, ...}
        with error_class, rule_id, message, retryable and all_problems.

        Must be idempotent on operation_id: the same id twice is one change, and the
        second call reports what the first one did rather than doing it again."""

    def get_operation(self, operation_id: str) -> dict | None:
        """What became of one attempt: status committed/failed, plus result or error.

        Include the matching operation_id in each receipt. A missing receipt may
        still be in flight. Only set `operation_absence_is_final = True` on the
        runtime's world if a missing receipt proves that the write cannot land.

        This is the only way to find out whether a write whose response was lost
        landed, so it has to survive the failure of the write itself."""

    def snapshot_state(self, record_id: str) -> dict:
        """{"record": ..., "changes": [...]} -- what the grader compares against."""


@runtime_checkable
class RunLedger(Protocol):
    """The history of a run: durable enough that a process can die mid-run."""

    def start_run(self, run_id: str, group: str, task_id: str, model: str,
                  messages: list[dict], steps: list[dict],
                  config: dict | None = None) -> None: ...

    def save_snapshot(self, run_id: str, group: str, task_id: str, status: str,
                      messages: list[dict], steps: list[dict], state: dict, *,
                      pending: dict | None = None,
                      answer: str | None = None) -> None:
        """Everything a resumed run reads, written as one moment.

        All of it or none of it. A ledger that saves the counters and the step log in
        two statements lets a crash leave a run whose halves disagree, and the next
        process has no way to tell which half is the lie."""

    def save_checkpoint(self, run_id: str, label: str, state: dict) -> None: ...

    def claim_pending(self, run_id: str) -> dict | None:
        """Take the decision a run is waiting for, if there still is one.

        Must be atomic: two people pressing accept and decline at once is two requests
        reading the same pending record, and the second write silently wins."""

    def release_pending(self, run_id: str, pending: dict, status: str) -> None:
        """Put the question back after the caller failed to use it."""

    def load_state(self, run_id: str) -> dict:
        """run_id/group/task_id/status/model/messages/steps/state/pending/answer/config

        `config` carries the budget the run started under. A ledger that drops it makes
        a resume a different run wearing the same id."""

    def list_runs(self, status: str | None = None) -> list[dict]: ...

    def get_run(self, run_id: str) -> dict | None: ...


class LedgerWorld(World, RunLedger, Protocol):
    """One handle that is both, which is what `AgentRuntime` is given.

    The built-in `Store` is one. So is a pair of remote clients wrapped in one object --
    the runtime never asks which it has, and that is the whole point of the port.
    """


def serves_both(obj: Any) -> bool:
    """True when one object is both a world and a ledger, which is what the built-in
    runtime wants: it writes the business change and the run history through one handle."""
    return isinstance(obj, World) and isinstance(obj, RunLedger)

__all__ = ["World", "RunLedger", "LedgerWorld", "serves_both"]
