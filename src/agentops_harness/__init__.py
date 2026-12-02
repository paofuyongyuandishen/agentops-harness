"""An execution and verification harness for agents that change state.

Three things are public here, and they are public because an agent that lives in another
repository needs exactly these to be checked by this harness:

* **`World`** -- what exists and the single path that changes it. Implement it over your
  own database, or over an HTTP client. The engine only ever calls the methods in
  `agentops_harness.ports.World`.
* **`Domain`** -- one business's vocabulary: what the record is called, which states
  exist, which rules a write must pass. Register one with `agentops_harness.domain.register()`.
* **`AgentRuntime`** -- the loop that runs a model against both of the above, with a
  budget, a confirmation gate and a durable trace.

`Store` and the two bundled domains are *one* implementation of those ports, shipped so
the repository's own experiments can run. They are not privileged: a world that lives
behind a network call is supported on the same terms.
"""
from __future__ import annotations

from .domain import Domain, Problem, WriteRequest, register
from .errors import DomainError, ErrorClass
from .llm import ModelClient, ModelResponse, ToolCall
from .ports import RunLedger, World, serves_both
from .runtime import AgentRuntime, RunOutcome
from .tasks import Expected, Fault, TaskSpec, load_tasks

__version__ = "0.1.0"

__all__ = [
    "__version__",
    # the ports
    "World", "RunLedger", "serves_both",
    # the business
    "Domain", "Problem", "WriteRequest", "register",
    # the engine
    "AgentRuntime", "RunOutcome",
    # the model
    "ModelClient", "ModelResponse", "ToolCall",
    # failures
    "ErrorClass", "DomainError",
    # tasks
    "TaskSpec", "Expected", "Fault", "load_tasks",
]
