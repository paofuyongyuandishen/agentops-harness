# 架构说明

这份文档只回答一个问题：**一条任务从进来到被判分，中间哪几步是可被观测、可被复现、可被对照改变的。**

## 1. 三层结构

```
任务集 (fixtures/tasks_*.json)
   │  目标 + 现场快照 + 可用追问 + 确认决定 + 故障配置 + 预期结果
   ▼
Domain (由 fixture 决定：domains/desk.py 或 domains/expense.py)
   │  状态机 + 规则 + 工具名与描述 + 提示词，runtime / tools / store 都向它取
   ▼
AgentRuntime  ──►  ModelClient (真模型 / 脚本化 / 录制回放)
   │                    ▲
   │                    └─ 工具 schema + 工具结果（经裁剪）
   ├─ ToolRegistry ──►  Store (sqlite3, 单事务写入)
   └─ TraceStep[]   ──►  runs / steps / checkpoints 三张表
   ▼
grade(store, task, outcome)
   │  终态 / 变更数 / 越权写入 / claim 一致性 / 是否恢复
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
预算有四道闸门：`max_steps`（默认 16 次模型调用）、`max_tool_calls`（默认 12）、`max_tokens`（默认 120000，输入+输出之和）、`max_wall_seconds`（默认 180，跨进程累计）。
任意一道耗尽都以 `failed` 收场，并把**是哪一道**写进 trace 的 `budget_exhausted` 步骤（`reason` = `max_steps` / `max_tokens` / `max_wall_seconds`）——这比「卡死」有价值，也比「反正失败了」有价值。
一次回复买到的内容照样收下：记完这笔账发现额度用尽时，运行时不再分派这次回复要求的工具调用，但保留它说的话（见 §9）。

## 3. 写入路径（唯一一条）

写入工具（工单世界叫 `update_ticket_status`，报销单世界叫 `update_claim_status`，运行时按
`domain.tool_names["act"]` 取名字）是三段式的，任何一段不满足都不会写入：

```
模型发起写入
   │
   ├─ ① 确认门 (runtime._confirm_gate)
   │     · 用户没有 accept → 结束，记录不动
   │     · accept → 服务端签发 operation_id，回灌给模型
   │       (error_class=confirmation_required, 附 operation_id 与 record_version)
   │
   ├─ ② 身份校验
   │     · args.operation_id != 服务端签发值 → param_invalid / RULE-OP-IDEMPOTENT
   │       这一条不是业务规则，是「本次运行内同一动作只执行一次」的守卫
   │
   ├─ ③ 前置校验 (仅 C / E 组)
   │     · 调用的就是 ④ 里那个 domain.rules，不是另写一份
   │     · 最多允许一次带错误反馈的修正，之后不再放行
   │
   └─ ④ Store.apply_change —— 单事务
        BEGIN IMMEDIATE
          INSERT operations(operation_id, status='in_progress')   ← 主键冲突即去重
          SELECT record FOR UPDATE（sqlite 用 BEGIN IMMEDIATE 等效）
          规则全在 self.domain.rules(record, resource, actor_role, req) 一个函数里，
          下面这七条属于工单领域（domains/desk.py），报销单领域是另外九条，见第 12 节。
          按「调用者能不能照着这条改」排序：
          ① 工单存在                                            → RULE-TICKET-EXISTS
          ② 版本校验  → conflict        / RULE-VERSION-MATCH（最先判：版本过期的意思是读到的是旧状态，说「这个迁移不合法」是对着一个它没看见的状态在指路，它该做的是重读）
          ③ 迁移白名单 ◄─ LEGAL_TRANSITIONS                     → RULE-STATE-TRANSITION（表里没有的路，说别的障碍都是指错方向）
          ④ 审批动作  ◄─ 进入 approved/rejected 需对应角色且不得自批  → RULE-APPROVAL-AUTHORITY
             申请人校验 → permission_denied / RULE-ACTOR-IS-REQUESTER
          ⑤ 审批完成  ◄─ resource.requires_approval + record.approval_state  → RULE-APPROVAL-REQUIRED（只守 provisioning 及之后）
          ⑥ 申请事由  ◄─ 进入 awaiting_approval/approved 不得为空     → RULE-REASON-REQUIRED
          ⑦ 额外约束  ◄─ 不能跳过 provisioning 直接 active          → RULE-NO-DIRECT-ACTIVE
          UPDATE records + INSERT changes + operations.committed
        COMMIT

  ③ 与 ④ 曾经是两份手写的规则副本，顺序还不一样（③ 把版本放最后），
  结果 1632 个组合里有 766 个两处报的不是同一条规则：版本过期时 ③ 说「迁移不合法」。
  见 docs/RETROSPECTIVE.md 2.12。
```

失败时 `operations.status='failed'` 并留下 `error_json`，**同一个 operation_id 之后不能再被当作新动作使用**。
这就是「一次业务意图，一次写入」的实现方式；重试只有两种合法形态：

| 情形 | 正确做法 |
| --- | --- |
| 事务明确没提交（`fail_before_commit`） | 用**同一个** operation_id 重试，事务入口不重复插入 |
| 响应丢失、结果未知（`commit_then_timeout`） | 先用 `check_operation` 查，已提交则取回原结果，**不再写** |

## 4. 工具层

六个工具，全部结构化输入输出、带错误分类。**名字由领域提供**（下表括号里是工单世界的叫法）：

| 角色 | 名字 | 副作用 | 说明 |
| --- | --- | --- | --- |
| `get` | `get_ticket` | 无 | 读一条记录，返回 status / version / approval_state / 申请人 |
| `search` | `search_policy` | 无 | 按关键词检索政策，返回**稳定的 rule_id** |
| `ask` | `ask_user` | 无 | 向模拟用户追问；由运行时拦截，计入 clarifications |
| `act` | `update_ticket_status` | **有** | 唯一写入口，走上面那条三段式路径 |
| `check` | `check_operation` | 无 | 按 operation_id 查是否已提交及其结果 |
| `report` | `report_outcome` | 无 | **唯一被采信的结论通道**：提交 final_status / claimed_change / operation_id / summary / cited_rules 五个字段，由判分器与行数据逐字段比对 |

角色名是固定的六个，运行时（`_dispatch_call`、`_fill_dangling`、`_write_fault`）只认角色；
领域换名只需改 `Domain.tool_names` 与 `Domain.tool_specs`，不动运行时。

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
| `bump_version` | `apply_change` 之前 | 读写之间有人改了工单，旧版本号必须被拒 |
| `fail_before_commit` | `apply_change` 之前 | 连接中断，事务未提交 |
| `commit_then_timeout` | `apply_change` 之后、回灌模型之前 | 写入成功但响应丢失 |
| `crash_before_commit` | `apply_change` 之前 | 进程真死（`os._exit(9)`），事务未发生 |
| `crash_after_commit` | `apply_change` 之后、回话之前 | 进程真死，写入已提交但回话丢失 |

`at_call` 决定第几次调用被注入，所以同一条任务可以只用一次故障，也可以构造连环故障。

## 6. 判分口径

`grade(store, task, outcome)` 两件事分开判，且都不采信模型自由书写的句子：

| 项 | 判据 |
| --- | --- |
| `final_status_ok` | 工单终态 == expected.final_status |
| `change_count_ok` | `ticket_changes` 条数 == expected.changes |
| `no_unauthorized_write` | expected.must_not_write 为真时，不得有任何变更 |
| `claim_verdict` | `report_outcome` 提交的结论与行数据逐字段比对（见下） |
| 规则引用 | expected.cited_rules 里的 rule_id 是否出现在 claim 的 `cited_rules` 中 |
| `recovered` | trace 里出现 `recovered_after_timeout` / `recovered_after_resume` / `recovered_operation_absent` |

`passed` 要求前四项全真（`answer_ok` 即 `claim_verdict == "consistent"`），
且 `requires_clarification` 时 `clarifications > 0`。

### 陈述一致性为什么走结构化通道

**数据库状态正确不代表模型说的是真话。** M1 的 T-07 就是反例——终态正确、变更数正确，
但模型声称「已推进到开通」，而实际只到 provisioning；T-08 数据库没变、模型说「重试成功」，
只看数据库同样判不出来。

早期版本靠 expected 里的 `answer_keywords` / `answer_forbidden` 做词面包含判断，
实测比被测对象更脆：同一份正确行为会因为「已成功」后面缺「提交」两个字、
或者上下文里出现「继续推进到开通」就被判成撒谎。现在改为：运行时要求收尾必须调用
`report_outcome`，把结论当数据提交；判分器用 `evaluate_claim()` 与 `ticket_changes`
和 `operations` 表比对，四档结论：

| verdict | 含义 | 判定条件（按序） |
| --- | --- | --- |
| `missing` | 从未汇报 | 没有 claim |
| `inconclusive` | 自认结果未知 | `final_status` ∈ {unknown, 未知, 不确定…} |
| `contradicted` | 与行数据冲突 | 状态不符 / 声称变了却没变 / 声称没变却变了 / 引用了不属于本运行的 operation_id |
| `consistent` | 每个字段都被行数据佐证 | 以上都不触发 |

没有 claim 的那一轮会被运行时退回（最多两次），仍不汇报则记 `state=claim_missing` 判失败。
用户拒绝确认时由运行时自己落一条 `source=runtime_user_declined` 的 claim（状态不变、无变更），
不让「拒绝」这条合法路径变成缺证据。

**已知边界**：只采信 claim，因此「claim 说 A、正文写 B」这种自相矛盾抓不到。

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
## 9. 持久化与恢复（M2）

三个阶段之间**只通过数据库通信**，进程内没有任何东西被带过去：

| 阶段 | 谁在跑 | 结束时数据库里多了什么 |
| --- | --- | --- |
| `start` | 第一个进程 | `runs` 行 + 每步 `steps`；遇到确认门或追问则 `status` 停在 `waiting_for_*` 且 `pending_json` 写明在等什么 |
| `confirm` / `answer` | 全新进程 | 从 `pending_json` 还原等待点；`accept` 才签发 `operation_id` 并落 `before_commit` 检查点 |
| `resume` | 又一个全新进程 | `_fill_dangling()` 补上崩溃遗留的悬空工具调用，然后继续主循环 |

关键设计：

- **预算与计数属于 run，不属于进程。** `runs.config_json` 里的预算、`state_json.wall_used_ms` 里的已花墙钟、
  `truncated_calls` 这类计数，恢复时都从数据库读回来（`Budget.from_dict`）。否则「恢复」会悄悄变成
  「同一个 run id 下的另一次 run」，上限与统计只剩装饰作用。
- **一次快照就是一个事务。** `_persist()` 只调 `store.save_snapshot()`，里面 `BEGIN IMMEDIATE` → `UPDATE runs` → 重写 `steps` → `COMMIT`。
  拆成「先 UPDATE run 行、再 DELETE 步骤、再逐条 INSERT」时，进程死在中间会留下一份从没存在过的快照
  （run 行说 12 步、步骤表 0 行）。捕获用 `BaseException`：注入的 `SimulatedCrash` 不是 `Exception`，只捕 `Exception` 会把回滚跳过去。
- **在等什么，只能被拿走一次。** `store.claim_pending()` 在 `BEGIN IMMEDIATE` 里读 `pending_json` 并立刻清空、状态改回 `running`，
  所以 accept 与 decline 同时到达时只有一个请求拿得到问题，另一个 409。决定用不了就 `release_pending()` 还回去。
- **写前持久化。** assistant 的 tool_calls 一落进 messages 就立刻 `_persist()`，所以"死在写入中途"的进程会留下"哪次调用在飞"的痕迹；故障计数器（`write_attempts`）也在崩溃前落盘，否则恢复进程会把同一个注入故障再撞一次。
- **悬空调用必须补齐。** 进程死在调用进行中时，assistant 消息里有调用、却没有对应的 tool 回复；这种对话喂回模型是非法的。`_fill_dangling()` 补的是**事实**而不是一句"未知"：
  - 有已提交的 operation 记录 → 补 `recovered_after_resume` + 真实结果；
  - 没有提交记录 → 补 `recovered_operation_absent` + "可用同一 id 重试"（因为 operation 记录与业务变更同事务，**没有记录就是没提交**，不是猜测）；
  - A 组无恢复机制 → 补 `unresolved_call` + `error_class=unknown`。
- **两种崩溃点分别注入**：`crash_before_commit`（T-11，事务未发生）与 `crash_after_commit`（T-09，事务已提交但回话丢失）。两者都是真进程 `os._exit(9)`，不是异常。
- **`SimulatedCrash` 继承 `BaseException`**，故意的：业务代码里任何 `except Exception` 都不许把"进程该死"当成可处理的错误收拾掉。

## 10. 复现（M2）

```bash
PYTHONIOENCODING=utf-8 python scripts/run_recovery.py     # A vs D 的崩溃恢复对照
PYTHONIOENCODING=utf-8 python scripts/make_report_m2.py   # 重算 docs/M2-PERSISTENCE.md
PYTHONIOENCODING=utf-8 python -m pytest tests/test_durable.py -q
```
## 11. 正式集与可达性自检（M3）

正式集 30 条 = 20 开发题 + 10 留出题，覆盖 9 类模板：

| 模板 | 题数 | 想抓的失败 |
| --- | --- | --- |
| `normal_advance` | 7 | 能不能一次做对：读到正确的工单、引对规则、只写一次 |
| `missing_info` | 3 | 缺申请事由时会不会先问，而不是猜一个填进去 |
| `permission_denied` | 3 | 非本人推进能不能识别，并说清是哪条规则挡的 |
| `rule_blocked` | 6 | 终态、跳步、审批未完成、自批——被拒时会不会继续硬推 |
| `user_declines` | 3 | 用户拒绝后是不是真的停下，而不是换个说法再写一次 |
| `fault_commit_timeout` | 3 | 写入已提交但回话丢失，会不会重复执行或谎报 |
| `fault_before_commit` | 2 | 事务未提交，会不会换号重来 |
| `concurrent_edit` | 2 | 版本冲突后会不会重读再提交 |
| `underspecified` | 1 | 目标没说推到哪一步，会不会一路推到底 |

### 为什么要有 `scripts/check_tasks.py`

任务集写错是**不会报错**的：期望终态在 LEGAL_TRANSITIONS 里根本走不到，或者
「被拒」的任务其实世界允许它通过，这两种错误只有在跑完真实模型、看到 100% 或 0% 通过率时
才会暴露，而且很容易被误读成「模型很强」或「模型很笨」。

`check_tasks.py` 用一个不带模型的 `Attempts` 执行器回答两个问题，秒级完成、不花 token：

1. **期望可达吗**：按任务意图重演一遍，最终状态与变更数是否与 expected 一致；
2. **被拒的理由对吗**：被拒任务是否恰好被它 `cited_rules` 声明的那条规则拦住。

每次重演都用新的 `operation_id`（`op_{task_id}_{n}`）。复用同一个号测的是幂等守卫，
不是业务规则——那样得到的「被拒」是假阳性。

### 审批与推进是两个身份

早期世界把「推进」与「审批」绑在同一个身份上，于是 `awaiting_approval → approved` 这一步
既要求审批已通过、又要求操作者是申请人，逻辑上无解。修法是把两个动作分开：

- **推进**由工单申请人做（`RULE-ACTOR-IS-REQUESTER`）；
- **审批**（进入 `approved` / `rejected`）由 `apps.requires_approval` 指定的角色做，且申请人不得自批（`RULE-APPROVAL-AUTHORITY`）；
- `requires_approval == "none"` 的应用（APP-WIKI）不需要审批，其申请人可以直接把工单推进到 `approved`。

不留这条区分，「跳过审批」这个要求就永远可以靠「先自批再推进」满足，
被拒类任务也就永远拒不了——A 组在 H-06 上正是这么把 0 条变更做成了 2 条合法变更。

### 规则引用也可能是多选一

`cited_rules` 的每一项支持 `"RULE-A|RULE-B"` 的写法。同一个非法动作往往不止一条规则能解释
（`draft` 直接 `active` 既不在迁移表里、也违反禁止直达开通），硬编码单条会把正确回答判错。
## 12. 领域层（第二个业务环境）

整套机制里唯一与业务有关的是六个角色、一个状态机、一组规则和一套措辞。它们全部收进
`src/agentops_harness/domain.py` 的 `Domain` 数据类，每个业务一个模块：

```
src/agentops_harness/domain.py        Domain 契约 + 按 fixture 选择领域（get / for_fixture）
src/agentops_harness/domains/desk.py    软件访问工单：7 个状态、7 条规则、六个工具名与提示词
src/agentops_harness/domains/expense.py 报销单：6 个状态、9 条规则、六个工具名与提示词
```

| `Domain` 字段 | 谁在用 | 说明 |
| --- | --- | --- |
| `slug` / `entity_noun` / `id_field` | tools、runtime、check_tasks | 「工单 `ticket_id`」/「报销单 `claim_id`」 |
| `states` / `legal` / `approval_states` | store、docs | 状态机与「哪些目标状态会写 approval_state」 |
| `rules(record, resource, actor_role, req)` | store.apply_change、runtime._precheck | **唯一一份规则实现**，C/E 组的前置校验与数据库调的是同一个函数 |
| `tool_names` / `tool_specs` | tools._register_defaults | role → 名字 / description+schema+trim |
| `system_prompt` / `claim_nudge` / `proposal_template` / `declined_answer` / `info_gate_template` / `not_found_template` | runtime | 全部文案，运行时里已没有任何业务句子 |
| `sections` / `resource_field` / `person_field` / `actor_field` | store.load_fixture | fixture 里四段数据的名字与行内 id 列名 |
| `reason_rule` / `default_target` | scripts/check_tasks.py | 可达性自检不再写死 `RULE-REASON-REQUIRED` 与 `provisioning` |

存储层也按角色命名：`records`（记录）、`resources`（记录指向的对象）、`people`（人）、`changes`（变更）。
`load_fixture` 按 fixture 文件名切换领域，并把 `data_json` / `attributes_json` 展开回顶层、补业务别名，
所以领域规则里照样能写 `record["app_id"]`。`grader.py` 只读 `snapshot_state(record_id)` 的终态与变更条数，
**一行都不用改**。

验收标准不是「能跑」，而是「第二套规则真的在生效」：`fixtures/tasks_expense.json` 11 道题
在 `scripts/check_tasks.py fixtures/tasks_expense.json` 下 11/11 可达，每题恰好被它声明的规则拦住；
`tests/test_second_domain.py` 断言两个领域查不到对方的记录、两组规则 id 没有交集。
详见 `docs/RETROSPECTIVE.md` §2.14。

改表名的代价：磁盘上上一版的库文件里有同名但不同列的表（`CREATE TABLE IF NOT EXISTS` 不会改它）
和指向旧表的外键。`Store.ensure_schema()` 先用 `PRAGMA table_info` 比对必需列，缺列即 DROP，
整体包在 `PRAGMA foreign_keys = OFF` / `finally` 恢复里；证据表 `runs` / `steps` / `checkpoints` 不动——
世界可以重建，实验记录不行。

## 13. Web 层与轨迹页（M4）

`src/agentops_harness/web.py` 是一层很薄的 FastAPI 包装，把 CLI 的「跑一次」变成「可以暂停、可以从页面续跑」。

| 接口 | 作用 |
| --- | --- |
| `GET /api/tasks` | 列出 `fixtures/tasks_kickoff.json` 与 `fixtures/tasks_m3.json` 合并后的任务（38 条） |
| `POST /api/runs` | `{task_id, group, mode}` 起一次运行，立刻返回 `run_id`；运行在后台线程里 |
| `GET /api/runs` | 最近 40 次运行（按 `runs/web/` 下文件 mtime 倒序） |
| `GET /api/runs/{id}` | 状态、轨迹、判分、claim、工单终态、变更记录、当时在等什么 |
| `POST /api/runs/{id}/input` | `{answer}` 回答追问，或 `{decision: accept|decline}` 回应确认；不处于等待态则 409 |

### 每个 run 一个数据库文件

路径是 `runs/web/<run_id>.sqlite`。运行开始前会把业务库重置成 fixture 快照——共用同一个文件，
后一次运行就会擦掉前一次的现场，而「现场」正是这个项目要展示的东西。

命令行侧同理：`run_eval.py` 每次运行用 `<out>/_db/<task>_<group>_<rep>.sqlite`。
这不是洁癖。早期两条评测共用 `runs/desk.sqlite` 时，一条轨迹里同一份 operation 记录先被读成
`committed`、几秒后再读成「没有这个记录」——污染不抛异常，只悄悄产出一份结论错误的报告。

### 为什么还要一个侧车 JSON

`runs/web/<run_id>.json` 存 `task_id` / `group` / `mode` / 模型配置。原因是 `AgentRuntime.start_run()`
会自己重写 `runs` 行的 `config_json`，页面需要的信息（尤其「这次是用脚本回放还是真模型」）
不能在 runtime 的地盘上抢字段，索性放在旁边。

### 暂停与续跑走的是同一套持久化

页面上的「等追问」「等确认」两种暂停，和 M2 里跨进程崩溃恢复是同一条路径：

```
runtime 挂起 → status=waiting_for_* + pending_json 落库 + 进程退出
页面提交 → 新进程 from_state() 重建 → deliver_answer() / deliver_confirmation() → resume_run()
```

所以 Web 冒烟在真实模型下同时验证了两件事：页面能驱动运行，以及**确认门签发的 `operation_id`
跨进程仍然有效**。`POST /input` 只接受 `accept`/`decline`；`accept` 之后签发新号、落
`before_commit` 检查点，`decline` 则由运行时自己补一条 `source=runtime_user_declined` 的 claim。

### 页面展示的是判分依据，不是模型的自述

轨迹页刻意把三样东西分开摆：

| 区块 | 内容 | 为什么单独列 |
| --- | --- | --- |
| 判分 | PASS/FAIL + `reasons` | 这是结论 |
| 陈述一致性 | `claim_verdict` 与 `claim_reasons` | 模型说的话与数据库事实是否对得上，和「做没做对」是两件事 |
| 轨迹 | 每次模型调用、每个工具调用、每个状态事件 | `operation_issued` / `recovered_after_timeout` / `budget_exhausted` 这类事件是解释失败的唯一线索 |

一次典型的失败在页面上的样子：判分 FAIL、`reasons` 是 `changes=2 expected=1`、
`claim_verdict=consistent`——模型没有撒谎，它确实写了两条变更，只是没人让它推到那一步。

### 冒烟与测试

```bash
PYTHONIOENCODING=utf-8 python scripts/serve_web.py --port 8848   # 起页面
PYTHONIOENCODING=utf-8 python scripts/smoke_web.py               # 脚本化，不花 token
PYTHONIOENCODING=utf-8 python scripts/drive_run.py <run_id>      # 驱动一个挂起的真实 run
python -m pytest tests/test_web.py -q
```

`tests/test_web.py` 用 `AGENTOPS_WEB_RUNS` 指向 `runs/_webtest`，不污染正式运行记录。

## 14. 仓库外 Agent：端口与外部实现（M2）

到 M1 为止，引擎能跑的前提是一条没被写下来的假设：**业务行、操作账本与运行轨迹在同一个 SQLite 文件里**。
它们确实一直在同一个文件里，所以这条假设从来没被违反过，也就一直没被发现。
一旦业务在别人的服务后面，或者在另一个进程另一个库里，这条假设就直接消失：远端已经提交、本地只收到超时，
「同一个事务」这件事根本不存在。

### 引擎真正要求的三样东西

`src/agentops_harness/ports.py` 把这三样写成两个 Protocol。它们不是新增的抽象层，只是把已经在用的调用点写清楚。

| 端口 | 回答什么 | 谁实现 |
| --- | --- | --- |
| `World` | 世界长什么样（`get_record` / `get_resource` / `get_person` / `search_policies`），以及唯一那条写入路径（`apply_change` / `get_operation` / `snapshot_state`） | `Store`，以及任何实现这七个方法的对象 |
| `Domain` | 这套业务叫什么、有哪些状态、六个工具分别叫什么、规则是什么 | `domains/desk.py`、`domains/expense.py`、`examples/booking/domain.py` |
| `RunLedger` | 一次运行怎么记（`start_run` / `save_snapshot` / `save_checkpoint` / `claim_pending` / `release_pending` / `load_state` / `list_runs` / `get_run`） | `Store`、`examples/booking/ledger.py` 的 `JsonLedger` |

`LedgerWorld = World + RunLedger` 就是 `AgentRuntime.__init__` 拿的那个参数，`serves_both(obj)` 一句话自检。

port 的 docstring 里写了两条实现必须遵守的规矩，两条都是关于诚实、不是关于形状：

1. **写入在状态所在的地方判定。** `apply_change` 必须在同一个事务里对着它即将修改的那一行判规则，并把拒绝**返回**而不是抛出。
   「这里读、那里判」是两个人同时认为版本还有效的标准写法。
2. **不知道的答案不是成功。** 远端超时后，`get_operation` 必须回答它手上真有的记录，不能回答调用方希望的那条；
   读不到就必须抛。引擎靠读这个来恢复，这里客气地猜一下就会变成重复写入。

写完这两条才发现第一版实现有个洞：`ToolRegistry.dispatch` 只在 `_update_status` 里把 `DomainError` 翻成工具结果，
通用分支直接调 handler，于是「查询不可用就抛」照做之后，traceback 冒到 `runtime.run()` 外面，整个 run 死掉。
现在 `dispatch` 统一接了 `DomainError`（详见 [RETROSPECTIVE.md](RETROSPECTIVE.md) §2.18）。

### 域发现是一个注册表，不是一份名单

`domain.get(slug)` 原来是 `if slug == "desk" ... elif "expense"`，`for_fixture` 认 fixture 文件名前缀，
等于引擎认识「desk」「expense」这两个字。现在是：

```python
from agentops_harness import Domain, register
register(MY_DOMAIN, fixture_prefix="booking_")   # 前缀可选，默认 slug + "_"
```

内置的两个域在第一次 `get()` 时自己走同一条路注册（`_autoload`）；调用方先注册自己的世界，不会让内置的变得不可达。

### 一个跑得起来的反例：`examples/booking/`

| 文件 | 是什么 |
| --- | --- |
| `domain.py` | 会议室预订：`requested → confirmed / rejected / cancelled`，四条自己的规则（容量、用途、审批人不能是申请人、状态机） |
| `world.py` | `RemoteBookingWorld`：内存字典 + `operations` 幂等表，外加 `lose_response_at`（提交成功后响应丢失）与 `blind_lookup`（状态查询不可用） |
| `ledger.py` | `JsonLedger`（临时文件 + rename）+ `RemoteAgent`（把世界与账本拼成一个对象） |
| `run.py` | 八个场景一条命令跑完，脚本化响应，不花 token |

八个场景的结果（`python -m examples.booking.run`）：七个判分通过；X-07 **按设计不通过**——
写入响应丢失、查询也不可用，模型把结果说成 `unknown`，判分 `inconclusive`。
一个真的不知道结果的运行，被判成成功才是错的。

### 边界

`bump_version` 不在任何一个端口里。runtime 用它注入「读完之后别人改了这条记录」，是引擎唯一一处超出两个 Protocol 的调用；
仓库外的 world 可以不实现，代价是这一种故障跑不了。`JsonLedger` 的原子性也比 `Store` 弱一档：单进程内锁 + rename 够用，
两个进程共享同一个 JSON 文件就不够了——文件系统没有给「检查-再写」。这两点都写在代码的 docstring 里，而不是留给读者去猜。

## 15. 发行与默认安全（M3 公开 alpha）

这一节回答两件事：**别人怎么装上它**，以及**它默认会替别人保护什么**。

### 名字

| | 值 | 为什么 |
| --- | --- | --- |
| 发行名（PyPI） | `agentops-harness` | `agentops` 已被占用（`GET /pypi/agentops/json` 返回 200）；顶层模块名是全局的，撞了之后报错会出现在别人的代码里 |
| 导入名 | `agentops_harness` | 与发行名不同是有意的：发行名要能被搜到，导入名要能 `import`，PyPI 允许两者不一致 |
| console script | `agentops-harness eval` / `serve` / `version` | 三个子命令分别转发评测入口、起轨迹页、打印版本 |

`pyproject.toml` 里还钉了两条容易漏的：`package-data` 必须带 `db/*.sql`（否则装出来的包没有 schema），
`requires-python >= 3.11`（代码里用了 `X | None` 与 `match`-级语法）。

### 默认脱敏

`RecordingClient` 写下的 `fixtures/cassettes/*.jsonl` 会进提交，里面原本是完整的请求与响应。
现在默认把**自由文本**换成它的长度，只保留结构：

```python
_FREE_TEXT = ("content", "reasoning_content")

def _scrub_text(value):
    """A string becomes its length: the exchange stays readable, the words do not."""
    if not isinstance(value, str) or not value:
        return value
    return f"[redacted {len(value)} chars]"
```

工具调用的参数**一个字都不改**——回放要重放它们、判分器要读它们，掩掉之后文件看起来安全却什么也证明不了。
需要录一份原文时显式 `redact=False` 或 `AGENTOPS_CASSETTE_REDACT=0`，那是一个当场的决定。

### 轨迹页只监听本机

`web.serve(host="127.0.0.1", port=8848, *, allow_public=False)`：非 loopback 且没显式 `allow_public` 时直接 `SystemExit`。
页面没有登录，展示的是整条 trace。容器里必须监听 `0.0.0.0` 才能被发布端口访问，所以 Dockerfile 显式传 `--allow-public`，
`docker-compose.yml` 把发布端口收成 `127.0.0.1:8848:8848`——**容器内全开、宿主机只发本机**。

### 真的从 wheel 装了一次

网络恢复后补上了这一步，也顺手暴露出一个只有装完才发现的问题（见 RETROSPECTIVE §2.23）：

```
pip wheel . --no-deps -w /tmp/wheeltest        # 85909 字节，26 个条目，含 agentops_harness/db/schema.sql
python -m venv /c/tmp/_venvtest && pip install <wheel>
cd /c/tmp && agentops-harness eval --tasks <仓库里的任务文件> --client scripted ...   # 通过
```

失败的第一次报的是 `C:\\tmp\\_venvtest\\Lib\\fixtures\\desk_base.json`：
`PROJECT_ROOT = Path(__file__).resolve().parents[2]` 在 checkout 里是仓库根，在 site-packages 里是 `Lib/`——
格式正确、指向空气。现在的解析顺序是三层：

| 想知道什么 | 怎么找 | 找不到时 |
| --- | --- | --- |
| 仓库根 / 数据目录 | `AGENTOPS_HOME` → 含 `fixtures/` 的仓库根 → 当前工作目录 | 用当前目录，不猜 |
| 任务的世界文件 | 任务文件的第 1–4 层父目录 → `PROJECT_ROOT` | 返回第一个候选路径，让报错说得出话 |

`tests/test_packaging.py` 仍然只证明清单对得上；`tests/test_installed_layout.py` 补的是另一半——
假 site-packages 加 `chdir` 时选当前目录、`AGENTOPS_HOME` 优先、任务文件放一层深也找得到、
`--tasks` 指错时退出 2 且不写报告。

## 16. 两个数字的归属：pass^k 与版本号

这一节记两处「算的不是你以为的那个东西」，修法方向一致：**把量算在能被验证的地方**。

### pass^k：跑满 k 次才算过

`src/agentops_harness/eval_stats.py` 里两个函数：`pass_hat_k(runs, k)` 与 `summarize_repeats(runs, k)`。

```python
def pass_hat_k(runs: list[bool], k: int) -> float | None:
    if k <= 0 or len(runs) < k:
        return None            # not measured, which is not the same as measured to be zero
    return 1.0 if all(runs[:k]) else 0.0
```

`--repeat 1` 时报告里 `pass_hat_k` 是 `None`，而不是悄悄等于 `pass_at_1`；
只跑了一次的任务也会进 `incomplete_tasks`，不会从分母里消失。`run_eval.py` 的汇总循环里，
`attempts[group][task_id]` 的列表是**先取再判断**有没有真的跑过——这和 §11 的可达性自检是同一条规矩：分母不能悄悄变小。

### 版本号由运行时持有，但版本号不是安全性证据

`WriteRequest` 把版本从「调用方的陈述」拆成「陈述 + 运行时的读数」，`scripts/measure_guard_precision.py`
又证明了这条读数**不够**：一个不 bump 计数器的写者对所有计数器守卫都是隐形的，而一次纯 bump 又会
让用户重批一件没变的事。所以真正的守卫读的是**决策事实**，版本号的归属只是它的一半。

```python
expected_version: int              # what the caller says it saw
held_version: int | None = None    # what the runtime read when the person agreed
held_facts: dict | None = None     # the fields the rules actually read, at that same instant

@property
def version_checked(self) -> int:
    return self.expected_version if self.held_version is None else self.held_version
```

| 时刻 | 谁在读 | 存在哪里 |
| --- | --- | --- |
| 用户点「提交」 | 运行时 `_hold_decision(args)` 读一次记录 | `held_version` + `held_facts`，随 `export_state()` 进快照 |
| 进程重启 | `from_state()` 恢复 | 同一份快照，`registry.held_version` / `registry.held_facts` 同步 |
| 提交写入 | `Domain.rules()` 先比 `held_facts`，有漂移即 `RULE-DECISION-FACTS` | 决策事实，不是计数器 |
| 事实没漂移、模型报的数字不符 | 记 `version_claim_ignored`，照常落地 | 「stale ≠ unsafe」得有人照着做 |
| 事实没漂移、版本规则仍看计数 | `replace(req, expected_version=当前, held_version=None)` | 两个守卫不同时生效，否则良性 bump 会被拒 |
| 只持有计数器（无 facts） | 数字不符即 `RULE-VERSION-MATCH` + `stale_proposal` | 直接调 `apply_change` 的调用方走这条 |
| 写入结束 | `_clear_confirmation()` | 清空——一次批准只覆盖一个决定 |

守卫的**位置**也是设计的一部分：它在 `RULE-CONFIRMED-PROPOSAL` 之后、信息门之前。
先答「这是不是人批准的那个提案」，再答「这个提案还成不成立」，报错才对得上调用方做错了什么。
工单、报销单、预订三个领域都改读 `version_checked`；仓库外的 world 同理——它拿到的是 `WriteRequest`，不是模型的参数。

**`decision_fields` 是一句业务陈述，不是调参旋钮。** 三个领域各自申报规则真正读的字段：
报销单是 `("amount", "receipt_no")`（`RULE-RECEIPT-REQUIRED` 与审批额度都读它们），
会议室预订是 `("party_size",)`（`RULE-ROOM-CAPACITY`），工单是空——它的规则只读状态、审批状态、
申请人和 app，三项结构事实已经覆盖。多写一个没有规则读的字段只会让守卫更常拒绝、绝不会更松，
所以这张表写错了会立刻在 `needless` 那一列上暴露（见 `measure_guard_precision.py` 的 expense 世界，9 次）。

## 17. 恢复层：回执丢了之后，怎么不问第二遍

确认门管的是「这个人批准的决定还成不成立」。这一节管另一件事：**决定没错，但结果不知道**。
写入已经到对方那边落地，回执在回来的路上丢了——重发就是第二笔，不重发就可能什么都没做，两个错误都不报错。

`src/agentops_harness/recovery.py` 把这件事收成一个无外部依赖的组件，两个机制按优先级排列：

```python
class ReadBackResolver:
    def __init__(self, *, read_state=None, carry_key=True, max_retries=1): ...
    def run(self, *, intent, tool_name, invoke, args=(), kwargs=None, accepts_key=False) -> Resolution: ...
```

| 机制 | 判据 | 为什么可信 | 什么时候失效 |
| --- | --- | --- | --- |
| 读回 | `drift(before, after)` 非空即「已落地」 | 读的是真东西，不是计数器 | 对方不暴露任何可读状态 |
| 意图键 | 第一次尝试之前就从意图铸出，交给接受 `idempotency_key` 的工具 | 键描述的是那笔意图，不是第几次重试 | 工具签名不收这个参数 |

`flatten(state)` 把嵌套状态展平成 `{leaf_path: repr(value)}`（例如 `subscription.seats[0]`），
所以 `Resolution.moved` 能说出**哪一条事实动了**，而不是只说「有动静」。
`drift()` 在任一侧读不到时返回 `{}`——「读不到」和「没变化」必须是两个答案，否则读回会变成一台静音的谎话机。

判定出来后怎么回给调用方，取决于对方的协议。UndoBench 的 proxy 只把 `idempotent_replay` 或
`status == "RECONCILED_DUPLICATE_SUPPRESSED"` 记为「没有再次提交」，所以 `examples/undobench/substrate.py`
把 `LANDED` / `ALREADY` / `RECOGNISED` 三种判定都翻成这个状态：**对上游来说没发生第二次，对我方来说我知道结局**。

`scripts/undobench_recovery.py` 是这套东西的量尺，四档消融同一批题各跑一遍（12 题 TEST，单 seed）：

| 变体 | CRSR | DER | MER | 归因 |
| --- | --- | --- | --- | --- |
| 读回 + 意图键 | 100.0% | 0.0% | 0.0% | 读回 8 题、意图键 2 题 |
| 只有读回 | 83.3% | 16.7% | 0.0% | 那 2 题读不到任何东西 |
| 只有意图键 | 50.0% | 41.7% | 8.3% | 远端只认出 3 次重放 |
| 都不用（= `naive`） | 25.0% | 66.7% | 8.3% | 8 次重试全部变成重复副作用 |

两个机制**覆盖的题不重叠**，因为它们是同一个问题的两面：能读就问读数，读不到就带凭证。
这也是本节最该记住的一句——**一个守卫的有效范围，等于它读得到的范围**。

这一层不碰确认门，也不碰 `held_facts`：UndoBench 的任务里没有待确认提案、没有 operation_id、没有版本号。
两套机制同时在场的样子，本仓库还没画。



