"""Exercise LangChain's agent loop against the installed Harness recovery helper."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from agentops_harness.recovery import ReadBackResolver
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command


class ScriptedModel(BaseChatModel):
    """Emit a tool call, then report the tool's result without a model API."""

    action: str
    arguments: dict[str, str]

    @property
    def _llm_type(self):
        return "agentops-pilot-scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if isinstance(last, ToolMessage):
            reply = AIMessage(content=last.content)
        else:
            reply = AIMessage(content="", tool_calls=[{
                "id": "call_1", "name": self.action, "args": self.arguments,
            }])
        return ChatResult(generations=[ChatGeneration(message=reply)])


class TicketService:
    """A synthetic service that can commit a write and then lose the reply."""

    def __init__(self, receipt_available: bool):
        self.receipt_available = receipt_available
        self.tickets = {"T-1": {"title": "Existing ticket", "team": "triage"}}
        self.receipts = {}
        self.writes = 0

    def write(self, operation_id, action, arguments):
        self.writes += 1
        if action == "create_ticket":
            ticket_id = f"T-{len(self.tickets) + 1}"
            self.tickets[ticket_id] = {"title": arguments["title"], "team": "triage"}
        else:
            ticket_id = arguments["ticket_id"]
            self.tickets[ticket_id]["team"] = arguments["team"]
        self.receipts[operation_id] = {"status": "committed", "ticket_id": ticket_id}
        raise TimeoutError("synthetic reply lost after commit")

    def lookup_commit(self, operation_id):
        return self.receipts.get(operation_id) if self.receipt_available else None


@dataclass
class Result:
    tool: str
    scenario: str
    writes: int
    observed_commit: bool
    agent_result: str
    reconciliation: str | None


def run_case(action, arguments, scenario):
    service = TicketService(receipt_available=scenario != "receipt_unavailable")
    resolver = ReadBackResolver()

    def execute(runtime: ToolRuntime, tool_name: str, args: dict):
        operation_id = runtime.tool_call_id
        if not operation_id:
            raise RuntimeError("A tool call ID is required for reconciliation")
        request = (operation_id, tool_name, args)
        if scenario == "baseline":
            try:
                return service.write(*request)
            except TimeoutError:
                return {"status": "unknown"}
        outcome = resolver.run(intent=operation_id, tool_name=tool_name, invoke=service.write,
                               args=request, lookup_commit=service.lookup_commit)
        return outcome.result if outcome.resolved else {"status": "unknown"}

    @tool
    def create_ticket(title: str, runtime: ToolRuntime) -> dict:
        """Create a support ticket."""
        return execute(runtime, "create_ticket", {"title": title})

    @tool
    def assign_ticket(ticket_id: str, team: str, runtime: ToolRuntime) -> dict:
        """Assign a support ticket to a team."""
        return execute(runtime, "assign_ticket", {"ticket_id": ticket_id, "team": team})

    tools = [create_ticket, assign_ticket]
    graph = create_agent(
        ScriptedModel(action=action, arguments=arguments), tools=tools,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={
            item.name: {"allowed_decisions": ["approve", "reject"]} for item in tools
        })],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": f"{action}-{scenario}"}}
    waiting = graph.invoke({"messages": [{"role": "user", "content": "Process the ticket."}]}, config)
    assert waiting["__interrupt__"] and service.writes == 0

    if scenario == "edit":
        changed = {"title": "Different title"} if action == "create_ticket" else {"team": "other"}
        decision = {"type": "edit", "edited_action": {"name": action,
                                                      "args": {**arguments, **changed}}}
        try:
            graph.invoke(Command(resume={"decisions": [decision]}), config)
        except ValueError as error:
            if "edit" not in str(error).lower():
                raise
            agent_result = "edit_blocked"
        else:
            raise AssertionError("The agent accepted an edit against the approval policy")
    else:
        decision = {"type": "reject", "message": "Declined by the user."} if scenario == "reject" else {
            "type": "approve",
        }
        completed = graph.invoke(Command(resume={"decisions": [decision]}), config)
        answer = completed["messages"][-1].content
        if scenario == "reject":
            assert "Declined by the user." in answer
            agent_result = "rejected"
        else:
            agent_result = json.loads(answer)["status"]

    if action == "create_ticket":
        observed_commit = service.tickets.get("T-2", {}).get("title") == arguments["title"]
    else:
        observed_commit = service.tickets[arguments["ticket_id"]]["team"] == arguments["team"]
    expected = {
        "baseline": (1, True, "unknown", None),
        "receipt_available": (1, True, "committed", "landed-and-read-back"),
        "receipt_unavailable": (1, True, "unknown", "unresolved"),
        "reject": (0, False, "rejected", None),
        "edit": (0, False, "edit_blocked", None),
    }
    reconciliation = resolver.reconciliations[-1]["verdict"] if resolver.reconciliations else None
    actual = (service.writes, observed_commit, agent_result, reconciliation)
    assert actual == expected[scenario], f"{action}/{scenario}: {actual} != {expected[scenario]}"
    return Result(action, scenario, *actual)


if __name__ == "__main__":
    cases = {"create_ticket": {"title": "Cannot open calendar"},
             "assign_ticket": {"ticket_id": "T-1", "team": "platform"}}
    rows = [run_case(action, arguments, scenario) for action, arguments in cases.items()
            for scenario in ("baseline", "receipt_available", "receipt_unavailable", "reject", "edit")]
    print(json.dumps([asdict(row) for row in rows], indent=2))
