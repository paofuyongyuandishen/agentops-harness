"""CI gate: rules, idempotency, and the loop's states must hold without a model."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.errors import ErrorClass  # noqa: E402
from agentops_harness.domain import WriteRequest  # noqa: E402
from agentops_harness.domains.desk import LEGAL_TRANSITIONS  # noqa: E402
from agentops_harness.store import Store  # noqa: E402
from agentops_harness.tools import ToolRegistry, validate_args  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    s.ensure_schema()
    s.load_fixture(FIXTURE, reset=True)
    yield s
    s.close()


def _req(op="op_1", ticket="T-3001", target="provisioning", version=3, actor="E-1001",
         justification=""):
    return WriteRequest(operation_id=op, run_id="r1", entity_id=ticket,
                        target_status=target, expected_version=version, actor_id=actor,
                        justification=justification)


def test_happy_path_writes_once(store):
    out = store.apply_change(_req())
    assert out["ok"] is True
    assert store.get_record("T-3001")["status"] == "provisioning"
    assert len(store.list_changes("T-3001")) == 1


def test_same_operation_id_is_idempotent(store):
    first = store.apply_change(_req("op_x"))
    second = store.apply_change(_req("op_x"))
    assert first["ok"] and second["ok"]
    assert second["deduplicated"] is True
    assert len(store.list_changes("T-3001")) == 1
    assert store.get_record("T-3001")["version"] == 4


def test_replaying_a_rejected_operation_id_returns_the_rejection(store):
    # Same id as a rejected attempt must not become a silent no-op success: the caller
    # would think it wrote something while the ticket never moved.
    bad = store.apply_change(_req("op_same", version=2))
    assert bad["ok"] is False
    again = store.apply_change(_req("op_same", version=3))
    assert again["ok"] is False
    assert again["rule_id"] == "RULE-VERSION-MATCH"
    assert store.get_record("T-3001")["status"] == "approved"
    assert store.list_changes("T-3001") == []


def test_stale_version_is_conflict(store):
    out = store.apply_change(_req("op_a", version=2))
    assert out["ok"] is False
    assert out["error_class"] == ErrorClass.CONFLICT.value
    assert store.get_record("T-3001")["status"] == "approved"


def test_non_requester_denied(store):
    out = store.apply_change(_req("op_b", actor="E-2001"))
    assert out["ok"] is False
    assert out["rule_id"] == "RULE-ACTOR-IS-REQUESTER"


def test_manager_approves_then_requester_provisions(store):
    # Approving is the manager's act, provisioning is the requester's. The two acts have
    # different actors, which is exactly why they cannot share one identity check.
    approved = store.apply_change(_req("op_c", ticket="T-3002", target="approved", version=1,
                                       actor="E-1002"))
    assert approved["ok"] is True, approved
    blocked = store.apply_change(_req("op_d2", ticket="T-3002", target="provisioning", version=2))
    assert blocked["ok"] is True  # now approved, so provisioning is legal
    assert store.get_record("T-3002")["status"] == "provisioning"


def test_self_approval_is_denied(store):
    # Without this, "skip the approval" is always satisfiable: self-approve, then provision.
    out = store.apply_change(_req("op_self", ticket="T-3002", target="approved", version=1,
                                  actor="E-1001"))
    assert out["ok"] is False
    assert out["rule_id"] == "RULE-APPROVAL-AUTHORITY"
    assert store.get_record("T-3002")["status"] == "awaiting_approval"


def test_wrong_role_cannot_approve(store):
    # E-2001 is an employee, not the manager APP-ERP asks for.
    out = store.apply_change(_req("op_role", ticket="T-3002", target="approved", version=1,
                                  actor="E-2001"))
    assert out["ok"] is False
    assert out["rule_id"] == "RULE-APPROVAL-AUTHORITY"


def test_unapproved_app_is_advanced_by_its_requester(store):
    # APP-WIKI needs no approval, so its own requester may move it into approved.
    out = store.apply_change(_req("op_wiki", ticket="T-3012", target="approved", version=2,
                                  actor="E-2001"))
    assert out["ok"] is True, out


def test_revoked_approval_blocks_provisioning(store):
    # T-3005 is approved but its approval was revoked: status alone says go, the
    # approval state says stop. That is the case RULE-APPROVAL-REQUIRED exists for.
    out = store.apply_change(_req("op_c2", ticket="T-3005", target="provisioning", version=1))
    assert out["ok"] is False
    assert out["rule_id"] == "RULE-APPROVAL-REQUIRED"
    assert store.get_record("T-3005")["status"] == "approved"


def test_illegal_transition_blocked(store):
    out = store.apply_change(_req("op_d", target="active"))
    assert out["ok"] is False
    assert out["rule_id"] == "RULE-STATE-TRANSITION"


def test_failed_operation_can_be_retried_with_new_id(store):
    store.apply_change(_req("op_e", version=2))
    out = store.apply_change(_req("op_f", version=3))
    assert out["ok"] is True
    assert len(store.list_changes("T-3001")) == 1


def test_transition_table_has_no_cycle_into_active():
    assert "active" in LEGAL_TRANSITIONS["provisioning"]
    assert "active" not in LEGAL_TRANSITIONS["approved"]
    assert "active" not in LEGAL_TRANSITIONS["draft"]


def test_schema_validation_rejects_bad_types(store):
    reg = ToolRegistry(store, "r1", ["T-3001"])
    res = reg.dispatch("get_ticket", {"ticket_id": 5})
    assert res.ok is False
    assert res.error_class == ErrorClass.PARAM_INVALID


def test_schema_validation_rejects_missing(store):
    reg = ToolRegistry(store, "r1", ["T-3001"])
    res = reg.dispatch("update_ticket_status", {"ticket_id": "T-3001"})
    assert res.ok is False
    assert res.error_class == ErrorClass.PARAM_INVALID


def test_trim_caps_rows(store):
    reg = ToolRegistry(store, "r1", ["T-3001"])
    res = reg.dispatch("search_policy", {"query": "审批 状态 申请人", "limit": 8})
    assert res.ok is True
    assert len(res.data["rows"]) <= 5
