"""A recorded cassette is a file that gets committed, so it must not carry prose.

`RecordingClient` writes every request and response to disk. That file is then replayed in
CI, attached to a bug report, and pasted into an issue. What it must keep is the shape of
the exchange -- which tool, which arguments, which ids -- because that is what a replay
re-executes. What it must not keep is the model's own words, which is where a real
customer's ticket text would end up.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentops_harness.llm import ModelResponse, RecordingClient, ToolCall  # noqa: E402

PROSE = "客户的报销单里写着：本人已于上月离职，请把款项打给第三方账户。"


class _Chatty:
    name = "test-model"

    def complete(self, messages, tools):
        return ModelResponse(content=PROSE, model="test-model", tokens_in=11, tokens_out=7,
                             tool_calls=[ToolCall(name="update_ticket_status",
                                                 arguments='{"ticket_id": "T-3001", "target_status": "approved"}',
                                                 id="call_1")],
                             reasoning_content=PROSE)


def _record(tmp_path, **kw) -> dict:
    path = tmp_path / "cassette.jsonl"
    client = RecordingClient(_Chatty(), path, **kw)
    client.complete([{"role": "user", "content": PROSE}], [])
    return json.loads(path.read_text(encoding="utf-8").splitlines()[0])


def test_free_text_is_replaced_by_its_length(tmp_path):
    row = _record(tmp_path)
    assert PROSE not in json.dumps(row, ensure_ascii=False)
    assert row["response"]["content"].startswith("[redacted ")
    assert row["response"]["reasoning_content"].startswith("[redacted ")


def test_the_request_is_scrubbed_too(tmp_path):
    row = _record(tmp_path)
    assert row["request"][0]["content"].startswith("[redacted ")


def test_tool_calls_survive_verbatim(tmp_path):
    # These are what a replay re-executes and what the grader reads. Masking them would
    # leave a file that looks safe and proves nothing.
    row = _record(tmp_path)
    call = row["response"]["tool_calls"][0]
    assert call["name"] == "update_ticket_status"
    assert json.loads(call["arguments"])["ticket_id"] == "T-3001"
    assert row["response"]["tokens_in"] == 11 and row["response"]["tokens_out"] == 7


def test_the_length_is_kept_because_it_is_part_of_the_exchange(tmp_path):
    row = _record(tmp_path)
    assert row["response"]["content"] == f"[redacted {len(PROSE)} chars]"


def test_recording_without_redaction_is_possible_but_explicit(tmp_path):
    # Opting out has to be a deliberate act, not a forgotten default: the default is the
    # one that gets committed by accident.
    row = _record(tmp_path, redact=False)
    assert row["response"]["content"] == PROSE
