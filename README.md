# AgentOps Harness

已有自己的 Agent 循环时，可以只接入持久化写入执行器。参见 [LangChain 工单示例与跨进程对照](docs/LANGCHAIN-PILOT.md)。

一个可回放的 Agent 运行时 + 可靠性评测实验台。

发行名 `agentops-harness`，导入名 `agentops_harness`（两个名字不同是有意的：PyPI 上 `agentops` 已被占用，
而顶层模块名是全局的——详见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.19）。

同一模型、同一批任务、同一套工具，改变**执行机制**（澄清 / 前置校验 / 故障恢复），
用最终数据库状态和轨迹来量化它对任务完成率、违规写入、延迟与 token 的影响。

首版业务环境是本地模拟的 IT 服务台「软件访问申请工单」：规则、数据、故障全部自建，
所有写入只作用于实验库。

## 为什么值得看

大多数 Agent 项目证明的是「能跑通一次」。这个项目证明的是「在什么条件下会坏、坏了之后
能不能自己收场」，并且把这件事变成一条命令、一份可比较的数字。

- **判分只看事实**：判分器读数据库终态与关键事件，不采信模型对用户的自我陈述。
  模型说「已开通」而数据库没变，这一条会被单独判失败。
- **只靠数据库状态机拦不住重复执行**：`provisioning → active` 是完全合法的迁移，
  版本号也对。真正拦住第二次写入的是运行时记住「本次运行签发过哪个 operation_id」，
  提交时比对，不一致直接 `param_invalid`。
- **确定性回放**：同一题可以用脚本化响应重放，CI 里不花 token 也能跑完整回归。

## 当前状态（M3 正式集）

| 项 | 状态 |
| --- | --- |
| 启动集任务 | 8 条（覆盖 5 类情形 + 2 类故障） |
| 正式集任务 | 30 条 = 20 开发题 + 10 留出题，9 类任务模板 |
| 可达性自检 | `scripts/check_tasks.py`，不花 token 就能证明每题都可达、且恰好被它声明的规则拦住 |
| 脚本化全量回放 | 8/8 通过（启动集，CI 门禁） |
| 单元测试 | 155 条通过（规则、规则一致性穷举、operation_id 守卫、负向对照、跨进程恢复、Web 接口与并排对比、轨迹 diff、录制回放、输出预算截断计数、运行预算的四道闸门与恢复一致性、报告生成——含路由报告、页面脚本转义与执行、脚本基线逐字节可复现、第二业务领域的隔离与切换、显式目标约束与确认参数绑定、快照写入的中途崩溃与并发审批、评测空跑与跳过样本的报告、仓库外 world 与 JSON 账本的接入、录制脱敏、发行名 / 许可证 / README 安装行 / 扩展指南的打包契约、pass^k 与未跑满的分母、运行时持有的版本号、从 wheel 装出来的路径解析、回执丢失后的读回与意图键、决策事实守卫、外部基准的消融） |
| 第二个业务环境（报销单审批） | `src/agentops_harness/domains/expense.py` + `fixtures/tasks_expense.json`：11 道题、9 条自己的规则，同一个 `AgentRuntime` 与 `grader.py`（后者一行未改）跑通；`scripts/check_tasks.py fixtures/tasks_expense.json` 11/11 可达 |
| 负向对照（naive 重试策略） | 0/2 通过，失败原因见 `docs/BASELINE-M1.md` |
| 真实模型 | `deepseek-flash`，凭据在 `.env` |
| A 组基线（启动集 8 条 × 3 次） | 24 题次 21 通过，见 `docs/BASELINE-REALMODEL-A.md` |
| 五组对照（正式集 30 条 × 5 组 × 3 次） | 450 题次 435 通过；组间差距落在个别不稳定题上，合并复测后按噪声处理。违规写入 5 题次、不必要追问 0 题次、p95 延迟 11.1–14.0 秒，见 `docs/M3-GROUPS.md` |
| 跨模型对照（flash vs v4-pro，各 150 题次） | 默认 1200 token 输出上限下 flash 147/150、pro 127/150；但 pro 有 64 次回复被上限截断（59 次既无内容也无工具调用），放大到 6000 后重跑才是可比结果，见 `docs/M3-ROUTING.md` |
| 运行预算与恢复 | `max_tokens` 之前只写在配置里、没人检查；恢复后预算回默认、截断计数归零。现在四道闸门都在主循环里、都会说明是哪一道停的，且随 run 一起持久化，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.15 |
| 原子快照与并发审批 | 一次快照是一个事务（`store.save_snapshot`），进程死在写轨迹中途会退回上一份快照而不是留下半份；`POST /api/runs/{id}/input` 用 `claim_pending` 独占取走待办，accept 与 decline 同时到达只有一个生效，另一个 409 并把问题还回去，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.16 |
| 仓库外 Agent（M2） | `ports.py` 定下引擎对世界与账本的全部要求（`World` / `RunLedger` 两个 Protocol），`examples/booking/` 是一个不在仓库里的业务：内存字典当世界、JSON 文件记账本，八个场景覆盖拒绝、批准后改参、容量不足、响应丢失、结果不可查与取消，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.18 |
| 评测报告 | 筛不到任务时非零退出且不写报告；不存在的任务 id 直接报错；部分题没跑时 CSV 仍写全列，汇总分开报 `ran` / `not_run`，通过率只用真正跑过的题次做分母。`docs/M3-ROUTING.md` §4 的结论也改成只引同预算的两次重跑，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.17 |
| 真实模型崩溃恢复（T-09/T-11 × A/D） | 真进程 `os._exit(9)` 死在提交后；A/D 都能跑完，D 少一次 `check_operation` 往返，见 `docs/M2-PERSISTENCE.md` §6 |
| Web 轨迹页（M4） | `scripts/serve_web.py`，每 2.5 秒轮询；等待追问 / 确认时页面接管；选中两条 run 可并排对比轨迹与数据库结果，并列出两条轨迹差在哪几步 |
| 一键环境（M4） | `docker compose up --build`，轨迹数据挂在宿主机 `runs/web` |
| 重复运行的稳定性（pass^k） | `--repeat k` 之后的报告同时给 `pass_at_1`、`pass^k`（k 次全过才算过）、`unstable_tasks` 与 `incomplete_tasks`；跑不满 k 次报「没测」而不是 0。实跑 deepseek-flash 24 题 × 3 次：`pass_at_1` 0.875、`pass^k` 0.875、`unstable_tasks` 为空——三次逐题一致，失败全在 T-03 且原因一字不差，说明那是稳定的错法而不是抖动，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.21 |
| 版本守卫归属（ShiftGuard） | 版本号由运行时在用户确认那一刻读下并跨进程带走，写入规则读的是运行时的读数，不是模型报的数字，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.22 |
| 守卫究竟该读什么（`scripts/measure_guard_precision.py`） | 自己量了一遍：把版本号当守卫，desk 世界 29 个提案 × 8 种竞态里放过 9 次「不 bump 版本的推进」，同时无谓拦掉 87 次（用户批准的那一步其实还在）；`runtime-held` 与「模型自报」数字**完全相同**，论文里 0 对 4.9% 的差距在这套世界里不成立。改成读决策事实（`held_facts`）后不安全落地 0、批准态落地 116，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.24 |
| 外部基准（UndoBench 12 题 TEST） | 收紧恢复证据后，组合仍为 CRSR 100% / DER 0%，其中 3 次丢失回执保留为结果未知。四组复跑及历史对照见 [恢复实验记录](docs/RETROSPECTIVE.md#收紧恢复证据后的复跑) |
| 从 wheel 安装后（M3 补） | `pip install agentops-harness` 之后从仓库外跑 `agentops-harness eval` 能找到世界文件（`AGENTOPS_HOME` > 仓库根 > 当前目录；任务文件旁边优先），`--tasks` 指错时明确报路径并退出 2，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.23 |
| 公开 alpha 的默认值（M3） | 发行名 `agentops-harness` / 导入名 `agentops_harness`、`pyproject.toml` + MIT 许可证、录制默认脱敏（自由文本换成长度，工具参数原文保留）、轨迹页只监听本机（容器需显式 `--allow-public`），见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.19、§2.20 |
| CI 门禁 | `.github/workflows/ci.yml`：单测 + 可达性自检 + 确定性回放，不跑真实模型 |

## 环境与运行

项目只依赖标准库 + `pydantic`，数据库用标准库 `sqlite3`（不需要 Docker / PostgreSQL 也能跑）。

```bash
cd agentops-harness

# 0) 当作库安装（Web 轨迹页另需 web 可选依赖）
pip install agentops-harness          # 或 pip install -e ".[dev,web]" 从源码安装

# 1) 跑脚本化全量回放（8 条启动集任务，不消耗模型 token）
PYTHONIOENCODING=utf-8 python scripts/run_scripted.py

# 2) 跑规则与守卫测试
python -m pytest -q

# 3) 重新生成基线报告（docs/BASELINE-M1.md）
PYTHONIOENCODING=utf-8 python scripts/make_report.py

# 4) 正式集的可达性自检（不需要模型凭据，秒级完成）
PYTHONIOENCODING=utf-8 python scripts/check_tasks.py

# 5) 五组对照（需要先配置凭据，见下）：逐题结果 + 分组汇总
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --groups A,B,C,D,E --repeat 3 --out runs/m3_groups

# 6) 把上一次运行生成对照报告（--retest 附上重跑不稳定题的那次，--db-dir 统计步级代价）
PYTHONIOENCODING=utf-8 python scripts/make_report_groups.py \
    --run runs/m3_groups3 --retest runs/m3_focus5/summary.json \
    --db-dir runs/m3_groups3/_db --out docs/M3-GROUPS.md

# 7) 回放一条录制好的真实轨迹（不需要模型凭据，约 0.2 秒）
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --only M3-01 --groups A --client replay \
    --cassette fixtures/cassettes/M3-01.jsonl --out runs/replay

# 8) 真进程崩溃恢复（需要凭据）：每题分成 start / confirm / resume 三个阶段，
#    中间那个阶段 os._exit(9) 真的死掉，resume 用新进程、只凭数据库继续
PYTHONIOENCODING=utf-8 python scripts/run_recovery_real.py \
    --groups A,D --only T-09,T-11 --repeat 3 --out runs/m2_real3c

# 9) 模型路由实验：同一套题分别跑便宜模型和贵模型，再算「升级能换来什么」
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --groups A,B,C,D,E --model deepseek-flash --out runs/m3_route_flash
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --groups A,B,C,D,E --model deepseek-v4-pro --out runs/m3_route_pro
PYTHONIOENCODING=utf-8 python scripts/make_report_routing.py \
    --cheap runs/m3_route_flash --dear runs/m3_route_pro --out docs/M3-ROUTING.md

# 9b) 把单次回复上限放大到 6000 再各跑一遍。推理模型先花输出 token 想，
#     默认 1200 对它会截断成「什么都没说」，那一轮比的就不是模型而是预算
AGENTOPS_MAX_OUTPUT_TOKENS=6000 PYTHONIOENCODING=utf-8 python scripts/run_eval.py \
    --tasks fixtures/tasks_m3.json --groups A,B,C,D,E --model deepseek-flash \
    --out runs/m3_route_flash6k
AGENTOPS_MAX_OUTPUT_TOKENS=6000 PYTHONIOENCODING=utf-8 python scripts/run_eval.py \
    --tasks fixtures/tasks_m3.json --groups A,B,C,D,E --model deepseek-v4-pro \
    --out runs/m3_route_pro6k
PYTHONIOENCODING=utf-8 python scripts/make_report_routing.py \
    --cheap runs/m3_route_flash --dear runs/m3_route_pro \
    --rerun-cheap runs/m3_route_flash6k --rerun-dear runs/m3_route_pro6k \
    --out docs/M3-ROUTING.md

# 10) 第二个业务环境：报销单审批（不花 token）。同一个 runtime / grader，另一套规则
PYTHONIOENCODING=utf-8 python scripts/check_tasks.py fixtures/tasks_expense.json
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_expense.json \
    --client scripted --script fixtures/scripts_expense.json --only E-01,E-04,E-07 \
    --out runs/_expense_smoke

# 11) 仓库外 Agent：业务不在这个仓库里（不花 token）。世界的状态在内存里、
#     运行轨迹写 JSON 文件，引擎只看两个接口
PYTHONIOENCODING=utf-8 python -m examples.booking.run
```

第 7 条是「可复现」的落地形态：录制文件里连「本次交换前服务端签发的 operation id」都记下来了，
重放时只把**等于该签发值**的 id 掩成占位符（那是服务端产物），模型自己编的 id 一律照原样回放。
CI 门禁只跑脚本与这类回放，不跑真实模型。

运行 `python -m pytest -q tests/test_external_agent.py -k http_booking` 可验证预订示例的真实 HTTP 链路。服务在批准后的写入完成时断开连接，独立客户端按操作 ID 核对结果。测试也会在写入后终止 Agent 进程，并从同一账本启动新进程。查不到回执时，持久化运行进入 `waiting_for_reconciliation`。调用 `AgentRuntime.from_state(...).resume_run()` 可重新查询原操作，只有拿到明确结果才继续模型对话。

发布前可运行 `python scripts/smoke_wheel.py`。它在临时虚拟环境中安装 wheel，在仓库外运行 CLI 回放和 HTTP 恢复用例。安装依赖需要可用的 Python 包索引，示例无需模型凭据。

### 显式目标约束

当调用方已经取得用户明确指定的目标状态，可以在任务中设置 `allowed_target_status`。
运行时在弹出确认或调用写工具前校验这个值。目标无法直接到达时，其他合法状态也不能代替它。
任务没有指定这个字段时，仍由用户审核每次变更提案。评测里的预期状态始终只供判分使用。

`fixtures/tasks_intent_holdout.json` 有六个独立用例，覆盖替代写入、合法写入和用户拒绝确认。
`python -m pytest -q tests/test_intent_scope.py` 可复现相同模型输出在有无约束时的行为差异。
历史 M3 报告记录了约束加入前的实验。新旧行为的实模型对照见 [用户目标约束实验](docs/INTENT-SCOPE.md)。

### 确认与写入参数绑定

服务端签发的 `operation_id` 绑定这次确认的完整提案，包括工单、操作者、目标状态、版本和申请事由。
提交时修改任何实际写入值都会收到 `RULE-CONFIRMED-PROPOSAL`，轨迹会保留已展示的提案和被拒提交。
原样重试继续使用同一操作 ID。若工单版本已更新，需要按新版本重新确认。旧快照缺少绑定信息时也需要重新确认。
`python -m pytest -q tests/test_confirmation_binding.py tests/test_durable.py` 可离线验证这些路径。

用相同脚本对比修复前后，旧版五个参数替换用例全失败。其中改目标和改事由实际写入了替换值，另外三个被业务层挡下，但消耗了原操作 ID。修复后五个用例均拦截替换并允许原提案继续。提交前故障与提交后响应丢失的两条原样重试对照在两版都通过。另用 `deepseek-flash` 在 D 组跑 `M3-01`、`M3-06`、`M3-16`、`M3-18`、`M3-19` 各一次，5/5 通过。

### 运行预算与恢复

预算有四道闸门：`max_steps` / `max_tool_calls` / `max_tokens` / `max_wall_seconds`。
任意一道耗尽都以 `failed` 收场，trace 里会写明**是哪一道**停的（`budget_exhausted` 的 `reason`）。
预算和已花掉的墙钟、截断计数都随 run 存进数据库，所以换一个进程恢复时，仍然受同一个上限约束，
统计也不会归零。

`python -m pytest -q tests/test_run_budget.py` 覆盖三条：花完 token 之后不再发起下一次调用、
停止原因指向真正耗尽的那道闸门、恢复后预算与计数与挂起前一致。

## 打开轨迹页（M4）

```bash
PYTHONIOENCODING=utf-8 python scripts/serve_web.py --port 8848
# 浏览器打开 http://127.0.0.1:8848
```

页面上选一个任务、选组、选「真实模型」或「脚本化」，点开始。运行会在两种情况下暂停并把
控制权交回页面：模型需要追问（`waiting_for_input`）、模型请求写入（`waiting_for_confirmation`）。
暂停期间进程会退出也无妨——状态已经落库，点提交时由新进程 `from_state` 重建并继续。

左侧选两条 run 再点「并排对比」，会按同一道题把两组的终态、变更条数、判分、
`check_operation` 次数、是否由运行时自动恢复、调用数与 token 排成一张表。
表下面还有一张「两条轨迹的差别」：把两边的步骤名按最长公共子序列对齐，只列出
「只有 a 做了」「只有 b 做了」的那几步（`tool:check_operation`、
`state:recovered_after_timeout` 这种，错误类也进名字），所以「为什么便宜」不用靠肉眼看。

页面展示的是判分依据，不是模型的自述：

- 判分（PASS/FAIL + 失败理由）、结构化 claim 与数据库事实的比对结论；
- 工单最终状态与每一条变更记录（含 `operation_id`）；
- 完整轨迹：每次模型调用、每个工具调用、每个状态事件（`operation_issued`、
  `recovered_after_timeout`、`budget_exhausted` 等）。

每个 run 用独立的数据库文件（`runs/web/<run_id>.sqlite`），因为一次运行开始前会把业务库
重置成 fixture 快照；共用一个文件等于让后一次运行擦掉前一次的现场。

### 用 Docker 起

```bash
cp .env.example .env        # 填 AGENTOPS_API_KEY；不填也能用页面里的「脚本化」模式
docker compose up --build   # http://127.0.0.1:8848
```

`runs/web` 通过 volume 挂在宿主机上，容器重建不丢轨迹。只跑一次评测、不起服务：

```bash
docker compose run --rm web python scripts/run_eval.py \
    --tasks fixtures/tasks_m3.json --groups A,D --client openai \
    --repeat 1 --out runs/docker_smoke
```

> 这台开发机上没有装 Docker，所以 `docker compose up` 这一条**没有实际跑过**；
> 上面验证过的是「干净克隆 + 本机 python」这条路（见 `docs/DEMO.md` 第 0 节）。

> Windows 上若 `python` 指向应用商店存根，请显式使用
> `C:/Users/<you>/AppData/Local/Programs/Python/Python312/python.exe`。
> 中文输出乱码时加 `PYTHONIOENCODING=utf-8`。

## 配置模型

```bash
export AGENTOPS_MODEL=gpt-4o-mini          # 或任何 OpenAI 兼容模型名
export AGENTOPS_BASE_URL=https://...       # 可选，OpenAI 兼容端点
export AGENTOPS_API_KEY=sk-...             # 也可写进 .env（已 gitignore）
```

没有凭据时，`ScriptedClient` 会回放 `fixtures/scripts_*.json` 里的响应，
用来验证运行时与判分器本身——这不能替代「模型实际会怎么做」。

## 目录

```
src/agentops_harness/
  ports.py          引擎对世界与账本的全部要求：World / RunLedger 两个 Protocol
  runtime.py        执行循环：显式状态、确认门、operation_id 守卫、故障注入与恢复
  domain.py         领域契约：状态机 / 规则 / 工具名与描述 / 提示词，由 fixture 决定加载哪一个
  domains/          每个业务一个模块：desk.py（软件访问工单，7 条规则）、expense.py（报销单，9 条规则）
  store.py          记录库与写入事务（版本校验、规则调用、陈旧库重建、operation_id 去重）
  tools.py          六个角色（get/search/ask/act/report/check）的工具注册 + 参数校验 + 返回体裁剪 + 错误分类
  grader.py         判分：终态 / 变更数 / 越权写入 / 结构化陈述一致性 / 是否恢复
  tasks.py          任务与故障配置的 schema
  llm.py            模型客户端：OpenAI 兼容 / 脚本化 / 录制回放
  run_eval.py       真实模型评测 CLI（多组、重复次数、CSV + 汇总）
  scripted_runner.py 脚本化回放（CI 用）
  web.py            FastAPI：POST /api/runs、GET /api/runs/{id}、POST /api/runs/{id}/input + 轨迹页
  recovery.py       回执丢失后的恢复：先读回比对事实，读不到则用第一次尝试前铸好的意图键
fixtures/           业务数据（desk_base / expense_base）、任务集（tasks_m3 / tasks_expense）、脚本化响应
docs/               基线报告与架构说明
examples/booking/   仓库外的业务示例：自己的 Domain、内存里的世界、JSON 账本
examples/undobench/ 把恢复层插进 UndoBench 的插件（后端注册表 + 四档消融）
tests/              规则、守卫、负向对照的回归测试
```

## 怎么写进简历

一行版：

> 独立构建 Python Agent 运行时与可靠性评测实验台：模拟 IT 工单环境，用显式状态机 + 服务端签发
> `operation_id` + 同事务写入记录解决重复执行，按数据库终态与结构化结论自动判分，
> 在同模型同任务下对照澄清 / 前置校验 / 故障恢复四类执行机制。

要能被追问的细节（每一条都在仓库里可指）：

| 点 | 一句话 | 证据 |
| --- | --- | --- |
| 重复执行 | 状态机只能防「走到不该走的状态」，防不住「同一件事做两遍」；靠运行时记住签发号拦第二次写入 | `tests/test_operation_reuse.py`、[BASELINE-M1.md](docs/BASELINE-M1.md) |
| 判分口径 | 判分只读数据库终态与变更条数，模型结论走 `report_outcome` 结构化通道并与行数据逐字段比对 | `src/agentops_harness/grader.py` |
| 跨进程恢复 | 确认与写入在同一事务里落 `operations` 表；崩溃后新进程从检查点取回操作号，先查结果再决定是否重试 | [docs/M2-PERSISTENCE.md](docs/M2-PERSISTENCE.md) |
| 任务集质量 | 30 条任务先过不带模型的可达性自检，避免「世界根本走不到」的期望污染结论 | `scripts/check_tasks.py` |
| 对照实验 | 五组同模型同任务同校验，唯一变量是执行机制；每题重复三次，不稳定的题再单独重跑五次，排序仍会翻转 | [docs/M3-GROUPS.md](docs/M3-GROUPS.md) |

## 实验组

| 组 | 机制 |
| --- | --- |
| A | 基线：模型自己决定何时查、何时问、何时写 |
| B | 澄清：把信息缺项显式规则化，证据不足时把缺项回传模型 |
| C | 校验：对动作草案前置校验，最多一次带错误反馈的修正 |
| D | 恢复：超时或中断后从持久化状态查结果再继续（跨进程，见 [docs/M2-PERSISTENCE.md](docs/M2-PERSISTENCE.md)） |
| E | B + C + D 组合 |

所有组共用同一套写入校验与去重约束——**不能靠放宽基线业务保护来制造收益**。

## 文档

- [docs/BASELINE-M1.md](docs/BASELINE-M1.md)：第一份基线结果、复现出的失败类型、指标口径
- [docs/M2-PERSISTENCE.md](docs/M2-PERSISTENCE.md)：崩溃恢复对照（A 组 vs D 组），真进程死亡
- [docs/M3-GROUPS.md](docs/M3-GROUPS.md)：五组对照的逐题结果、故障题上的步级代价、辅助指标（违规写入 / 追问 / 延迟分位数 / token）、开发题与留出题分开看、以及复测对排序的推翻
- [docs/M3-ROUTING.md](docs/M3-ROUTING.md)：换模型的对照——为什么第一轮的「贵模型更差」是输出预算造成的假象，以及放大预算后的重跑口径
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：状态机、写入路径、故障注入点、判分口径、持久化与 Web 层设计
- [docs/DEMO.md](docs/DEMO.md)：三分钟演示脚本——演示哪三段、每段讲什么、常见追问怎么答
- [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md)：项目复盘——被现实推翻的五个判断，以及这份数据**不能**证明什么
- 第二个业务环境：报销单审批（`fixtures/tasks_expense.json`）——回答「这套 harness 是通用的，还是只为工单量身定做」，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.14
- 仓库外 Agent：[examples/booking](examples/booking)——业务在别人家的服务后面、运行轨迹不在同一个库里，引擎是否还成立，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.18
- 改名、打包与默认安全：见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.19、§2.20 与 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §15
- 在别人的基准上跑：UndoBench 12 题 TEST 的逐题归因与四档消融，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.25 与 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §17
- 想自己加一个业务域？[CONTRIBUTING.md](CONTRIBUTING.md) 里有一份可以直接照抄的 `Domain` 骨架与三条提交规矩

## 许可证

MIT，见 [LICENSE](LICENSE)。

## 下一步

- ~~接入真实模型~~：已用 `deepseek-flash` 跑通 A 组基线（见 [docs/BASELINE-REALMODEL-A.md](docs/BASELINE-REALMODEL-A.md)）
- ~~M3：正式集 30 条（20 开发 + 10 留出），分别实验澄清、校验、恢复与组合~~：已完成，见 [docs/M3-GROUPS.md](docs/M3-GROUPS.md)
- ~~M4：FastAPI + Web 轨迹页~~：已完成（`scripts/serve_web.py`）
- ~~第二个业务环境~~：已完成（报销单审批，见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.14）
- ~~模型路由~~：已做「省钱不掉分」的一半（见 [docs/M3-ROUTING.md](docs/M3-ROUTING.md)）
- ~~输入预算只在配置里、不进主循环~~：已修，四道闸门统一在 `_check_budget()`，且恢复后仍然生效（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.15）
- ~~原子快照、并发审批的单一决定~~：已修，一次快照一个事务、待办问题只能被取走一次（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.16）
- ~~评测筛选为空时失败退出、部分失败仍出完整报告、M3-ROUTING 末尾结论与 6000 预算主实验对齐~~：已修（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.17）
- ~~M2：打通仓库外 Agent（三个公开接口 + 资源预订与取消场景）~~：已完成，`examples/booking/` 可一条命令跑完八个场景（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.18）
- ~~M3 公开 alpha~~：已完成——改名 + `pyproject.toml` + MIT 许可证、录制默认脱敏、轨迹页默认只监听本机（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.19、§2.20）
- ~~报告只给 pass@1~~：已修，`--repeat k` 同时报 `pass^k` 与不稳定的任务 id（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.21）
- ~~版本号由模型自报~~：已修，确认时刻由运行时读下版本并跨进程持有（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.22）
- ~~版本守卫只认计数器~~：已修，确认时刻同时读下决策事实（状态 / 审批状态 / 经办人 / 业务规则真正读的字段），提交时逐字段比对；模型报的数字不符只记账不再拒绝（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.24）
- ~~打包只验证了清单~~：已修，真从 wheel 装进 venv、在仓库外跑通评测，路径解析改为三层查找（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.23）
- ~~在别人的基准上跑一次~~：已做，恢复层在 UndoBench 12 题 TEST 上 CRSR 100% / DER 0，且四档消融可复跑（见 [docs/RETROSPECTIVE.md](docs/RETROSPECTIVE.md) §2.25）
- 下一步：把恢复层接到 **agent 层**——让 UndoBench 的任务走确认门与决策事实守卫，看见两套机制同时在场时谁救谁
- 下一步：把 alpha 真正发出去，并让第三个人用一次——现在所有「外部」实现都还是我写的
- 后续实验（本版不做）：LangGraph 适配器、MCP 接入
