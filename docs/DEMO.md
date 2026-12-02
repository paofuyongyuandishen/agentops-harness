# 三分钟演示脚本

目标是让看的人在三分钟内相信三件事：**判分只看事实**、**只靠状态机拦不住重复执行**、
**机制改动的收益要能指出具体是哪一次往返**。每一段都对应仓库里真实存在、可直接重跑的命令；
第三件事最初我自己也讲成「通过率会变好」，实测之后改成了现在这句（见 §3 与 [RETROSPECTIVE.md](RETROSPECTIVE.md) §2.7）。

## 0. 先把环境跑起来（约 40 秒）

```bash
cd agentops-harness
PYTHONIOENCODING=utf-8 python scripts/run_scripted.py   # 8/8，不花 token
python -m pytest -q                                      # 155 passed
PYTHONIOENCODING=utf-8 python scripts/serve_web.py --port 8848
```

`run_scripted.py` 证明的是**运行时与判分器本身**是对的，与模型好坏无关。这一点先讲清楚，
后面用真实模型得到的数字才有意义。

## 1. 判分只看事实，不看模型怎么说（约 60 秒）

打开 `http://127.0.0.1:8848`，选任务 `M3-06`（APP-WIKI 工单缺申请事由）、A 组、真实模型，开始。

页面会在 `waiting_for_confirmation` 停下并显示服务端签发的确认内容。点「提交」。
模型可能继续推第二步，也可能会收尾。等它结束后看右侧：

- **判分**区：`FAIL`，理由 `changes=2 expected=1` / `final_status=approved expected=awaiting_approval`；
- **陈述一致性**区：`consistent`——模型没撒谎，它确实写了两条变更；
- **变更记录**区：两条，`operation_id` 各不相同，说明这是两次真实的业务写入，不是一次被重复统计。

要讲的那句话：**这两块必须分开看。数据库对、模型也说真话，任务仍然可能是错的**——
没人让它把工单推到 `approved`。反过来的情形同样存在：M1 里的 naive 策略写得一手好报告，
数据库却一条都没动（见 [BASELINE-M1.md](BASELINE-M1.md)）。

## 2. 状态机拦不住的那类错误（约 60 秒）

回放 M1 的负向对照：

```bash
PYTHONIOENCODING=utf-8 python scripts/make_report.py   # 重算 docs/BASELINE-M1.md
```

讲这一组：写入已提交但响应超时（T-07）时，naive 策略重读工单、发现状态还是 `approved`，
于是又提交一次 `approved → provisioning`。这次提交的**迁移合法、版本号也对**，
所有业务规则一条都没违。真正拦住它的是运行时记住「本次运行签发过 `op_…`」，
提交时比对不一致直接 `param_invalid`。

一句话：**业务状态机防的是「走到不该走的状态」，防不住「同一件事做两遍」**。

## 3. 对照实验：机制收益在哪里，以及它为什么测不出来（约 40 秒）

```bash
PYTHONIOENCODING=utf-8 python scripts/run_eval.py \
    --tasks fixtures/tasks_m3.json --groups A,B,C,D,E --client openai \
    --repeat 3 --out runs/m3_groups3
PYTHONIOENCODING=utf-8 python scripts/make_report_groups.py \
    --run runs/m3_groups3 --retest runs/m3_focus5/summary.json \
    --db-dir runs/m3_groups3/_db --out docs/M3-GROUPS.md
```

打开 [M3-GROUPS.md](M3-GROUPS.md)，按顺序讲三张表：

1. **各组总览**：五组同模型、同任务、同工具、同写入校验，唯一变量是执行机制。
   数字是 A 95.6%、B 98.9%、C 100%、D 93.3%、E 95.6%——**看起来 C 最好、D 最差**。
2. **逐题对照 + §3c 复测**：30 道题里 26 道在五组都满分，失败只落在 4 道上。
   把会摇摆的三道题单独再跑五遍，排序直接翻转（D 组从最差变成中游，E 组变成最好）。
   **这才是诚实的结论：机制的可测收益小于重复运行的波动。**
3. **§2b 故障题上的实际代价**：这里才有真收益——D/E 组由运行时自己查原操作，
   模型少一次 `check_operation` 往返、平均少约 1.5–3.5K token。收益是**成本**，不是正确率，
   因为基线组本来就会自己去查，只是多花一趟。
4. **§2c 辅助指标**：通过率会晃，这些不会——五组都是 0 次不必要追问、12/12 该问就问到位；
   违规写入只有 1–3 次、全落在同一道「用户要求跳过流程」的题上；p95 延迟 11.1–14.0 秒。
5. **§3d 开发题 vs 留出题**：留出题上五组 29–30/30，没有一组比开发题更低，
   说明这些机制不是只对作者自己写的那 20 道题有效。

要主动交代的短板（说在前面，比被问到更好）：

- 这套任务集对五组都太容易，8 个模板没有区分度，机制没有可测空间；
- 辅助指标里「该问就问了」五组都是 12/12，天花板效应同样存在，它证明的是没退步，不是机制更强；
- C 组的「前置校验」只能拦住**这一次**写入，拦不住模型换个目标再写一次；
- B 组（澄清注入）只对 `missing_info` 模板生效，却整体改变了模型的行动倾向，早期一轮里比基线更差。

## 2b. 同一道题的两条轨迹并排看（约 30 秒）

在页面上用 A 组和 D 组各跑一遍同一道故障题（比如 `M3-16`，选「真实模型」；
脚本化只有 T-01～T-08 的响应，正式集的题会直接报「没有脚本化响应」），
左侧选中这两条 run，点**并排对比**。表里会并排给出：

- 工单终态与变更条数——两组必须相同，否则「恢复」就是多写了一次；
- 模型有没有自己查 `check_operation`——A 组有、D 组没有；
- 是否出现运行时自动恢复（`recovered_after_timeout`）与调用数、token。

再往下是一张**两条轨迹的差别**：把两边的步骤名对齐（`tool:check_operation`、
`state:recovered_after_timeout` 这种）取最长公共子序列，只列出「只有 a 做了」「只有 b 做了」的那几步。
实测一次 A/D 对比的输出是：

```
only_a: llm:deepseek-flash, tool:check_operation
only_b: tool:search_policy, state:recovered_after_timeout
shared: 15
```

步骤名里带上错误类（`tool:update_ticket_status!/transient`），否则「注入了超时的那一步」
会和「一次成功写入」被当成同一步，diff 就白算了。

要讲的一句：**判分只看数据库，所以「省了一次往返」只能从轨迹里看出来**，
这也是这个页面的意义——它不是日志查看器，是把判分依据摆在同一屏上，而且能指出差在哪几步。

## 3b. 让进程真的死在写入之后（约 60 秒）

```bash
PYTHONIOENCODING=utf-8 python scripts/run_recovery_real.py \
    --groups A,D --only T-09,T-11 --repeat 3 --out runs/m2_real3c
```

每题分三个阶段起**真进程**：`start` 跑到需要确认 → `confirm` 在写入完成、响应还没回来时
`os._exit(9)` 直接死掉 → `resume` 用新进程、只凭数据库重建对话继续。要讲的三件事：

1. 崩溃不是模拟的：`SimulatedCrash` 故意不继承 `Exception`，任何 `except` 都接不住它。
2. 死之前那条 assistant 消息里的 tool_call 没有对应的 tool 回复，这种对话直接喂回模型会报错，
   所以重启后第一步是 `_fill_dangling()` 先把悬空调用补成事实——补的是查到的结果，不是一句「未知」。
3. 主指标不只看终态，还要看 `operations` 表：A/D 两组都是 `['committed']` 一条，
   也就是**同一件事没有被做第二遍**。

收益在哪：见 [M2-PERSISTENCE.md](M2-PERSISTENCE.md) §6。A 组每次重启后自己查 `check_operation`
（6 题次 6 次），D 组 0 次，平均 llm 调用 7.17 → 6.33。

要主动交代的短板：A 组这次也全过——真实模型会自己把事实查回来，所以「没有持久化就会撒谎」
这个直觉是错的；持久化省的是往返次数，不是挽回一个必然发生的错误。

## 4. 一条失败的轨迹可以不带密钥重放（约 30 秒）

```bash
PYTHONIOENCODING=utf-8 python scripts/run_eval.py \
    --tasks fixtures/tasks_m3.json --only M3-01 --groups A \
    --client replay --cassette fixtures/cassettes/M3-01.jsonl --out runs/replay
```

同一道题，真实模型跑一次约 7 秒、1.3 万 token；重放约 0.2 秒，**没有发出任何请求**。
报告里的 token 数是录制时记下的，不是重放消耗的——这一点要讲清楚，否则「0.2 秒跑完 1.3 万 token」听起来像假的。
录制的文件里连「本次交换前服务端签发的 operation id」都记下来了——重放时只把**等于这个签发值**的
id 掩成占位符（那是服务端产物），模型自己编的 id 一律照原样回放，否则会把要复现的错误一起抹掉。

要讲的那句话：**「可复现」不是再跑一遍，而是把当时发生的事固化成一个能离线重演的文件**。
它同时是 CI 门禁的基础——CI 只跑脚本与回放，不跑真实模型。

## 5. 跨模型对照：先证明预算不是变量（约 40 秒）

```bash
# 默认单次回复上限 1200 token 各跑一遍，再把上限放到 6000 各跑一遍
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --groups A,B,C,D,E --model deepseek-flash --out runs/m3_route_flash
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_m3.json \
    --groups A,B,C,D,E --model deepseek-v4-pro --out runs/m3_route_pro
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
```

打开 [M3-ROUTING.md](M3-ROUTING.md)，按顺序讲：

1. **§2 总览**：默认预算下 flash 147/150、pro 127/150，pro 慢 3.8 倍还多失败 20 次。
   只看这一张表，结论会是「更强的模型更差」。
2. **§2b 输出预算有没有变成变量**：pro 的 705 次模型调用里 64 次停在 1200 token，
   其中 59 次既没有内容也没有工具调用——推理模型先花输出 token 想，额度用完就无话可说。
3. **§2c 放大预算之后重跑**：上限改成 6000 重跑，截断归零，两边都只剩任务本身的难点。
   **跨模型结论只认这一节。**

要讲的那句话：**「只换 `model=` 一个字段」不叫只换模型**。预算、提示词、工具集合都会改变
模型能说多少话；这类偏差有方向性——它总是让更需要思考的模型看起来更差，恰好和「更强」相反。
见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.13。

## 6. 换一个业务，机制不用改（约 40 秒）

```bash
PYTHONIOENCODING=utf-8 python scripts/check_tasks.py fixtures/tasks_expense.json
PYTHONIOENCODING=utf-8 python scripts/run_eval.py --tasks fixtures/tasks_expense.json \
    --client scripted --script fixtures/scripts_expense.json --only E-01,E-04,E-07 \
    --out runs/_expense_smoke
python -m pytest -q tests/test_second_domain.py
```

第一行不花 token、三秒出结果：11 道报销单题目全部可达，且每题恰好被它声明的规则拦住——
`RULE-CLAIM-NOT-SELF`（申请人不能自己批）、`RULE-RECEIPT-REQUIRED`（没发票不给提交）、
`RULE-AMOUNT-AUTHORITY`（超成本中心额度要总监）、`RULE-PAYMENT-AUTHORITY`（只有财务能标记已付款）。
这四条规则在工单世界里一条都不存在。

要讲的三个点：

1. **业务词只活在 `domains/` 里**。`src/agentops_harness/domains/desk.py` 是软件访问工单（7 条规则），
   `domains/expense.py` 是报销单（9 条规则）。状态机、工具名与描述、提示词、确认文案全在 `Domain` 里，
   运行时只剩六个角色 `get/search/ask/act/report/check`。
2. **`grader.py` 一行没改**。它只读 `snapshot_state(record_id)` 的终态与变更条数，
   从来就不认识业务——这正是「判分只看事实」那句话的具体形状。
3. **验收不是「能跑」，是「第二套规则在生效」**。`tests/test_second_domain.py` 断言：
   同一个 `Store`，用 `T-3001` 查不到报销单、用 `C-4001` 查不到工单；
   同一个规则入口，工单世界报 `RULE-APPROVAL-AUTHORITY`、报销单世界报 `RULE-CLAIM-NOT-SELF`，
   **两组规则 id 没有交集**。

要主动交代的短板：两套业务模型都是我写的，复杂度远低于真实 ERP；而且改表名让磁盘上旧的
sqlite 文件变成半个世界（同名表不同列 + 旧外键），必须靠 `PRAGMA table_info` 比对后重建——
**表名也是接口**。见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.14。

## 7. 换一条存储边界，机制也不用改（约 40 秒）

```bash
PYTHONIOENCODING=utf-8 python -m examples.booking.run
python -m pytest -q tests/test_external_agent.py
```

`examples/booking` 是一个不在这个仓库里的业务：会议室预订。它的状态在内存字典里，运行轨迹写 JSON 文件，
两条记录**不在同一个事务里**——这是 M2 之前的引擎从来没被验证过的地方。第一行跑八个场景：

| 场景 | 要看的 |
| --- | --- |
| X-01 / X-08 | 确认与取消各一次写入；取消不是「确认反过来」，是状态机自己的另一条边 |
| X-02 | 用户拒绝：0 次写入，状态不变 |
| X-03 | **批准之后改参数**：引擎拒绝，`RULE-CONFIRMED-PROPOSAL` 进违规列表，世界里的写入次数是 **0** |
| X-04 | 12 人订 8 座会议室：被 `RULE-ROOM-CAPACITY` 拦住 |
| X-06 | **写入成功但响应丢了**：模型查 `check_operation` 后收尾，写入次数是 1 不是 2 |
| X-07 | 响应丢了 **且** 查询也不可用：模型说 `unknown`，判分 `inconclusive`——**按设计不通过** |

要讲的三个点：

1. **引擎只要两样东西**：`ports.World`（世界长什么样 + 唯一那条写入路径）与 `ports.RunLedger`（一次运行怎么记）。
   `examples/booking/ledger.py` 里那个 `RemoteAgent` 全是转发，没有任何判断——如果引擎需要第三样东西，它就跑不起来。
2. **端口的第一条规矩是「写入在状态所在的地方判定」**。所以 `apply_change` 拒绝时是**返回**而不是抛；
   查询不到答案时则必须抛，让模型看见「状态未知」而不是「记录不存在」。这两条方向相反，写反了就会重复写入。
3. **X-07 是唯一红的，而它是对的**。一个真的不知道结果的运行被判成成功，等于奖励猜。

要主动交代的短板：`bump_version`（并发编辑故障）不在端口里，是这个例子里唯一超出契约的调用；
`JsonLedger` 的原子性只到单进程——文件系统没给「检查-再写」，这条写在它的 docstring 里。
见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.18。
## 8. 这是一个能安装的库，默认值也是安全的（约 30 秒）

```bash
python -m pytest -q tests/test_packaging.py tests/test_cassette_redaction.py
head -20 pyproject.toml
PYTHONIOENCODING=utf-8 python scripts/serve_web.py --host 0.0.0.0   # 预期：拒绝启动
```

三件要看的事：

1. **名字不撞车**。PyPI 上 `agentops` 已被占用（`GET /pypi/agentops/json` → 200），
   而 Python 顶层模块名是全局的——撞了之后报错会出现在别人的代码里。所以发行名 `agentops-harness`、
   导入名 `agentops_harness`，两个名字不同是有意的。
2. **录制默认脱敏**。`fixtures/cassettes/*.jsonl` 会进提交，里面是完整的请求与响应。
   `RecordingClient` 现在默认把**自由文本**换成 `[redacted N chars]` 并保留长度
   （`[redacted 0 chars]` 立刻告诉你「这一步模型什么都没说」），但**工具参数一个字不改**——
   回放要重放它们、判分要读它们。
3. **轨迹页只监听本机**。页面没有登录，展示的是整条 trace。非 loopback 的 host 直接 `SystemExit`，
   容器里要监听 `0.0.0.0` 必须显式 `--allow-public`，`docker-compose.yml` 的发布端口收成 `127.0.0.1:8848:8848`。

要讲的那句话：**默认值是一份被签署的声明**。「我们自己用没问题」不是理由——
默认值承诺的是「任何人这样用都没问题」。见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.19、2.20。

要主动交代的短板：这台机器没有网络，`pip wheel .` 跑不了，所以打包是用「读 `pyproject.toml` + import 检查」的
契约测试代替的，比真装一遍弱一档。

## 9. 在别人写的基准上跑一次（约 60 秒）

```bash
# 需要先把 UndoBench 装进同一个环境：pip install -e <undobench 仓库>
PYTHONIOENCODING=utf-8 python scripts/undobench_recovery.py --out runs/undobench
```

它跑 12 道 UndoBench TEST（全部是 `POST_MUTATION_PRE_ACK`：**写入已经落地，回执被丢掉**），四档消融各跑一遍：

| 变体 | CRSR | DER | 说明 |
| --- | --- | --- | --- |
| 读回 + 意图键 | 100.0% | 0.0% | 读回救回 8 题、意图键救回 2 题 |
| 只有读回 | 83.3% | 16.7% | 支付网关不暴露任何可读状态 |
| 只有意图键 | 50.0% | 41.7% | 远端只认出 3 次重放 |
| 都不用 | 25.0% | 66.7% | 正好等于它自带的 `naive` 基线 |

三件要看的事：

1. **基线是我自己量的，不是抄的**。README 上的 naive 是 83.54% / CRSR 46.72%，我这里量到 25%——
   口径不同（12 题单 seed、它内置的 scripted agent）。先跑一遍再引用，这一条比对比本身重要。
2. **「都不用」那一行必须逐位等于基线**，这是消融有效的证据：开关里没偷带机制。
3. **两个机制覆盖的题完全不重叠**。读回覆盖数据库 / Git / 云 / 存储 / 消息 / CRM / 工单；
   意图键只覆盖那 2 道支付题，因为 `PaymentGatewaySimulator.get_full_state()` 只返回 charges/refunds，
   而 `execute_wire_transfer` 一个字都不改它。

要讲的那句话：**一个守卫的有效范围，等于它读得到的范围**。
读回比版本号强，是因为它读的是真东西；但它只在对方愿意被读的时候有效。
见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.25 与 [ARCHITECTURE.md](ARCHITECTURE.md) §17。

要主动交代的短板：这套东西跑的是**恢复层**，没有跑确认门与决策事实守卫——
UndoBench 的任务里没有 operation_id、没有待确认提案、没有版本号。
说成「我们的机制在别人的基准上也赢了」是过度解读，准确的说法是「恢复层那一个部件跑通了」。

## 常见追问与回答

| 追问 | 回答要点 |
| --- | --- |
| 判分器的期望是谁定的？ | `expected` 手写在任务里；但每条都先过 `scripts/check_tasks.py`——不带模型重演一遍，证明目标可达、且被拒任务恰好被它声明的那条规则拦住 |
| 为什么不用 LangGraph？ | 我要对照的是**执行机制**本身（澄清/校验/恢复），框架会把这几件事藏在节点里；显式状态机让每一步都能写进 `steps` 表并被判分器读到 |
| 怎么保证组间公平？ | 五组共用同一套 `Store.apply_change` 校验与同一个 `operation_id` 守卫。一旦某组放宽保护，测的就是守护代码而不是策略 |
| 模型有随机性怎么办？ | 每题重复三次、报通过率；`2/3` 的题标出来按噪声处理。真实模型评测不进 CI，CI 只跑脚本与录制的回放 |
| 你怎么知道跑出来的数字是真的？ | 踩过一次坑：两条评测共用同一个 sqlite，`load_fixture(reset=True)` 互相清库，同一份 operation 记录先读成 committed、再读成查无此记录。现在每次运行一个独立库，见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.6 |
| 崩溃恢复是不是只是加了个 try/except？ | 不是：进程用 `os._exit(9)` 真死，确认记录和写入在同一事务里落库，重启后新进程只能靠数据库里的 `issued_operation` 判断「写没写成」，再用同一 id 重试或直接取回结果 |
| 那 D 组到底赢在哪？ | 赢在往返次数，不在正确率。A 组每次重启自己查 `check_operation`（6 题次 6 次），D 组 0 次，平均 llm 7.17 → 6.33。真实模型本来就会自查，所以正确率打平 |
| 换个模型不就行了？ | 换模型先要证明换的只有模型。第一轮 pro 反而比 flash 差 20 次，逐 trace 看是回复精确停在 1200 token 的输出上限上——推理模型把额度花在思考里，既没内容也没工具调用。放大预算重跑，差距消失，见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.13 |
| 这套东西只对 IT 工单有效吧？ | 系统里现在有两个业务：软件访问工单（7 条规则）与报销单（9 条规则，含发票必需、金额分级授权、只有财务能标记已付款）。同一个 `AgentRuntime`、同一个 `grader.py`（一行未改）跑通，11 道报销单题目可达性自检 11/11，见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.14 |
| 你这套东西是不是只能跑在你自己那个 sqlite 里？ | 不是，M2 之后引擎只要两个接口。`examples/booking/` 的世界是内存字典、账本是 JSON 文件，八个场景照样跑完，包括「提交成功但响应丢失」和「状态查询不可用」这两种同库事务表达不了的情况，见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.18 |
| 改名和脱敏是不是过虑了？ | 不是。`agentops` 在 PyPI 上已被占用，顶层模块名是全局的，撞了之后报错会出现在别人的代码里；录制文件是要提交的，默认不脱敏的话，第一次接真实业务就会变成一份躺在 git 历史里的泄漏日志。见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.19、2.20 |
| 你们在别人的基准上跑过吗？ | 跑过。UndoBench 12 题 TEST 上 CRSR 25%（= 它自带的 naive）→ 100%、DER 66.7% → 0，四档消融可复跑：读回救 8 题、意图键救另外 2 题。但它测的是恢复层，确认门与决策事实守卫一次都没执行，见 [RETROSPECTIVE.md](RETROSPECTIVE.md) 2.25 |
| 这跟「做个 RAG」有什么区别？ | RAG 只处理「读到什么」，这里处理「读到了之后敢不敢写、写坏了怎么收场」：幂等键、确认门、检查点、恢复、判分口径 |

## 收尾一句话

> 这个项目不是「让 Agent 能做成一件事」，而是「能说清它在什么条件下会坏、坏了之后能不能自己收场，
> 并且把这个判断变成一条命令、一份可比较的数字」。