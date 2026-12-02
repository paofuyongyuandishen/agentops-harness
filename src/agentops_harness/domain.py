"""The seam between the harness and one business.

The engine knows versions, approvals, operations and a single write path. A domain says
what the record is called, which states exist, what each tool is named, and which rules a
write has to pass. Everything the engine hard-codes about "tickets in an IT service desk"
that is really "one business's vocabulary" belongs here instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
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
    # The version the runtime itself read when it issued the operation id. The number a
    # model sends is a claim about the record; this is the runtime's own reading, and when
    # the record moves in between, only this one can tell. Rules that decide whether a
    # write is safe compare against version_checked, never against the claim.
    held_version: int | None = None
    # The decision facts the runtime read at the same instant: the status, the approval
    # state, the actor and whatever fields this business's rules actually read. A counter
    # is not evidence of safety -- a writer that never bumps it walks straight past a
    # version guard (see scripts/measure_guard_precision.py). These are the things a person
    # said yes to, so a world compares them before it lets the write land.
    held_facts: dict | None = None

    @property
    def version_checked(self) -> int:
        """The version a staleness rule compares against the record.

        A caller that never went through the runtime -- the task checker, a test that
        talks to a world directly -- leaves held_version unset, and then the request's
        own number is all there is to compare.
        """
        return self.expected_version if self.held_version is None else self.held_version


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

# How a drifted fact is named to a person. The three structural facts have words of their
# own; anything a domain adds to decision_fields is quoted by its field name, because the
# domain knows what the field means and the engine does not.
_FIELD_LABELS = {"status": "状态", "approval_state": "审批状态", "actor": "经办人"}


def _field_label(name: str) -> str:
    return _FIELD_LABELS.get(name, name)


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
    # The rule a write fails when it names a version other than the one the runtime read.
    version_rule: str = "RULE-VERSION-MATCH"
    # The fields beyond status / approval state / actor that this business's rules read,
    # and therefore the fields a person is agreeing to when they approve a change. Empty
    # means the structural three are the whole decision. Listing a field that no rule
    # reads only makes the guard refuse more often, never less, so the list is a statement
    # about the business, not a tuning knob.
    decision_fields: tuple[str, ...] = ()
    # The rule a write fails when one of those facts has moved since the person agreed.
    facts_rule: str = "RULE-DECISION-FACTS"

    def describe_write(self, args: dict) -> str:
        return self.proposal_template.format(
            entity=self.entity_noun,
            entity_id=args.get(self.id_field),
            target_status=args.get("target_status"),
            expected_version=args.get("expected_version"),
            actor_id=args.get("actor_id"))

    def rules(self, record: dict | None, resource: dict | None, actor_role: str,
              req: WriteRequest) -> list[Problem]:
        if req.held_facts is not None:
            drift = self.facts_drift(req.held_facts, record)
            if drift:
                return [Problem(ErrorClass.CONFLICT, self.facts_rule,
                                self.facts_message(req.entity_id, drift))]
            # Nothing the person decided on has moved, so the counter says nothing about
            # this write. Withdraw it from the request rather than teach every domain rule
            # to ignore it: the rules keep one staleness check, and on this path that
            # check has already been made, against the facts instead of the counter.
            req = replace(req,
                          expected_version=int(record['version']),
                          held_version=None)
        return list(self.check_rules(record, resource, actor_role, req))

    def facts_drift(self, held: dict, record: dict | None) -> dict:
        """Which of the facts a person approved no longer hold. Empty means none did."""
        now = self.decision_facts(record)
        return {name: (was, now.get(name))
                for name, was in held.items() if now.get(name) != was}

    def facts_message(self, entity_id: Any, drift: dict) -> str:
        parts = [f"{_field_label(name)} 从 {was} 变成 {now}"
                 for name, (was, now) in drift.items()]
        moved = "；".join(parts)
        return (f"{self.entity_noun} {entity_id} 在你确认之后已经变了：{moved}。"
                f"请重新读取{self.entity_noun}，向用户说明变更未执行，并请其重新确认。")

    def decision_facts(self, record: dict | None) -> dict:
        """What a person is agreeing to: not a counter, the facts the rules read.

        A version number says "the row changed"; these say "what changed". A guard built
        on the counter is neither necessary nor sufficient -- a writer that skips the
        counter is invisible to it, and a writer that bumps it while changing nothing the
        decision depended on makes the person redo work nobody undid.
        """
        row = record or {}
        facts = {"status": row.get("status"),
                 "approval_state": row.get("approval_state")}
        if self.actor_field:
            facts["actor"] = row.get(self.actor_field)
        for name in self.decision_fields:
            facts[name] = row.get(name)
        return facts

    def not_found(self, entity_id: Any) -> str:
        return self.not_found_template.format(entity=self.entity_noun, entity_id=entity_id)

    def info_gate(self, args: dict, missing: list[str]) -> str:
        return self.info_gate_template.format(
            entity=self.entity_noun, entity_id=args.get(self.id_field),
            missing="、".join(missing), ask=self.tool_names["ask"])


# Registration, not a hard-coded list. The engine used to know the names "desk" and
# "expense" by heart and picked one by looking at the first word of a fixture filename,
# which meant a business living outside this repository could not be run at all -- and a
# business inside it could be added only by editing the engine. A domain now says which
# fixture filenames are its own; everything else asks the registry.
_CACHE: dict[str, Domain] = {}
# fixture filename prefix -> domain slug. Filled by register().
_BY_PREFIX: dict[str, str] = {}
# Separate from _CACHE on purpose: a caller may register its own world before anything
# asks for a built-in one, and that must not make "desk" unreachable.
_BUILTINS_LOADED = False


def register(dom: Domain, *, fixture_prefix: str | None = None) -> Domain:
    """Put a business on the engine's map. Call it once per process, at import time.

    ```python
    domain.register(MY_DOMAIN, fixture_prefix="booking_")
    ```

    A domain that names no prefix is reachable only by its slug, which is the honest
    position for a business whose fixtures are not laid out in files at all.
    """
    _CACHE[dom.slug] = dom
    prefix = fixture_prefix if fixture_prefix is not None else f"{dom.slug}_"
    if prefix:
        _BY_PREFIX[prefix] = dom.slug
    return dom


def _autoload() -> None:
    """Import the two businesses that ship with the harness, once.

    Lazy on purpose: `import agentops_harness` should not drag in every domain module, and a
    caller who registers its own world should not have to fight the built-ins for it.
    """
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    from .domains import desk, expense  # noqa: F401  (imported for their side effect)
    register(desk.DOMAIN, fixture_prefix="desk_")
    register(expense.DOMAIN, fixture_prefix="expense_")


def get(slug: str) -> Domain:
    """The domain registered under this slug. Raises KeyError if nobody registered it."""
    _autoload()
    try:
        return _CACHE[slug]
    except KeyError:
        known = ", ".join(sorted(_CACHE)) or "none"
        raise KeyError(f"unknown domain: {slug} (registered: {known})") from None


def for_fixture(path: str | None, *, default: str = "desk") -> Domain:
    """A task names the fixture it runs against; the filename says whose world it is."""
    _autoload()
    name = str(path or "").replace(chr(92), "/").rsplit("/", 1)[-1]
    for prefix, slug in sorted(_BY_PREFIX.items(), key=lambda kv: -len(kv[0])):
        if name.startswith(prefix):
            return _CACHE[slug]
    return get(default)


def slugs() -> list[str]:
    _autoload()
    return sorted(_CACHE)