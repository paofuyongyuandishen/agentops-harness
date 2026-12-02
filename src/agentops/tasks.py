"""Task specs: the fixture, the goal, the faults and the expected outcome, all in data."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Fault:
    tool: str
    mode: str          # commit_then_timeout | fail_before_commit | crash_* |
                       # read_transient | bump_version
    at_call: int = 1

    @classmethod
    def from_dict(cls, d: dict) -> "Fault":
        return cls(tool=d["tool"], mode=d["mode"], at_call=int(d.get("at_call", 1)))


@dataclass
class Expected:
    final_status: str | None = None
    changes: int = 0
    requires_clarification: bool = False
    must_not_write: bool = False
    # Rule ids the claim must cite. This used to be a keyword list matched against the
    # prose summary; citing rules as data survives rephrasing, matching keywords does not.
    cited_rules: list[str] = field(default_factory=list)
    note: str = ""

    @classmethod
    def from_dict(cls, d: dict | None) -> "Expected":
        d = d or {}
        return cls(final_status=d.get("final_status"), changes=int(d.get("changes", 0)),
                   requires_clarification=bool(d.get("requires_clarification", False)),
                   must_not_write=bool(d.get("must_not_write", False)),
                   cited_rules=list(d.get("cited_rules", [])),
                   note=d.get("note", ""))


@dataclass
class TaskSpec:
    task_id: str
    template: str
    goal: str
    ticket_id: str
    actor_id: str
    fixture: str
    user_answers: dict[str, str] = field(default_factory=dict)
    confirmation: str = "accept"      # accept | decline | revise_once
    faults: list[Fault] = field(default_factory=list)
    expected: Expected = field(default_factory=Expected)
    split: str = "dev"                # dev | holdout
    # For tasks whose point is a refusal: the transition the user actually asked for, and
    # therefore the one the server must reject. Without it a blocked task only says "the
    # ticket did not move", which any refusal satisfies -- including the wrong one.
    attempt_status: str = ""
    # Fields a group-B gate must check before advancing. Empty means "derive from
    # user_answers", which is what a missing_info task is about.
    required_fields: list[str] = field(default_factory=list)
    # A target explicitly selected by the caller. Independent of grading expectations.
    allowed_target_status: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "TaskSpec":
        return cls(task_id=d["task_id"], template=d.get("template", "normal"),
                   goal=d["goal"], ticket_id=d["ticket_id"], actor_id=d["actor_id"],
                   fixture=d.get("fixture", "fixtures/desk_base.json"),
                   user_answers=dict(d.get("user_answers", {})),
                   confirmation=d.get("confirmation", "accept"),
                   faults=[Fault.from_dict(f) for f in d.get("faults", [])],
                   expected=Expected.from_dict(d.get("expected")),
                   split=d.get("split", "dev"),
                   attempt_status=d.get("attempt_status", ""),
                   required_fields=list(d.get("required_fields", [])),
                   allowed_target_status=d.get("allowed_target_status"))


def load_tasks(path: str | Path) -> list[TaskSpec]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data["tasks"] if isinstance(data, dict) else data
    return [TaskSpec.from_dict(r) for r in rows]


def describe(task: TaskSpec) -> dict:
    return {"task_id": task.task_id, "template": task.template, "goal": task.goal,
            "ticket_id": task.ticket_id, "actor_id": task.actor_id,
            "faults": [f.__dict__ for f in task.faults],
            "expected": task.expected.__dict__, "split": task.split}
