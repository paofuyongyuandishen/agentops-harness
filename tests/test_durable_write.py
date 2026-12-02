import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agentops_harness.durable_write import DurableWriteExecutor


def test_concurrent_resume_cannot_send_again_or_change_the_payload(tmp_path):
    path = tmp_path / "writes.sqlite"
    ledger = DurableWriteExecutor(path)
    started, finish = Event(), Event()
    calls = []

    def send(operation_id, args):
        calls.append((operation_id, args))
        started.set()
        assert finish.wait(5)
        return {"ticket": 1}

    def run(executor, title):
        return executor.run("thread-1/call-1", "create_ticket", {"title": title},
                            invoke=send, lookup_commit=lambda _: None)

    with ThreadPoolExecutor() as pool:
        first = pool.submit(run, ledger, "original")
        try:
            assert started.wait(5)
            other = DurableWriteExecutor(path)
            assert not run(other, "original").resolved
            with pytest.raises(ValueError, match="already bound"):
                run(other, "changed")
        finally:
            finish.set()
        assert first.result().result == {"ticket": 1}
    assert run(other, "original").result == {"ticket": 1}
    assert calls == [("thread-1/call-1", {"title": "original"})]


def test_interruption_before_send_stays_unknown_until_correlated_receipt(tmp_path):
    path = tmp_path / "writes.sqlite"
    request = ("thread-1/call-1", "create_ticket", {"title": "original"})
    sends = []
    receipts = {}

    def interrupted(operation_id, args):
        # Exit between committing the reservation and contacting the service.
        raise SystemExit(9)

    def unexpected_send(operation_id, args):
        sends.append(operation_id)
        return {"ticket": 2}

    with pytest.raises(SystemExit):
        DurableWriteExecutor(path).run(*request, invoke=interrupted, lookup_commit=receipts.get)
    for _ in range(2):
        assert not DurableWriteExecutor(path).run(*request, invoke=unexpected_send,
                                                  lookup_commit=receipts.get).resolved
    assert sends == []
    # Another operation with identical business arguments remains independent.
    other = DurableWriteExecutor(path).run("thread-2/call-1", *request[1:],
                                           invoke=unexpected_send, lookup_commit=receipts.get)
    assert other.resolved and sends == ["thread-2/call-1"]
