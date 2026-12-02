# 用现有 LangChain Agent 验证 Harness 接入能力

实验保留 LangChain `create_agent` 的模型与工具循环、LangGraph 检查点和人工审批中间件。两个写工具通过薄适配层调用已安装 wheel 里的 `ReadBackResolver`。测试模型按脚本提出操作并转述工具结果，模拟工单服务在写入成功后抛出超时。基准组保留相同的审批与业务服务，写入超时后直接返回未知。

## 复现

在项目根目录构建并验收 wheel，然后在供实验使用的虚拟环境内运行如下命令。示例需要 Python 包依赖，无需模型凭据。

```bash
python scripts/smoke_wheel.py --wheel-dir dist
python -m pip install "./dist/agentops_harness-0.1.0-py3-none-any.whl" "langchain==1.5.2" "langgraph==1.2.25"
python -I examples/langchain_pilot.py
```

本次使用 Python 3.12，在源码仓库外的临时环境安装 wheel 后运行。示例直接检查模拟服务里的工单及实际写入次数，再与 Agent 通过工具得到的状态对比。

| 场景 | 创建工单 | 分派工单 | 保障来源 |
| --- | --- | --- | --- |
| 审批暂停 | 0 次写入 | 0 次写入 | LangChain |
| 用户拒绝，或尝试编辑待批参数 | 各 0 次写入 | 各 0 次写入 | LangChain，配置仅允许批准原参数或拒绝 |
| 写入后丢回执，基准组 | 1 次写入，结果未知 | 1 次写入，结果未知 | 接入代码返回未知 |
| 写入后丢回执，Harness 查到匹配回执 | 1 次写入，确认提交 | 1 次写入，确认提交 | Harness 恢复器与服务回执 |
| 写入后丢回执，Harness 查不到回执 | 1 次写入，结果未知 | 1 次写入，结果未知 | Harness 恢复器 |

两种工具各五个场景，共十个通过。计数以场景为单位，审批暂停是每个场景的前置断言。实验展示的是恢复器可独立用于另一套 Agent 循环。审批与参数保护由 LangChain 提供，Agent 循环使用内存检查点。这个实验的结果适用于同一运行内的回执丢失。跨进程恢复、稳定操作身份和持久化的恢复状态仍需用外部 Agent 单独验收。

## 在 LangChain 工具节点中途退出进程

第二个实验用 `SqliteSaver` 保存 LangGraph 的检查点，用一个独立的本地 HTTP 服务记录每次创建工单。故障位置在服务提交之后、工具节点向图返回结果之前。子进程调用 `os._exit(9)` 退出。后续每次恢复均启动一个新解释器，沿用原线程和工具调用 ID。

在同一个虚拟环境安装当前源码构建的 wheel 后运行：

```bash
python -m pip install "langgraph-checkpoint-sqlite==3.1.3"
python examples/langchain_restart.py
```

| 对照 | 服务实际写入 | Agent 最终确认 |
| --- | --- | --- |
| 仅用 LangGraph 检查点 | 2 次 | 第二张工单 |
| 同一检查点 + Harness 写入账本 | 1 次 | 原来的第一张工单 |

### 接入自己的工具

```python
from pathlib import Path
from agentops_harness.durable_write import DurableWriteExecutor

writer = DurableWriteExecutor(Path("agent-writes.sqlite"))
outcome = writer.run(operation_id, "create_ticket", approved_arguments,
                     invoke=ticket_service.create, lookup_commit=ticket_service.receipt)
```

由接入方完成审批，生成标识一次业务操作的稳定 ID，在首次执行与所有恢复请求中传入同一个 ID。ID 的作用域须覆盖共享账本的所有调用方。`invoke(operation_id, arguments)` 向服务提交操作并返回 JSON 对象。`lookup_commit(operation_id)` 返回能确认该操作已提交的回执，无法确认时返回 `None`。两个方法均由接入方实现。

Harness 先在 SQLite 中登记工具名和完整 JSON 参数，提交事务后才调用服务。重复请求只能读已保存的结果或查询原回执。同一个 ID 携带不同工具或参数会被拒绝。如果结果仍未知，调用方暂停流程，稍后用原参数再次调用。首次登记后、实际发送前崩溃也会进入待核对状态；当远端始终无法提供证据时，需要人工处理。账本包含实际工具参数，应使用应用自己的私有数据目录。
