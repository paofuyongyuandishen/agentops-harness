"""The seam between the harness and one business.

The engine knows versions, approvals, operations and a single write path. A domain says
what the record is called, which states exist, what each tool is named, and which rules a
write has to pass. Everything the engine hard-codes about "tickets in an IT service desk"
that is really "one business's vocabulary" belongs here instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import ErrorClass


@dataclass
class WriteRequest:
    operation_id: str
    run_id: str
    entity_id: str
    target_status: str
    expected_version: int
    actor_id: str
    # A request that reaches the approval stage must carry a reason. The caller can supply
    # the one it just collected from the user in the same write; it is not a second operation.
    justification: str = ""


@dataclass
class Problem:
    """One reason a write cannot proceed, named by the rule that stops it."""
    error_class: ErrorClass
    rule_id: str
    message: str


# Every engine drives the same six jobs. The names differ per business; the jobs do not,
# because the mechanism under test (read, ask, confirm, write once, report, look up) is
# what the harness is about.
TOOL_ROLES = ("get", "search", "ask", "act", "report", "check")


@dataclass(frozen=True)
class Domain:
    slug: str
    entity_noun: str                 # what the record is called, in messages
    id_field: str                    # the argument name its id travels under
    states: tuple[str, ...]
    legal: dict[str, set[str]]
    tool_names: dict[str, str]       # role -> tool name shown to the model
    tool_specs: dict[str, dict]      # role -> {description, input_schema, trim}
    system_prompt: str
    claim_nudge: str                 # told to a model that answered in prose
    proposal_template: str           # one line shown to the person confirming a write
    declined_answer: str             # what the run says when the person declines
    not_found_rule: str
    not_found_template: str          # e.g. "工单 {entity_id} 不存在"
    info_gate_template: str          # what a missing-field gate tells the model
    check_rules: Callable[..., list[Problem]] = field(repr=False, default=None)
    # Target states that rewrite the approval column, e.g. {"approved": "approved"}.
    approval_states: dict[str, str] = field(default_factory=dict)
    # Target states whose actor must be looked up, because the rule depends on their role.
    needs_actor_role: tuple[str, ...] = ("approved", "rejected")
    # A fixture file is one business world written in that business's own words. These
    # names are how the loader finds the four lists and the id columns inside each row.
    sections: dict[str, str] = field(default_factory=dict)
    resource_field: str = ""
    person_field: str = ""
    actor_field: str = ""
    # The rule that fires when the record has no reason yet, and the transition a task set
    # means by "advance this record" when it does not name a final status. Both are words
    # this business uses; the task checker needs them to stay domain-blind.
    reason_rule: str = "RULE-REASON-REQUIRED"
    default_target: str = "provisioning"

    def describe_write(self, args: dict) -> str:
        return self.proposal_template.format(
            entity=self.entity_noun,
            entity_id=args.get(self.id_field),
            target_status=args.get("target_status"),
            expected_version=args.get("expected_version"),
            actor_id=args.get("actor_id"))

    def rules(self, record: dict | None, resource: dict | None, actor_role: str,
              req: WriteRequest) -> list[Problem]:
        return list(self.check_rules(record, resource, actor_role, req))

    def not_found(self, entity_id: Any) -> str:
        return self.not_found_template.format(entity=self.entity_noun, entity_id=entity_id)

    def info_gate(self, args: dict, missing: list[str]) -> str:
        return self.info_gate_template.format(
            entity=self.entity_noun, entity_id=args.get(self.id_field),
            missing="、".join(missing), ask=self.tool_names["ask"])


_CACHE: dict[str, Domain] = {}


def get(slug: str) -> Domain:
    """Import the domain on demand: a domain module needs nothing from the engine, and
    the engine must not hard-import every business that happens to exist."""
    if slug not in _CACHE:
        if slug == "desk":
            from .domains import desk as mod
        elif slug == "expense":
            from .domains import expense as mod
        else:
            raise KeyError(f"unknown domain: {slug}")
        _CACHE[slug] = mod.DOMAIN
    return _CACHE[slug]


def for_fixture(path: str | None) -> Domain:
    """A task names the fixture it runs against, and that file names its business."""
    name = str(path or "").replace(chr(92), "/").rsplit("/", 1)[-1]
    return get("expense" if name.startswith("expense") else "desk")


def slugs() -> list[str]:
    return ["desk", "expense"]