import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.web import _diff_sequences, _label  # noqa: E402


def test_diff_keeps_only_what_one_side_did():
    a = ["tool:get_ticket", "tool:update_ticket_status", "tool:check_operation", "tool:report_outcome"]
    b = ["tool:get_ticket", "tool:update_ticket_status", "tool:report_outcome"]
    d = _diff_sequences(a, b)
    assert d["only_a"] == ["tool:check_operation"]
    assert d["only_b"] == []
    assert d["shared"] == 3


def test_diff_reports_both_directions_and_keeps_order():
    d = _diff_sequences(["a", "b", "c"], ["x", "a", "c", "y"])
    assert d["only_a"] == ["b"]
    assert d["only_b"] == ["x", "y"]
    assert d["shared"] == 2


def test_step_label_carries_the_error_class():
    assert _label({"kind": "tool", "name": "update_ticket_status"}) == "tool:update_ticket_status"
    # an injected timeout must not look like the same step as one that went through
    assert _label({"kind": "tool", "name": "update_ticket_status", "error_class": "transient"}) \
        == "tool:update_ticket_status!/transient"