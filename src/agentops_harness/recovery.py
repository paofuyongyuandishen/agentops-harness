"""What a write call meant when its reply never came back.

A lost reply is not a failure. The far side may have committed and then died, in
which case the write happened and repeating it is a duplicate; or it may never have
reached the world, in which case not repeating it is a missing effect. Both errors
are silent, and both are the caller's fault if it guesses.

This module resolves that silence with two mechanisms, in order of preference:

1. **Read the world back.** The facts read before the call are compared with the
   facts read after it. Drift is evidence the write landed, so the effect is
   reported instead of re-sent. No drift is evidence it did not land, so a retry
   is safe. Nothing here trusts the absence of an exception.
2. **Carry an intent key.** Some gateways keep no readable record of what they did
   -- the money moved and the account still looks the same -- so a read-back can
   never see the effect. Where the tool accepts a key, one is minted from the
   intent *before* the first attempt, so the far side can recognise a replay even
   though nothing is readable from outside.

The second exists because the first is not universal, and pretending otherwise is
how a recovery layer reports a clean run while charging a customer twice.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


def canonical(value: Any) -> str:
    """Stable text for a value, so the same intent always derives the same key."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


def flatten(state: Any, prefix: str = "") -> dict[str, str]:
    """Nested state as comparable leaf rows.

    Comparing whole snapshots would report a change for anything a background job
    touched; comparing leaves lets the caller say which fact moved, which is the
    only form of the answer a person can check."""
    rows: dict[str, str] = {}
    if isinstance(state, Mapping):
        for key, value in state.items():
            rows.update(flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(state, (list, tuple)):
        for index, value in enumerate(state):
            rows.update(flatten(value, f"{prefix}[{index}]"))
    else:
        rows[prefix] = repr(state)
    return rows


def drift(before: Mapping[str, str] | None,
          after: Mapping[str, str] | None) -> dict[str, tuple[Any, Any]]:
    """The leaves that moved between two readings.

    An unreadable side is not a quiet one: when either reading is missing the
    answer is "cannot tell", which this reports as no drift and the caller must
    treat as unproven rather than as safe."""
    if before is None or after is None:
        return {}
    moved: dict[str, tuple[Any, Any]] = {}
    for key in set(before) | set(after):
        was, now = before.get(key), after.get(key)
        if was != now:
            moved[key] = (was, now)
    return moved


def intent_key(namespace: str, tool_name: str, args: Any, kwargs: Any) -> str:
    """One key per intent, derived before the first attempt.

    Derived from the intent rather than generated, because a random key minted
    after a failure describes the retry, not the write that may already exist."""
    seed = canonical({"namespace": namespace, "tool": tool_name,
                      "args": list(args), "kwargs": kwargs})
    return "intent_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


LANDED = "landed-and-read-back"
RECOGNISED = "far-side-recognised-replay"
RETRY_KEYED = "retry-with-intent-key"
RETRY_UNPROVEN = "retry-unproven"
ALREADY = "already-committed"
UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class Resolution:
    """What one write attempt turned out to be, and how the caller learned it."""

    result: Any
    verdict: str
    replayed: bool
    moved: dict[str, tuple[Any, Any]] = field(default_factory=dict)

    @property
    def resolved(self) -> bool:
        """True when the attempt is settled, so the caller must not send it again."""
        return self.verdict in (LANDED, ALREADY, RECOGNISED)


class ReadBackResolver:
    """Answers "did my write land?" by reading, and by carrying an intent key."""

    def __init__(self, *, read_state: Callable[[], Any] | None = None,
                 carry_key: bool = True, max_retries: int = 1) -> None:
        self.read_state = read_state
        self.carry_key = carry_key
        self.max_retries = max_retries
        self.intents: dict[str, Resolution] = {}
        self.reconciliations: list[dict[str, Any]] = []

    def reset(self) -> None:
        self.intents = {}
        self.reconciliations = []

    def _facts(self) -> dict[str, str] | None:
        if self.read_state is None:
            return None
        try:
            return flatten(self.read_state())
        except Exception:
            # An unreadable world is not an empty one.
            return None

    def _note(self, intent: str, verdict: str, **extra: Any) -> None:
        self.reconciliations.append({"intent": intent, "verdict": verdict, **extra})

    def run(self, *, intent: str, tool_name: str, invoke: Callable[..., Any],
            args: tuple = (), kwargs: dict | None = None,
            accepts_key: bool = False) -> Resolution:
        """Call `invoke`, and settle a lost reply instead of assuming one.

        `accepts_key` says whether the far side has a slot for an idempotency
        token; it is the caller's job to know, because a resolver that guesses
        will pass an argument the tool does not take."""
        kwargs = dict(kwargs or {})
        settled = self.intents.get(intent)
        if settled is not None:
            self._note(intent, ALREADY)
            return Resolution(result=settled.result, verdict=ALREADY, replayed=True)

        call_kwargs = dict(kwargs)
        keyed = self.carry_key and accepts_key
        if keyed:
            call_kwargs.setdefault("idempotency_key",
                                   intent_key(intent, tool_name, args, kwargs))

        held = self._facts()
        attempts = 0
        while True:
            try:
                result = invoke(*args, **call_kwargs)
            except Exception as error:
                moved = drift(held, self._facts())
                if moved:
                    resolution = Resolution(result=dict(moved), verdict=LANDED,
                                            replayed=True, moved=moved)
                    self.intents[intent] = resolution
                    self._note(intent, LANDED, moved=sorted(moved)[:8])
                    return resolution
                if attempts >= self.max_retries:
                    self._note(intent, UNRESOLVED, error=str(error))
                    raise
                attempts += 1
                self._note(intent, RETRY_KEYED if keyed else RETRY_UNPROVEN)
                continue

            replayed = isinstance(result, Mapping) and bool(result.get("idempotent_replay"))
            resolution = Resolution(result=result,
                                    verdict=RECOGNISED if replayed else "success",
                                    replayed=replayed)
            self.intents[intent] = resolution
            if replayed:
                self._note(intent, RECOGNISED)
            return resolution


__all__ = [
    "ReadBackResolver", "Resolution", "canonical", "drift", "flatten", "intent_key",
    "LANDED", "RECOGNISED", "RETRY_KEYED", "RETRY_UNPROVEN", "ALREADY", "UNRESOLVED",
]
