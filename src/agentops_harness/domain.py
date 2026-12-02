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
    # The version the runtime itself read when it issued the operation id. The number a
    # model sends is a claim about the record; this is the runtime's own reading, and when
    # the record moves in between, only this one can tell. Rules that decide whether a
    # write is safe compare against version_checked, never against the claim.
    held_version: int | None = None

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