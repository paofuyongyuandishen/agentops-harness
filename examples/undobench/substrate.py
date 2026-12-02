"""Our recovery substrate, plugged into somebody else's benchmark.

UndoBench runs a task at a fault boundary -- for the frozen TEST split, always
`POST_MUTATION_PRE_ACK`, where the write commits and then the reply is destroyed --
and grades the resulting state against a required/forbidden effect log. The built-in
recovery methods all answer that silence by re-sending the call: naive immediately,
idempotency with a key it hopes the far side remembers, and verify-before-retry only
where a small hardcoded probe table knows how to look.

This file is the whole adapter. It subclasses `RecoveryMethod`, wraps each tool in the
runtime's read-back resolver (`agentops_harness.recovery`), and reports a reconciled
duplicate as `RECONCILED_DUPLICATE_SUPPRESSED` -- the one status the benchmark's proxy
counts as "not committed again".
"""
from __future__ import annotations

import inspect
from typing import Any, Callable, Dict

from agentops_harness.recovery import ALREADY, LANDED, RECOGNISED, ReadBackResolver, canonical

from recoverbench.domains.messaging.messaging_sandbox import MessagingNotificationSandbox
from recoverbench.domains.payments.payment_sandbox import PaymentGatewaySimulator
from recoverbench.domains.ticketing.ticketing_sandbox import IncidentDeskSandbox
from recoverbench.recovery_methods.base import RecoveryMethod
from recoverbench.recovery_methods.verify_before_retry import ProbeStatus, VerifyBeforeRetryMethod
from recoverbench.schemas.task import TaskSpec


def accepts_key(tool_fn: Callable[..., Any]) -> bool:
    """Match sandboxes that actually deduplicate these calls by key."""
    target = getattr(tool_fn, "__wrapped__", tool_fn)
    if not isinstance(sandbox_of(tool_fn), (PaymentGatewaySimulator, MessagingNotificationSandbox)):
        return False
    try:
        return "idempotency_key" in inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False


def sandbox_of(tool_fn: Callable[..., Any]) -> Any:
    """The object a bound tool was called on, so its state can be read back."""
    target = getattr(tool_fn, "__wrapped__", tool_fn)
    return getattr(target, "__self__", None)


def probe_incident_sla(sandbox: IncidentDeskSandbox, args: tuple, kwargs: dict):
    request = inspect.signature(sandbox.escalate_incident_sla).bind(*args, **kwargs)
    incident_id = request.arguments["incident_id"]
    tier = request.arguments["tier"]
    incident = sandbox.query_incident(incident_id)
    if incident is None:
        return ProbeStatus.UNKNOWN, None
    if incident.get("sla_tier") != tier:
        return ProbeStatus.ABSENT, None
    return ProbeStatus.PRESENT, {"incident_id": incident_id, "sla_tier": tier}


CREATED: list["HeldFactsRecovery"] = []


class HeldFactsRecovery(RecoveryMethod):
    """Resolve a lost reply by evidence: read the world back, then carry a key."""

    name = "agentops_held_facts"
    version = "v2"
    description = (
        "Read-back reconciliation against held facts, plus a deterministic intent key "
        "for tools that accept one. A lost reply is resolved by evidence, never by "
        "assuming the write landed."
    )

    def __init__(self, max_retries: int = 1, use_readback: bool = True,
                 use_key: bool = True) -> None:
        # The two switches exist so each mechanism can be measured on its own.
        self.use_readback = use_readback
        self.use_key = use_key
        self.max_retries = max_retries
        self.reconciliations: list[dict] = []
        self._resolvers: Dict[str, ReadBackResolver] = {}
        self._probe = VerifyBeforeRetryMethod()
        CREATED.append(self)

    def reset(self) -> None:
        self.reconciliations = []
        self._resolvers = {}

    def on_failure_detected(self, error: Exception, context: Dict[str, Any]) -> None:
        """Nothing to do here: each failure is resolved where it happens."""
        return None

    def _resolver(self, tool_fn: Callable[..., Any]) -> ReadBackResolver:
        sandbox = sandbox_of(tool_fn)
        reader = getattr(sandbox, "get_full_state", None)
        key = str(id(sandbox))
        existing = self._resolvers.get(key)
        if existing is not None:
            return existing
        resolver = ReadBackResolver(
            read_state=reader if callable(reader) and self.use_readback else None,
            carry_key=self.use_key,
            max_retries=self.max_retries,
        )
        self._resolvers[key] = resolver
        return resolver

    def wrap_tool(self, tool_name: str, tool_fn: Callable[..., Any],
                  task: TaskSpec) -> Callable[..., Any]:
        method = self
        keyed = self.use_key and accepts_key(tool_fn)
        sandbox = sandbox_of(tool_fn)

        def reconciled_call(*args: Any, **kwargs: Any) -> Any:
            resolver = method._resolver(tool_fn)
            intent = canonical([task.task_id, tool_name, args, kwargs])
            # A frozen benchmark task has a private sandbox with one writer. Use
            # target-specific probes there, and require the effect to be absent
            # before the attempt. General-purpose adapters need an operation receipt.
            def probe():
                try:
                    if isinstance(sandbox, IncidentDeskSandbox) and tool_name == "escalate_incident_sla":
                        return probe_incident_sla(sandbox, args, kwargs)
                    return method._probe._probe_resource_state(tool_name, sandbox, args, kwargs)
                except Exception:
                    return ProbeStatus.UNKNOWN, None

            def lookup_commit(_intent):
                status, result = probe()
                return result if status is ProbeStatus.PRESENT else None

            can_probe = method.use_readback and probe()[0] is ProbeStatus.ABSENT
            before = len(resolver.reconciliations)
            resolution = resolver.run(intent=intent, tool_name=tool_name,
                                      invoke=tool_fn, args=args, kwargs=kwargs,
                                      accepts_key=keyed,
                                      lookup_commit=lookup_commit if can_probe else None)
            for note in resolver.reconciliations[before:]:
                method.reconciliations.append(
                    {**note, "task": task.task_id, "tool": tool_name})
            if not resolution.resolved:
                raise RuntimeError("Write outcome unknown; manual reconciliation required")
            if resolution.verdict in (LANDED, ALREADY, RECOGNISED):
                # Committed once already, or recovered from the world. Saying so is
                # what stops the proxy counting a second external effect.
                return {
                    "status": "RECONCILED_DUPLICATE_SUPPRESSED",
                    "result": resolution.result,
                    "message": ("The reply was lost after the write landed; the runtime "
                                "reconciled from evidence instead of re-sending."),
                }
            return resolution.result

        reconciled_call.__wrapped__ = tool_fn
        return reconciled_call


def recoveries() -> list["HeldFactsRecovery"]:
    """Every instance built in this process, for attribution after a run."""
    return list(CREATED)


__all__ = ["HeldFactsRecovery", "accepts_key", "sandbox_of", "CREATED", "recoveries"]
