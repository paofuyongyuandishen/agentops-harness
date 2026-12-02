"""Run the LangChain approval/crash/restart experiment without model credentials."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen

from agentops_harness.durable_write import DurableWriteExecutor
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain.tools import ToolRuntime, tool
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command, interrupt

from langchain_pilot import ScriptedModel


def worker(phase, directory, url, mode):
    state_dir = Path(directory)
    ledger = DurableWriteExecutor(state_dir / "writes.db")
    thread_id = "ticket-pilot"

    def lookup(operation_id):
        with urlopen(url + "/" + operation_id, timeout=5) as response:
            return json.load(response)

    def send(operation_id, args):
        req = Request(url + "/" + operation_id, data=json.dumps(args).encode())
        with urlopen(req, timeout=5) as response:
            receipt = json.load(response)
        if phase == "approve":
            os._exit(9)  # Service committed, graph has no tool result yet.
        return receipt

    @tool
    def create_ticket(title: str, runtime: ToolRuntime) -> dict:
        """Create a support ticket."""
        operation_id = thread_id + "-" + runtime.tool_call_id
        if mode == "baseline":
            return send(operation_id, {"title": title})
        outcome = ledger.run(operation_id, "create_ticket", {"title": title},
                             invoke=send, lookup_commit=lookup)
        while not outcome.resolved:
            interrupt({"status": "unknown", "operation_id": operation_id})
            # A resume value is a request to check, never proof of a commit.
            outcome = ledger.run(operation_id, "create_ticket", {"title": title},
                                 invoke=send, lookup_commit=lookup)
        return outcome.result

    with SqliteSaver.from_conn_string(str(state_dir / "graph.db")) as saver:
        graph = create_agent(ScriptedModel(action="create_ticket", arguments={"title": "Calendar"}),
                             tools=[create_ticket], checkpointer=saver,
                             middleware=[HumanInTheLoopMiddleware(interrupt_on={"create_ticket": True})])
        config = {"configurable": {"thread_id": thread_id}}
        inputs = {"start": {"messages": [{"role": "user", "content": "Create a ticket"}]},
                  "approve": Command(resume={"decisions": [{"type": "approve"}]}),
                  "restart": None, "recheck": Command(resume=True)}
        result = graph.invoke(inputs[phase], config, durability="sync")
        pauses = result.get("__interrupt__")
        return pauses[0].value if pauses else json.loads(result["messages"][-1].content)


def experiment(mode):
    writes = []
    visible = False

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, value):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            receipt = {"status": "committed", "ticket_id": len(writes) + 1}
            writes.append((self.path, payload, receipt))
            self.reply(receipt)

        def do_GET(self):
            receipt = next((row[2] for row in writes if row[0] == self.path), None)
            self.reply(receipt if visible else None)

    with tempfile.TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Service) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def step(phase, code=0):
                result = subprocess.run([sys.executable, __file__, phase, directory,
                                         f"http://127.0.0.1:{server.server_port}", mode],
                                        text=True, capture_output=True, timeout=40)
                assert result.returncode == code, (result.stdout, result.stderr)
                return json.loads(result.stdout) if code == 0 else None

            assert "action_requests" in step("start") and not writes
            step("approve", 9)
            assert len(writes) == 1
            result = step("restart")
            if mode == "protected":
                assert result == {"status": "unknown", "operation_id": writes[0][0][1:]}
                assert step("recheck") == result
                assert len(writes) == 1
                visible = True
                result = step("recheck")
            expected_writes = 1 if mode == "protected" else 2
            assert len(writes) == expected_writes and result == writes[-1][2]
            assert all(row[1] == {"title": "Calendar"} for row in writes)
            return {"mode": mode, "writes": len(writes), "agent_result": result}
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(json.dumps(worker(*sys.argv[1:])))
    else:
        print(json.dumps([experiment(mode) for mode in ("baseline", "protected")], indent=2))
