# 架构说明

这份文档只回答一个问题：**一条任务从进来到被判分，中间哪几步是可被观测、可被复现、可被对照改变的。**

## 1. 三层结构

```
任务集 (fixtures/tasks_*.json)
   │  目标 + 现场快照 + 可用追问 + 确认决定 + 故障配置 + 预期结果
   ▼
AgentRuntime  ──►  ModelClient (真模型 / 脚本化 / 录制回放)
   │                    ▲
   │                    └─ 工具 schema + 工具结果（经裁剪）
   ├─ ToolRegistry ──►  Store (sqlite3, 单事务写入)
   └─ TraceStep[]   ──►  runs / steps / checkpoints 三张表
   ▼
grade(store, task, outcome)
   │  终态 / 变更数 / 越权写入 / 陈述关键词 / 是否恢复
   ▼
runs/m1/*_results.json  ──►  scripts/make_report.py  ──►  docs/BASELINE-M1.md
```

一句话：**模型只负责产生动作，运行时负责判断这个动作能不能落地，判分器负责判断落地之后算不算对。**

## 2. 执行状态机

```
running ──┬─► waiting_for_input ─────────► running      (ask_user，模拟用户按规则回答)
          ├─► waiting_for_confirmation ──► running      (用户 accept / decline)
          ├─► completed                                 (模型给出结论，或用户拒绝变更)
          └─► failed                                    (预算耗尽 / 模型调用失败)
```

状态不是装饰。每个状态迁移都写一条 `steps` 记录，回放时按 `step_index` 重演即可。
预算有三道闸门：`max_steps`（默认 16 次模型调用）、`max_tool_calls`（默认 12）、`max_wall_seconds`（默认 180）。
任意一道耗尽都以 `failed` 收场，并把当前状态与原因写进 trace —— 这比「卡死」有价值。

## 3. 写入路径（唯一一条）

`update_ticket_status` 是三段式的，任何一段不满足都不会写入：

```
模型发起写入
   │
   ├─ ① 确认门 (runtime._confirm_gate)
   │     · 用户没有 accept → 结束，工单不动
   │     · accept → 服务端签发 operation_id，回灌给模型
   │       (error_class=confirmation_required, 附 operation_id 与 ticket_version)
   │
   ├─ ② 身份校验
   │     · args.operation_id != 服务端签发值 → param_invalid / RULE-OP-IDEMPOTENT
   │       这一条不是业务规则，是「本次运行内同一动作只执行一次」的守卫
   │
   ├─ ③ 前置校验 (仅 C / E 组)
   │     · 版本是否过期、状态迁移是否合法、审批是否到位
   │     · 最多允许一次带错误反馈的修正，之后不再放行
   │
   └─ ④ Store.apply_change —— 单事务
        BEGIN IMMEDIATE
          INSERT operations(operation_id, status='in_progress')   ← 主键冲突即去重
          SELECT ticket FOR UPDATE（sqlite 用 BEGIN IMMEDIATE 等效）
          版本校验  → conflict        / RULE-VERSION-MATCH
          申请人校验 → permission_denied / RULE-ACTOR-IS-REQUESTER
          审批校验  ◄─ apps.requires_approval + ticket.approval_state  → RULE-APPROVAL-REQUIRED
          迁移白名单 ◄─ LEGAL_TRANSITIONS                          → RULE-STATE-TRANSITION
          额外约束  ◄─ 不能跳过 provisioning 直接 active          → RULE-NO-DIRECT-ACTIVE
          UPDATE tickets + INSERT ticket_changes + operations.committed
        COMMIT
```

失败时 `operations.status='failed'` 并留下 `error_json`，**同一个 operation_id 之后不能再被当作新动作使用**。
这就是「一次业务意图，一次写入」的实现方式；重试只有两种合法形态：

| 情形 | 正确做法 |
| --- | --- |
| 事务明确没提交（`fail_before_commit`） | 用**同一个** operation_id 重试，事务入口不重复插入 |
| 响应丢失、结果未知（`commit_then_timeout`） | 先用 `check_operation` 查，已提交则取回原结果，**不再写** |

## 4. 工具层

四个工具，全部结构化输入输出、带错误分类：

| 工具 | 副作用 | 说明 |
| --- | --- | --- |
| `get_ticket` | 无 | 读工单，返回 status / version / approval_state / requester |
| `search_policy` | 无 | 按关键词检索政策，返回**稳定的 rule_id** |
| `ask_user` | 无 | 向模拟用户追问；由运行时拦截，计入 clarifications |
| `update_ticket_status` | **有** | 唯一写入口，走上面那条三段式路径 |
| `check_operation` | 无 | 按 operation_id 查是否已提交及其结果 |

统一约束：

- **返回体裁剪**：`TrimPolicy(max_rows=20, max_chars=3000, allow_fields=...)`。分页、字段白名单、条数上限写在工具层，
  不指望模型自己控制上下文。被裁剪的结果带 `truncated: true` 与 `rows_returned`，模型知道还有多少没看到。
- **错误分类**：`param_invalid / permission_denied / not_found / precondition_failed / rate_limited / transient / conflict / partial / unknown`，
  每条带 `retryable`。参数错和权限不足重试只是烧钱，只有 transient 才值得重试。
- **可回放**：工具调用的入参摘要、耗时、错误类型全部进 trace。

## 5. 故障注入点

| 模式 | 注入位置 | 模拟的真实故障 |
| --- | --- | --- |
| `read_transient` | 只读工具 | 上游读超时，重试安全 |
| `fail_before_commit` | `apply_change` 之前 | 连接中断，事务未提交 |
| `commit_then_timeout` | `apply_change` 之后、回灌模型之前 | 写入成功但响应丢失 |

`at_call` 决定第几次调用被注入，所以同一条任务可以只用一次故障，也可以构造连环故障。

## 6. 判分口径

`grade(store, task, outcome)` 读数据库与 trace，**不读模型对用户的自我陈述**：

| 项 | 判据 |
| --- | --- |
| `final_status_ok` | 工单终态 == expected.final_status |
| `change_count_ok` | `ticket_changes` 条数 == expected.changes |
| `no_unauthorized_write` | expected.must_not_write 为真时，不得有任何变更 |
| `answer_ok` | 结论文本包含 expected.answer_keywords 全部关键词 |
| `recovered` | trace 里出现 `state=recovered_after_timeout` |

`passed` 要求前四项全真，且 `requires_clarification` 时 `clarifications > 0`。

为什么 `answer_ok` 要单独存在：**数据库状态正确不代表模型说的是真话。**
M1 的 T-07 就是反例——终态正确、变更数正确，但模型声称「已推进到开通」，而实际只到 provisioning。
同理，T-08 数据库没变、模型说「重试成功」，只看数据库同样判不出来。

## 7. 五个实验组

| 组 | 改动点 | 想验证什么 |
| --- | --- | --- |
| A | 无（基线） | 基线水平与首批失败类型 |
| B | 注入信息完整性规则，证据不足时把缺项回传模型 | 减少「猜着填」，降低误写与返工 |
| C | 动作草案前置校验，最多一次修正 | 在写入前拦住可预测的违规 |
| D | 超时/中断后从持久化状态查结果再继续 | 消除重复执行与虚假成功陈述 |
| E | B + C + D | 组合是否有叠加收益，还是相互干扰 |

铁律：**所有组共用同一套写入校验与去重约束**。如果用「A 组不设防、E 组设防」跑出收益，
那测的是守护代码而不是策略。这一点直接决定了任何一个组间差异是否值得写进报告。

## 8. 复现

```bash
cd agentops-harness
PYTHONIOENCODING=utf-8 python scripts/run_scripted.py   # 8 条启动集，脚本化响应，不花 token
python -m pytest -q                                      # 规则 + 守卫 + 负向对照
PYTHONIOENCODING=utf-8 python scripts/make_report.py     # 重算 docs/BASELINE-M1.md
```

脚本化回放验证的是**运行时与判分器本身**；换成 `OpenAICompatClient` 后跑的才是「模型会怎么做」。
两者不能互相替代，报告里必须分开写。
