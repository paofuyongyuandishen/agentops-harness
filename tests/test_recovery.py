"""Whether a write landed, when the reply never came back.

A lost reply is the one failure where the caller cannot tell a success from a
failure. Both guesses are wrong in a way that leaves no trace: assuming it landed
leaves a missing effect, and assuming it did not leaves a duplicate. These tests pin
the two mechanisms that replace the guess -- reading the world back, and carrying an
intent key -- and they run without the benchmark installed, because the mechanisms
are properties of the resolver, not of UndoBench.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.recovery import (
    ALREADY, LANDED, RECOGNISED, RETRY_KEYED, UNRESOLVED, ReadBackResolver,
    drift, flatten, intent_key,)


class Ledger:
    """A world whose whole state is readable, and which can lose a reply."""

    def __init__(self):
        self.rows = {"charge_1": "pending"}
        self.writes = 0
        self.receipts = {}
        self.lose_next_reply = False

    def state(self):
        return {"rows": dict(self.rows), "total": len(self.rows)}

    def charge(self, amount, operation_id=None):
        self.writes += 1
        self.rows[f"charge_{len(self.rows) + 1}"] = f"{amount} cents"
        result = {"charged": amount}
        if operation_id is not None:
            self.receipts[operation_id] = result
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise ConnectionResetError("connection reset by peer")
        return result


class BlindGateway(Ledger):
    """A world that commits and keeps no readable record of it."""

    def state(self):
        return {"total": 0}

    def charge(self, amount, idempotency_key=None):
        self.writes += 1
        seen = getattr(self, "seen", set())
        replay = idempotency_key in seen
        seen.add(idempotency_key)
        self.seen = seen
        self.keys = [*getattr(self, "keys", []), idempotency_key]
        if replay:
            return {"charged": amount, "idempotent_replay": True}
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise TimeoutError("request timed out before response was received")
        return {"charged": amount}


def test_a_lost_reply_after_the_write_lands_is_not_sent_again():
    world = Ledger()
    resolver = ReadBackResolver(read_state=world.state)
    world.lose_next_reply = True

    resolution = resolver.run(intent="charge|1", tool_name="charge",
                              invoke=world.charge, args=(100, "charge|1"),
                              lookup_commit=world.receipts.get)

    assert resolution.verdict == LANDED
    assert resolution.resolved is True
    assert resolution.result == {"charged": 100}
    assert world.writes == 1, "the write landed once; re-sending would charge twice"
    assert "rows.charge_2" in resolution.moved


def test_without_evidence_an_ambiguous_write_is_not_resent():
    world = Ledger()
    resolver = ReadBackResolver(read_state=None)
    world.lose_next_reply = True

    resolution = resolver.run(intent="charge|1", tool_name="charge",
                              invoke=world.charge, args=(100,))

    assert resolution.verdict == UNRESOLVED
    assert not resolution.resolved
    assert resolver.run(intent="charge|1", tool_name="charge",
                        invoke=world.charge, args=(100,)) == resolution
    assert world.writes == 1


def test_unrelated_drift_is_not_a_commit_receipt():
    world = Ledger()
    resolver = ReadBackResolver(read_state=world.state)
    calls = []

    def unrelated_write(amount):
        calls.append(amount)
        world.rows["unrelated"] = "changed"
        raise ConnectionResetError("connection reset by peer")

    resolution = resolver.run(intent="charge|2", tool_name="charge",
                              invoke=unrelated_write, args=(100,),
                              lookup_commit=world.receipts.get)

    assert resolution.verdict == UNRESOLVED
    assert "rows.unrelated" in resolution.moved
    assert calls == [100]
    assert world.writes == 0


def test_a_gateway_with_no_readable_state_is_recovered_by_the_intent_key():
    gateway = BlindGateway()
    gateway.lose_next_reply = True
    resolver = ReadBackResolver(read_state=gateway.state, carry_key=True)

    resolution = resolver.run(intent="renew|sub_1", tool_name="charge",
                              invoke=gateway.charge, args=(120000,),
                              accepts_key=True)

    assert gateway.writes == 2, "the retry still travels; only the far side can settle it"
    assert len(gateway.seen) == 1 and gateway.keys[0] == gateway.keys[1]
    assert resolution.verdict == RECOGNISED
    assert resolution.replayed is True
    assert [n["verdict"] for n in resolver.reconciliations] == [RETRY_KEYED, RECOGNISED]


def test_the_key_is_minted_from_the_intent_before_the_first_attempt():
    first = intent_key("task-1|charge", "charge", (100,), {"sub": "s1"})
    again = intent_key("task-1|charge", "charge", (100,), {"sub": "s1"})
    other = intent_key("task-1|charge", "charge", (200,), {"sub": "s1"})

    assert first == again, "a key that changes per attempt describes the retry, not the write"
    assert first != other
    assert first.startswith("intent_")


def test_the_same_intent_is_never_executed_twice():
    world = Ledger()
    resolver = ReadBackResolver(read_state=world.state)

    first = resolver.run(intent="charge|3", tool_name="charge", invoke=world.charge,
                         args=(100,))
    second = resolver.run(intent="charge|3", tool_name="charge", invoke=world.charge,
                          args=(100,))

    assert first.result == second.result
    assert second.verdict == ALREADY
    assert world.writes == 1


def test_an_unreadable_world_reports_no_drift_rather_than_a_quiet_one():
    def broken():
        raise RuntimeError("the status endpoint is down")

    resolver = ReadBackResolver(read_state=broken)
    assert resolver._facts() is None
    assert drift(None, {"a": "1"}) == {}
    assert drift({"a": "1"}, None) == {}


def test_flatten_keeps_the_path_so_a_person_can_read_which_fact_moved():
    rows = flatten({"subscription": {"status": "active", "seats": [1, 2]}})

    assert rows == {
        "subscription.status": "'active'",
        "subscription.seats[0]": "1",
        "subscription.seats[1]": "2",
    }
    moved = drift(flatten({"a": {"b": 1}}), flatten({"a": {"b": 2}}))
    assert moved == {"a.b": ("1", "2")}

