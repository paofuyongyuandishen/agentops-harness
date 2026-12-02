# AgentOps Harness

为会调用写工具的 AI Agent 提供可恢复的执行与可回放的评测。你可以用内置运行时体验人工确认和故障恢复，也可以把持久化写入执行器接进已有的 Python Agent。

在仓库自带的 LangChain 工单实验中，业务服务提交后，Agent 进程在保存工具结果前退出。接入 Harness 后，新进程用原操作 ID 查到第一张工单，服务共收到一次写入。对照组收到两次写入。[实验设计与复现](docs/LANGCHAIN-PILOT.md)

## 快速开始

需要 **Python 3.11+** 和 Git。脚本化示例使用本地 SQLite 和模拟业务数据，无需模型 API 密钥。

```text
git clone https://github.com/paofuyongyuandishen/agentops-harness.git
cd agentops-harness
python -m venv .venv
```

激活虚拟环境：

- PowerShell：`..venvScriptsActivate.ps1`。如果执行策略阻止激活，可以把下方命令开头的 `python` 换成 `..venvScriptspython.exe`。
- macOS / Linux：`source .venv/bin/activate`。

```text
python -m pip install -e .
python -X utf8 scripts/run_scripted.py
```

成功后终端显示 **`8/8 passed`**。逐题结果和执行记录位于 [`runs/m1/scripted_results.json`](runs/m1/scripted_results.json)。用例覆盖正常写入、澄清、人工拒绝和故障。

## 看一次跨进程恢复

在上面的虚拟环境里运行：

```text
python -m pip install langchain==1.5.2 langgraph==1.2.25 langgraph-checkpoint-sqlite==3.1.3
python -X utf8 examples/langchain_restart.py
```

输出包含 `baseline` 和 `protected`。对照组的 `writes` 为 **2**，接入 Harness 的组为 **1**。示例使用脚本化模型和本地 HTTP 服务，保存 LangGraph 检查点，并实际退出和重启 Agent 进程。[完整实验](docs/LANGCHAIN-PILOT.md)

## 接入自己的 Agent

已有 Python 项目可以直接从 GitHub 源码安装：

```text
python -m pip install agentops-harness@git+https://github.com/paofuyongyuandishen/agentops-harness.git
```

下面是一个可直接运行的最小例子，模拟服务已经创建工单、客户端却没收到回执。

```python
from pathlib import Path

from agentops_harness.durable_write import DurableWriteExecutor

receipts = {}


def create_ticket(operation_id, arguments):
    receipts[operation_id] = {"ticket_id": "T-42", "title": arguments["title"]}
    raise TimeoutError("Reply lost after commit")


writer = DurableWriteExecutor(Path("demo-writes.sqlite"))
result = writer.run(
    "demo/create-ticket/1",
    "create_ticket",
    {"title": "Calendar access"},
    invoke=create_ticket,
    lookup_commit=receipts.get,
)
print(result.result)  # {'ticket_id': 'T-42', 'title': 'Calendar access'}
```

在实际集成中，由调用方完成人工审批并传入获批参数。首次执行和恢复时使用同一个操作 ID，服务的回执查询应能按这个 ID 确认提交。相同 ID 携带不同工具或参数时会被拒绝。回执无法确认时，检查 `result.resolved`，为假时将操作保留为待核对。在同一账本内，每个操作 ID 最多发起一次写入。进程也可能在登记后、发送前退出，此时远端可能没有执行，Harness 会保留结果未知。[执行器接口与恢复约定](docs/LANGCHAIN-PILOT.md#接入自己的工具)

## 查看轨迹与继续开发

- **本地轨迹页**。运行 `python -m pip install -e ".[web]"` 和 `python -X utf8 scripts/serve_web.py`，访问 [127.0.0.1:8848](http://127.0.0.1:8848)，在页面选择「脚本化」模式。轨迹页默认监听本机。
- **评测与设计**。从 [架构](docs/ARCHITECTURE.md)、[五组对照实验](docs/M3-GROUPS.md) 或 [回执恢复的外部基准](docs/RETROSPECTIVE.md#收紧恢复证据后的复跑) 开始。
- **运行测试**。安装 `python -m pip install -e ".[dev,web]"` 后运行 `python -X utf8 -m pytest -q`。参与开发前可查看 [贡献指南](CONTRIBUTING.md)。

项目目前处于 alpha，使用 [MIT 许可证](LICENSE)。
