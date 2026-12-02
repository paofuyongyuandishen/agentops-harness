"""Why the issued operation_id matters: only it, not the status rules, prevents a second
business execution after an already-committed write."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.store import Store, WriteRequest  # noqa: E402

FIXTURE = ROOT / "fixtures" / "desk_base.json"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.sqlite")
    s.ensure_schema()
    s.load_fixture(FIXTURE, reset=True)
    yield s
    s.close()


def _req(op, target, version):
    return WriteRequest(operation_id=op, run_id="r1", entity_id="T-3001",
                        target_status=target, expected_version=version, actor_id="E-1001")


def test_replayed_issued_operation_writes_once(store):
    store.apply_change(_req("op_issued", "provisioning", 3))
    again = store.apply_change(_req("op_issued", "provisioning", 3))
    assert again["deduplicated"] is True
    assert len(store.list_changes("T-3001")) == 1


def test_fresh_operation_id_after_commit_writes_twice(store):
    """Not a bug in the store: it is the reason the runtime must reuse the issued id.
    A naive agent that re-reads the ticket and advances again produces a second change."""
    store.apply_change(_req("op_first", "provisioning", 3))
    second = store.apply_change(_req("op_second", "active", 4))
    assert second["ok"] is True
    assert len(store.list_changes("T-3001")) == 2


def test_stale_version_blocks_the_duplicate(store):
    store.apply_change(_req("op_first", "provisioning", 3))
    out = store.apply_change(_req("op_other", "provisioning", 3))
    assert out["ok"] is False
    assert out["error_class"] == "conflict"
    assert len(store.list_changes("T-3001")) == 1
