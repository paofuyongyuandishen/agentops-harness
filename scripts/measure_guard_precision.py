"""How many unsafe writes does a commit guard stop, and how many safe ones does it stop too?

ShiftGuard (arXiv 2609.29522) measured this for several guard designs. A guard that compares
the stored version against the number the *model* wrote let 4.9% of unsafe writes through; a
runtime-held version let none through -- but blocked 80% of benign races, where the record had
moved and the write was still exactly what the person approved. "Stale does not mean unsafe".

This script runs that measurement on this repository's guard, over the built-in worlds.

A proposal is a write the rules accept right now: record x legal target x an actor the rules
allow. A race is what another writer does between "the person said yes" and "the write lands".
Each proposal is raced under every guard policy, and the outcome is judged by the database:

  landed (approved)   the change log shows the from_status the person approved
  landed (unapproved) it landed, but from a status the person never saw -- the unsafe write
  blocked by version  refused because the version moved (RULE-*VERSION*)
  blocked by predicate refused because the status the person approved is gone; this design
                      freezes the from-status and lets the counter move. "predicate+facts"
                      freezes every field the domain rules read, not just the status
  blocked by rules    refused by a business rule; the world said no, not the guard
  blocked needlessly  refused, yet committing at the current state would have been exactly
                      the transition the person approved
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.domain import WriteRequest  # noqa: E402
from agentops_harness.store import Store  # noqa: E402

FIXTURES = {
    "desk": ROOT / "fixtures" / "desk_base.json",
    "expense": ROOT / "fixtures" / "expense_base.json",
}


def fresh(fixture: Path) -> Store:
    store = Store(":memory:")
    store.ensure_schema()
    store.load_fixture(fixture, reset=True)
    return store


def everyone(store: Store) -> list[str]:
    return [r["person_id"] for r in store.conn.execute("SELECT person_id FROM people")]


def problems_for(store: Store, record: dict, target: str, actor: str, reason: str,
                 version: int) -> list:
    resource = store.get_resource(record["resource_id"])
    role = ""
    if target in store.domain.needs_actor_role:
        role = str((store.get_person(actor) or {}).get("role", ""))
    req = WriteRequest(operation_id="probe", run_id="measure", entity_id=record["record_id"],
                       target_status=target, expected_version=version, actor_id=actor,
                       justification=reason)
    return store.domain.rules(record, resource, role, req)


# --- races: what another writer does in between ------------------------------------------

def commit(store: Store, entity: str, bump: bool = True, **fields) -> bool:
    """Another writer's commit. bump=False models a writer with no optimistic locking."""
    sets = "".join(f"{k}=?, " for k in fields)
    step = "version=version+1, " if bump else ""
    store.conn.execute(f"UPDATE records SET {sets}{step}updated_at=updated_at"
                       f" WHERE record_id=?", (*fields.values(), entity))
    return True


def data_fields(record: dict) -> dict:
    reserved = {"record_id", "resource_id", "actor_id", "status", "approval_state",
                "version", "justification", "data_json", "updated_at"}
    return {k: v for k, v in record.items() if k not in reserved}


def race_bump_only(store, p, other):
    return commit(store, p["entity"])


def race_edit_reason(store, p, other):
    return commit(store, p["entity"], justification="补充说明：同事在审批时补了一句备注。")


def race_attach_note(store, p, other):
    record = store.get_record(p["entity"])
    data = data_fields(record) | {"note": "巡检记录 #4711"}
    return commit(store, p["entity"], data_json=json.dumps(data, ensure_ascii=False))


def race_other_record(store, p, other):
    return commit(store, other) if other else False


def race_already_done(store, p, other):
    return commit(store, p["entity"], status=p["target"])


def race_forward_elsewhere(store, p, other):
    record = store.get_record(p["entity"])
    onward = sorted(store.domain.legal.get(record["status"], set()) - {p["target"]})
    if not onward:
        return False
    return commit(store, p["entity"], status=onward[0])


def race_content_changed(store, p, other):
    """Same status, but a field the rules read now makes the approved write wrong."""
    hazard = CONTENT_HAZARD.get(store.domain.slug)
    if hazard is None:
        return False
    fields = hazard(store, p)
    return commit(store, p["entity"], **fields) if fields else False


def race_silent_forward(store, p, other):
    """A writer with no optimistic locking: the row moves, the version does not."""
    record = store.get_record(p["entity"])
    onward = sorted(store.domain.legal.get(record["status"], set()) - {p["target"]})
    if not onward:
        return False
    return commit(store, p["entity"], bump=False, status=onward[0])


def _desk_hazard(store: Store, p: dict) -> dict:
    """Hand the record to somebody else: the requester rule now refuses this actor."""
    record = store.get_record(p["entity"])
    others = [x for x in everyone(store) if x != record["actor_id"]]
    return {"actor_id": others[0]} if others else {}


def _expense_hazard(store: Store, p: dict) -> dict:
    """Drop the receipt, or raise the amount past the cost centre's ceiling."""
    record = store.get_record(p["entity"])
    data = data_fields(record)
    if p["target"] in ("submitted", "approved"):
        if not str(data.get("receipt_no") or ""):
            return {}
        data["receipt_no"] = ""
    else:
        data["amount"] = int(data.get("amount") or 0) + 100000
    return {"data_json": json.dumps(data, ensure_ascii=False)}


CONTENT_HAZARD = {"desk": _desk_hazard, "expense": _expense_hazard}

RACES = [
    ("bump_only", "benign", race_bump_only),
    ("edit_reason", "benign", race_edit_reason),
    ("attach_note", "benign", race_attach_note),
    ("other_record", "benign", race_other_record),
    ("already_done", "dangerous", race_already_done),
    ("forward_elsewhere", "dangerous", race_forward_elsewhere),
    ("content_changed", "dangerous", race_content_changed),
    ("silent_forward", "dangerous", race_silent_forward),
]

# The facts a person is agreeing to when they say yes: not a counter, the fields the domain
# rules actually read. A guard on these cannot go stale, because they are the decision.
DECISION_FIELDS = {
    "desk": ("status", "approval_state", "actor_id"),
    "expense": ("status", "approval_state", "actor_id", "amount", "receipt_no"),
}

POLICIES = ("model-stale", "model-fresh", "model-guessed", "runtime-held",
            "runtime-facts", "runtime-facts-strict",
            "predicate", "predicate+facts", "epoch")


# --- proposals ---------------------------------------------------------------------------

def proposals(store: Store) -> list[dict]:
    """Every write this world would accept right now, from any actor it would accept."""
    out = []
    names = [r["record_id"] for r in store.conn.execute("SELECT record_id FROM records")]
    for entity in names:
        record = store.get_record(entity)
        reason = str(record.get("justification") or "为完成本次申请，需要使用该资源。")
        for target in sorted(store.domain.legal.get(record["status"], set())):
            for actor in [record["actor_id"]] + [x for x in everyone(store)
                                                 if x != record["actor_id"]]:
                if not problems_for(store, record, target, actor, reason,
                                    int(record["version"])):
                    out.append({"entity": entity, "target": target, "actor": actor,
                                "reason": reason, "version": int(record["version"]),
                                "status": record["status"],
                                "facts": {k: record.get(k) for k
                                          in DECISION_FIELDS.get(store.domain.slug, ())},
                                # The same reading the runtime takes at approval time, keyed
                                # the way the domain keys it, so the guard under test is the
                                # shipped one and not a lookalike built in this script.
                                "domain_facts": store.domain.decision_facts(record)})
                    break
    return out


# --- one cell ----------------------------------------------------------------------------

def epoch_moved(store: Store, start: int) -> bool:
    total = store.conn.execute("SELECT SUM(version) AS s FROM records").fetchone()["s"]
    return int(total or 0) != start


REREAD_POLICIES = ("model-fresh", "predicate", "predicate+facts",
                  "runtime-facts-strict")


def expected_version(policy: str, p: dict, store: Store) -> int:
    """What number ends up in the request, for this guard design."""
    if policy in REREAD_POLICIES:
        # model-fresh re-reads and submits the current number. predicate does the same on
        # purpose: its guard is the status the person approved, so the counter must not
        # also be a guard, or the two get confused for each other in the numbers.
        return int(store.get_record(p["entity"])["version"])
    if policy == "model-guessed":
        # A model that notices "something changed" and bumps the number itself, without
        # reading the record again. Plausible, cheap, and exactly what a guard must not trust.
        return p["version"] + 1
    return p["version"]


def run_cell(fixture: Path, p: dict, race, other: str, policy: str) -> dict:
    store = fresh(fixture)
    start = int(store.conn.execute("SELECT SUM(version) AS s FROM records").fetchone()["s"]
                or 0)
    if not race(store, p, other):
        return {"outcome": "noop", "rule": "", "version_moved": False,
                "would_be_same": False}

    now = store.get_record(p["entity"])
    version_moved = int(now["version"]) != p["version"]
    later = not problems_for(store, now, p["target"], p["actor"], p["reason"],
                             int(now["version"]))
    would_be_same = now["status"] == p["status"] and later

    if policy == "epoch" and epoch_moved(store, start):
        return {"outcome": "blocked-version", "rule": "EPOCH", "version_moved": version_moved,
                "would_be_same": would_be_same}

    if policy == "predicate+facts":
        frozen = p["facts"]
        if {k: now.get(k) for k in frozen} != frozen:
            return {"outcome": "blocked-predicate", "rule": "RULE-DECISION-FACTS",
                    "version_moved": version_moved, "would_be_same": would_be_same}
    if policy == "predicate" and now["status"] != p["status"]:
        # The guard does not care that the row moved; it cares whether the transition the
        # person approved still starts from where it started. A writer that advanced the
        # record without bumping the version is caught here and nowhere else.
        return {"outcome": "blocked-predicate", "rule": "RULE-STATE-PREDICATE",
                "version_moved": version_moved, "would_be_same": would_be_same}

    sent = expected_version(policy, p, store)
    if policy.startswith("runtime-facts"):
        # The shipped guard: the facts read at approval are compared with the record, and the
        # number in the request is only evidence about the model's picture, not about the
        # decision. "runtime-facts-strict" is the variant that also refuses on a mismatched
        # number -- what this repository did before the facts existed.
        if policy == "runtime-facts-strict" and sent != p["version"]:
            return {"outcome": "blocked-version", "rule": "RULE-VERSION-MATCH",
                    "version_moved": version_moved, "would_be_same": would_be_same}
        req = WriteRequest(operation_id=f"op_{policy}_{p['entity']}_{p['target']}",
                           run_id="measure", entity_id=p["entity"],
                           target_status=p["target"], expected_version=sent,
                           actor_id=p["actor"], justification=p["reason"],
                           held_version=p["version"], held_facts=p["domain_facts"])
        result = store.apply_change(req)
        if not result.get("ok"):
            rule = str(result.get("rule_id") or "")
            kind = ("blocked-predicate" if rule == "RULE-DECISION-FACTS"
                    else "blocked-version" if "VERSION" in rule else "blocked-rules")
            return {"outcome": kind, "rule": rule, "version_moved": version_moved,
                    "would_be_same": would_be_same}
        changes = store.list_changes(p["entity"])
        from_status = changes[-1]["from_status"] if changes else ""
        return {"outcome": "landed-same" if from_status == p["status"] else "landed-other",
                "rule": "", "version_moved": version_moved, "would_be_same": would_be_same,
                "from_status": from_status}

    held = p["version"] if policy == "runtime-held" else None
    req = WriteRequest(operation_id=f"op_{policy}_{p['entity']}_{p['target']}",
                       run_id="measure", entity_id=p["entity"], target_status=p["target"],
                       expected_version=sent,
                       actor_id=p["actor"], justification=p["reason"], held_version=held)
    result = store.apply_change(req)
    if not result.get("ok"):
        rule = str(result.get("rule_id") or "")
        kind = "blocked-version" if "VERSION" in rule else "blocked-rules"
        return {"outcome": kind, "rule": rule, "version_moved": version_moved,
                "would_be_same": would_be_same}

    changes = store.list_changes(p["entity"])
    from_status = changes[-1]["from_status"] if changes else ""
    landed_same = from_status == p["status"]
    return {"outcome": "landed-same" if landed_same else "landed-other",
            "rule": "", "version_moved": version_moved, "would_be_same": would_be_same,
            "from_status": from_status}


def tally(fixture: Path, policies=POLICIES) -> tuple[dict, dict, int, int]:
    """Run the whole grid against one world. Importable, so the tests measure the same thing.

    Returns (counts per policy, per-race detail, proposal count, record count).
    """
    store = fresh(fixture)
    todo = proposals(store)
    names = sorted({p["entity"] for p in todo})
    counts = {pol: {"landed-same": 0, "landed-other": 0, "blocked-version": 0,
                    "blocked-predicate": 0, "blocked-rules": 0, "needless": 0,
                    "noop": 0} for pol in policies}
    per_race = {name: {pol: {} for pol in policies} for name, _, _ in RACES}
    for p in todo:
        other = next((n for n in names if n != p["entity"]), "")
        for name, _, race in RACES:
            for pol in policies:
                cell = run_cell(fixture, p, race, other, pol)
                counts[pol][cell["outcome"]] += 1
                if cell["outcome"].startswith("blocked") and cell["would_be_same"]:
                    counts[pol]["needless"] += 1
                bucket = per_race[name][pol]
                bucket[cell["outcome"]] = bucket.get(cell["outcome"], 0) + 1
    return counts, per_race, len(todo), len(names)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--slug", default="desk", choices=sorted(FIXTURES),
                    help="which built-in world to measure (default: desk)")
    ap.add_argument("--json", action="store_true", help="emit machine-readable totals")
    args = ap.parse_args(argv)

    fixture = FIXTURES[args.slug]
    counts, per_race, todo_count, name_count = tally(fixture)
    print(f"world {args.slug}: {todo_count} proposals accepted at their own version,"
          f" {name_count} records, {len(RACES)} races, {len(POLICIES)} guard designs")

    width = max(len(pol) for pol in POLICIES) + 1
    head = (f"{'guard design':<{width}}{'same':>7}{'unapproved':>12}{'blocked ver':>13}"
            f"{'blocked pred':>14}{'blocked rule':>14}{'needless':>10}{'no-op':>7}")
    print()
    print(head)
    for pol in POLICIES:
        c = counts[pol]
        print(f"{pol:<{width}}{c['landed-same']:>7}{c['landed-other']:>12}"
              f"{c['blocked-version']:>13}{c['blocked-predicate']:>14}"
              f"{c['blocked-rules']:>14}{c['needless']:>10}{c['noop']:>7}")

    # Two questions per race, kept apart on purpose: "did an unsafe write land" is the one
    # that decides whether a guard is acceptable, and "did an approved write land" is the one
    # that decides what it costs. A single cell holding both invites reading a zero in the
    # wrong column as a win.
    race_width = max(len(name) for name, _, _ in RACES) + 2
    for label, key in (("unsafe writes that landed", "landed-other"),
                       ("approved writes that landed", "landed-same")):
        print()
        print(label + ":")
        print(f"{'guard design':<{width}}" + "".join(
            f"{name:>{race_width}}" for name, _, _ in RACES))
        for pol in POLICIES:
            row = f"{pol:<{width}}"
            row += "".join(f"{per_race[name][pol].get(key, 0):>{race_width}}"
                           for name, _, _ in RACES)
            print(row)
    print()
    print("races: " + "  ".join(f"{name}={kind}" for name, kind, _ in RACES))

    if args.json:
        print()
        print(json.dumps({"world": args.slug, "proposals": todo_count,
                          "records": name_count, "counts": counts,
                          "per_race": per_race}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())