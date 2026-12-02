"""A world that is not a table in this repository.

Everything the harness asks of a business is six reads and one write. This file answers
them out of a plain in-memory store, the way a client for somebody else's HTTP service
would, and it adds the two failures such a service hands you all the time: a request that
lands but whose answer never arrives, and a status lookup that cannot answer at all.

Neither of those is modelled by a shared SQLite transaction. That is the point: if the
engine only worked when the business rows and the run ledger were the same commit, then
"resumable" would be a property of one database rather than of the design.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone

from agentops_harness.domain import WriteRequest
from agentops_harness.errors import DomainError, ErrorClass

from .domain import DOMAIN, LEGAL_TRANSITIONS


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RemoteBookingWorld:
    """The business, behind a service boundary.

    Two knobs stand in for the network:

    * ``lose_response_at`` -- on that write attempt the commit happens and then the
      connection drops, so the caller learns nothing. The change is real; the answer is not.
    * ``blind_lookup`` -- ``get_operation`` raises instead of guessing. A world that cannot
      answer must say so; returning "not found" would let the agent conclude the write did
      not happen and send it again.
    """

    def __init__(self, rooms: dict[str, dict], people: dict[str, dict],
                 policies: list[dict], bookings: dict[str, dict],
                 *, lose_response_at: int | None = None,
                 blind_lookup: bool = False) -> None:
        self.domain = DOMAIN
        self.rooms = {k: dict(v) for k, v in rooms.items()}
        self.people = {k: dict(v) for k, v in people.items()}
        self.policies = [dict(p) for p in policies]
        self.bookings = {k: dict(v) for k, v in bookings.items()}
        self.operations: dict[str, dict] = {}
        self.changes: list[dict] = []
        self.writes = 0
        self.lose_response_at = lose_response_at
        self.blind_lookup = blind_lookup

    # -- reads --------------------------------------------------------
    def get_record(self, record_id: str) -> dict | None:
        found = self.bookings.get(record_id)
        return copy.deepcopy(found) if found else None

    def get_resource(self, resource_id: str) -> dict | None:
        found = self.rooms.get(resource_id)
        return copy.deepcopy(found) if found else None

    def get_person(self, person_id: str) -> dict | None:
        found = self.people.get(person_id)
        return copy.deepcopy(found) if found else None

    def search_policies(self, query: str, limit: int = 5) -> list[dict]:
        terms = [t for t in str(query or "").lower().split() if t]
        scored = []
        for row in self.policies:
            blob = f"{row.get('rule_id', '')} {row.get('title', '')} " \
                   f"{row.get('body', '')}".lower()
            score = sum(1 for t in terms if t in blob)
            scored.append((score, row))
        scored.sort(key=lambda pair: (-pair[0], pair[1].get("rule_id", "")))
        hits = [row for score, row in scored if score > 0]
        return copy.deepcopy((hits or [row for _, row in scored])[:limit])

    def get_operation(self, operation_id: str) -> dict | None:
        if self.blind_lookup:
            raise DomainError(ErrorClass.TRANSIENT,
                              "远端服务暂时无法按 operation_id 查询结果，请稍后再查",
                              rule_id="REMOTE-LOOKUP-UNAVAILABLE")
        found = self.operations.get(operation_id)
        return copy.deepcopy(found) if found else None

    def snapshot_state(self, record_id: str) -> dict:
        return {"record": self.get_record(record_id),
                "changes": [dict(c) for c in self.changes
                            if c.get("record_id") == record_id]}

    # -- the one write ------------------------------------------------
    def apply_change(self, req: WriteRequest) -> dict:
        """Decide and change in one breath, the way the port asks.

        The refusal is returned, not raised: a rule the caller can act on is an answer,
        whereas an exception says the service is broken.
        """
        self.writes += 1
        attempt = self.writes

        seen = self.operations.get(req.operation_id)
        if seen is not None:
            if seen["status"] == "committed":
                return {"ok": True, "deduplicated": True,
                        "operation": copy.deepcopy(seen), "result": dict(seen.get("result") or {})}
            return {"ok": False, "deduplicated": True,
                    "error_class": seen.get("error", {}).get("error_class", "unknown"),
                    "rule_id": seen.get("error", {}).get("rule_id"),
                    "message": "该 operation_id 对应的尝试已被拒绝，未产生变更："
                               + str((seen.get("error") or {}).get("message", "")),
                    "retryable": False, "all_problems": (seen.get("error") or {}).get("all_problems", [])}

        booking = self.bookings.get(req.entity_id)
        room = self.rooms.get(str((booking or {}).get("room_id", ""))) if booking else None
        actor_role = ""
        if req.target_status in self.domain.needs_actor_role and booking is not None:
            actor_role = str((self.people.get(req.actor_id) or {}).get("role", ""))
        problems = self.domain.rules(booking, room, actor_role, req)

        if problems:
            first = problems[0]
            error = {"error_class": first.error_class.value, "rule_id": first.rule_id,
                     "message": first.message,
                     "all_problems": [{"rule_id": p.rule_id, "message": p.message}
                                      for p in problems]}
            self.operations[req.operation_id] = {
                "operation_id": req.operation_id, "record_id": req.entity_id,
                "target_status": req.target_status, "status": "failed",
                "result": None, "error": error, "created_at": _now()}
            return {"ok": False, **error, "retryable": first.error_class.value in
                    ("transient", "rate_limited")}

        before = str(booking.get("status", ""))
        after = {**booking, "status": req.target_status,
                 "version": int(booking.get("version", 0)) + 1,
                 "updated_at": _now()}
        if req.target_status in self.domain.approval_states:
            after["approval_state"] = self.domain.approval_states[req.target_status]
        if (req.justification or "").strip():
            after["purpose"] = req.justification.strip()
        self.bookings[req.entity_id] = after
        result = {"booking_id": req.entity_id, "from_status": before,
                  "to_status": req.target_status, "version": after["version"]}
        self.changes.append({"record_id": req.entity_id,
                             "operation_id": req.operation_id,
                             "from_status": before, "to_status": req.target_status,
                             "actor_id": req.actor_id, "created_at": _now()})
        self.operations[req.operation_id] = {
            "operation_id": req.operation_id, "record_id": req.entity_id,
            "target_status": req.target_status, "status": "committed",
            "result": result, "error": None, "created_at": _now()}

        if self.lose_response_at is not None and attempt == self.lose_response_at:
            # Committed, then the line went down. The caller has no idea, and the record
            # already moved -- which is exactly the case a rollback cannot express.
            raise DomainError(ErrorClass.TRANSIENT,
                              "远端服务已处理，但响应在返回途中丢失",
                              rule_id="REMOTE-RESPONSE-LOST")

        return {"ok": True, "deduplicated": False,
                "operation": copy.deepcopy(self.operations[req.operation_id]),
                "result": result}
