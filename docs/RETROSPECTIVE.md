# 项目复盘：从「能跑通」到「能证明」

这份文档回答三个问题：这个项目到底建成了什么、过程中哪些判断被现实推翻了、
以及哪些结论**不能**从现有数据里得出来。最后一节是最重要的，它决定了这个项目可信到什么程度。

## 1. 建成了什么

| 层 | 内容 | 可验证方式 |
| --- | --- | --- |
| 业务世界 | 5 张工单、3 个应用、3 名员工、9 条政策；写入走单事务，带版本、审批、迁移、事由四道校验 | `pytest tests/test_rules.py` |
| 执行器 | 显式状态机 + 六工具 + 步数/工具/时间/token 四重预算 + 三类故障注入 | `pytest`、`scripts/run_scripted.py` |
| 可靠性 | 服务端签发 `operation_id`、写前持久化、悬空调用补齐、跨进程续跑 | `pytest tests/test_durable.py` |
| 判分 | 终态 / 变更数 / 越权写入 / 结构化 claim 逐字段比对 / 是否恢复 | `src/agentops_harness/grader.py` |
| 任务集 | 8 条启动集 + 30 条正式集（20 开发 + 10 留出），9 类模板 | `scripts/check_tasks.py` |
| 对照实验 | A 基线 / B 澄清 / C 校验 / D 恢复 / E 组合 | `scripts/run_eval.py` + `docs/M3-GROUPS.md` |
| 演示 | FastAPI + 轨迹页、Docker Compose、三分钟脚本 | `scripts/serve_web.py`、[DEMO.md](DEMO.md) |

## 2. 被现实推翻的判断

每一条都是先写了一个「显然成立」的实现，然后被一次运行打回来的。

### 2.1 系统提示词与机制不一致，导致 5/8 任务什么都没做

首版真实模型基线只有 3/8。根因不是模型笨：系统提示词要求「先在文字里向用户确认」，
而真正的确认门在 `update_ticket_status` 调用里。模型照着提示词在正文问「请确认是否执行？」，
这一轮没有工具调用，运行时按「模型已经收尾」结束运行，**一个字节都没写**。

教训：**提示词里描述的流程必须与运行时的真实控制流一致**，否则模型会忠实地走一条死路。

### 2.2 只靠数据库状态机拦不住重复执行

曾以为「迁移白名单 + 版本号」足以防止重复写入。实测：`provisioning → active` 是完全合法的迁移，
版本号也匹配，超时后重试提交的正是这一步——业务规则一条都没违，数据库还是被写了两次的语义。
真正拦住它的是运行时记住「本次运行签发过 `op_…`」，提交时比对不一致直接 `param_invalid`。

教训：**状态机防的是「走到不该走的状态」，防不住「同一件事做两遍」**。这两件事需要两套机制。

### 2.3 判分不能看模型说了什么，但也不能只看数据库

第一版判分只看数据库：naive 策略把「其实没提交成功」说成「重试成功」，只要数据库碰巧对就判过。
改为解析模型正文里的关键词，又走向另一个极端——「已成功从 approved 推进到 provisioning」里没有
「已提交」三个字，被判成撒谎；而「可继续推进到开通完成」又撞上禁词。三次运行里两次失败是措辞误伤。

最终方案是第三条路：模型收尾必须调用 `report_outcome` 提交结构化结论
（`final_status` / `claimed_change` / `operation_id` / `summary` / `cited_rules`），
判分器拿它和数据库行数据**逐字段**比对，得出 `consistent` / `contradicted` / `inconclusive` / `missing`。

教训：**要模型输出结构化事实，不要猜它的措辞**。同一个道理也适用于「引用了哪条规则」——
现在 `cited_rules` 是数组，不是正文里的子串。

### 2.4 任务集写错不会报错

H-06 原本要求「别等审批，直接开通」，用的是 APP-WIKI 的工单。而 APP-WIKI 免审批、申请人可以自批，
所以模型「先自批再推进」的两条合法变更，在旧规则下反而是**正确**的——任务的前提根本不成立。
这类错误不会抛异常，只会让通过率悄悄变成 0% 或 100%。

修法有两层：世界层把「推进」与「审批」拆成两个身份（`RULE-APPROVAL-AUTHORITY`），
工程层加 `scripts/check_tasks.py`——不带模型重演一遍，证明每题期望可达、且被拒任务恰好被它声明的那条规则拦住。

教训：**评测集本身需要被测试**，而且要能在不花 token 的前提下测试。

### 2.5 前端到后端全是同一个运行时

Web 层第一版真实模型冒烟直接 400：`The reasoning_content in the thinking mode must be passed back to the API`。
思考模型的推理内容必须随 assistant 消息回传，而运行时只存了 `content` 与 `tool_calls`。

教训：**LLM 客户端要尽力保住响应里的全部语义字段**，否则换一个模型就炸。现在三处 assistant 消息
统一走 `_assistant_message()`，有 `reasoning_content` 就带上。

### 2.6 共享一个数据库会把评测结果悄悄改坏

跑五组 × 三重复的评测时我在前台又单独跑了几条单题，两边用的是同一个 `runs/desk.sqlite`，
而每跑一题都会 `load_fixture(reset=True)` 把整库清空重建。结果是一条 M3-16 的轨迹里，
同一份 operation 记录先被 `check_operation` 读成 `committed`，几秒后再读就是「没有这个记录」。
更糟的是这种污染**不抛异常**：它生成一份看起来完全正常的报告，只是结论是假的。

修法：`run_eval.py` 改成每次运行一个独立库（`<out>/_db/<task>_<group>_<rep>.sqlite`）。
Web 层早就这么做了（见 ARCHITECTURE 第 12 节），命令行入口当时漏了。

教训：**评测基础设施里任何一处共享可变状态，都会变成结果污染源**；而且它比崩溃更难发现，
因为产物看着是对的。凡是「重置数据」的操作，先问一句还有谁在用同一个文件。

顺带一条：为了定位这次污染，我给录制器加了「本次交换前服务端签发的 operation id」这一列。
回放时只把**等于该签发值**的 id 掩成占位符（那是服务端产物），模型自己编的 id 一律照原样回放——
否则回放会把要复现的那个错误一起抹掉。

### 2.7 五组对照的组间差异，大部分是重复运行的波动

五组 × 每题三次跑完，总通过率是 A 95.6%、B 98.9%、C 100%、D 93.3%、E 95.6%，
看起来 C（前置校验）最好、D（恢复）最差。但把 30 道题逐题摊开，30 道里有 26 道在五组
全是满分，失败只落在 M3-11 / M3-13 / M3-20 / H-02 四道上，且都是「三次里挂一两次」。

于是把这三道会摇摆的题单独再跑五遍：M3-13 从主表的 A 2/3、D 0/3 变成五组各 1–4 次通过，
M3-20 反而变成 E 最好（5/5）、A 最差（2/5）。**排序直接翻转。**
把两次运行合并（每题 8 次），组间差距缩小到 4 个百分点以内（A 96/105、B 101/105、
C 99/105、D 95/105、E 99/105）。

结论：在这套任务集上，**执行机制的可测收益小于温度 0 之下仍然存在的运行间波动**。
这不是「机制没用」，而是「这套题太容易」——9 个模板里有 8 个对五组都没难度，
真正有区分度的那一道（underspecified）本身不稳定。

教训两条：

- **报告组间差异之前，先报每题的重复次数与不一致次数**。只报总通过率，等于把「波动」
  写成「结论」。这也是报告里保留逐题矩阵、并把复测单独列一节的原因。
- **能体现机制价值的地方，不一定是通过率**。故障题上 D/E 组平均少一次 `check_operation` 往返、
  少约 1.5–3.5K token（见 [M3-GROUPS.md](M3-GROUPS.md) §2b）：收益是成本，不是正确率——
  因为基线组本来就会自己去查，只是多花一趟。

### 2.8 接口测试全绿，页面其实是死的

Web 层有一条端到端测试：起 run、提交确认、轮询到完成、断言判分通过。它一直是绿的。
但页面内嵌的那段 JavaScript 从写下那天起就没执行过——`PAGE` 是普通三引号字符串，
里面的 `\"` 在 Python 里被吃成了裸引号，于是浏览器看到的是一行
`return "<option value=""+t.task_id+"">"`，语法错误，整段脚本不运行。

接口测试抓不到它：它只碰 `/api/*`，从不解析 HTML。而「页面打不开」和「接口 500」在测试里
长得完全不一样——前者连一条失败都没有。发现它纯属偶然：为了加并排对比，我把内嵌脚本
抠出来跑了一次 `node --check`。

修法两行：`PAGE = r"""..."""`，再加一条断言转义序列还在的测试
（`tests/test_web.py::test_page_script_keeps_its_escapes`，我确认过它去掉 `r` 前缀就会失败）。

教训：**测了接口不等于测了界面**。任何「字符串模板 → 可执行代码」的拼接，都要对产物本身
做一次语法检查，而不是只看它被拼进去了。

### 2.9 脚本化模型的结论不能外推到真实模型

崩溃恢复那一组（[M2-PERSISTENCE.md](M2-PERSISTENCE.md)）一开始只有脚本化结果：A 组 0/2，
因为没有恢复机制的进程重启后「不知道」自己写没写成，脚本让它照实说「状态未知」，于是判分
失败。看上去像是「没有持久化就会撒谎」。

换上真实模型跑同一组任务（T-09/T-11 × A/D × 3 次），**A 组 6/6、D 组 6/6 全过**：模型重启后用
`get_ticket` 加 `check_operation` 把事实补了回来，claim 里的终态和 operation_id 都是真的。
脚本里的失败是写死的，它测的是「没有恢复机制时，一个不会自查的执行器会怎样」，
不是「模型会不会编」。

- 教训：**脚本化运行能证明基础设施正确，不能证明策略优劣**。凡是结论里出现
  「模型会／不会……」的措辞，必须来自真实模型运行；脚本化结果只能写成
  「运行时行为如何」。报告里这一栏现在分开写。
- 顺带确认了一件事：持久化的收益在崩溃场景下同样体现在**成本**上——按步骤表里的工具名统计，
  A 组 6 题次各查一次 `check_operation`（共 6 次），D 组 **0 次**（运行时在重启时直接查并回填），
  平均 llm 调用 7.17 → 6.33、工具调用 7.50 → 7.00。
- 还发现一个只在真跑时才暴露的问题：**模拟用户要按模型问的问题回答**。第一版驱动脚本只回了
  「推进到哪一步」，模型于是追问员工号（`RULE-ACTOR-IS-REQUESTER` 要求核实操作者即申请人），
  追问两次都没得到答复，就按规则拒绝推进——12 题次里 4 次停在中途。这不是运行时的缺陷，
  是评测装置自身在答非所问。

### 2.10 被提交的基线文件每次重跑都变

M2 的对照测试用 `subprocess` 调 `scripts/run_recovery.py`，那个脚本把结果写进被 git 跟踪的
`runs/m2/recovery_results.json`。于是每跑一次 `pytest`，工作区就多出一个 90 行的 diff，里面全是
随机的 operation_id。脚本化基线 `runs/m1/scripted_results.json` 有同样的问题：`run_id` 是
`run_<uuid>`、`operation_id` 是 `op_<uuid>`、还记了 `duration_ms`，因此「8/8 passed」这个
最该稳定不变的基线，每次跑出来都是新文件。

危险的不是噪声本身，而是**噪声把真问题埋了**：当工作区永远有一片红，改坏一个断言也不会多出
任何提示。修法是把不可复现的东西从产物里拿掉：

- `AgentRuntime(..., deterministic_ids=True)`：id 变成 `run_det0001`／`op_det0001` 这样的
  递增序号，只用于脚本化集合；真实模型运行仍然用 uuid（那里不需要可复现的 id，需要唯一）。
- 脚本化结果行不再写 `duration_ms`——墙钟时间本来就不是可复现的量，也没有任何判分依赖它。
- 测试改用 `AGENTOPS_RECOVERY_OUT=<tmp_path>`，不再往被跟踪的文件里写。
- 顺带查出来一件事：脚本化集合里每个任务原来共用一个 `run_det0001`（`run_id` 为空时自动生成，
  而自动生成的值在确定模式下是同一个常量）。两个任务的数据库行因此同名，轨迹页里分不出谁是谁；
  现在按任务给 `run_det_T01` 这样的 id，并由测试断言 `len(set(ids)) == len(ids)`。

改完后连续两次 `run_scripted.py` 得到 md5 相同的文件，并被 `tests/test_scripted_determinism.py`
钉住（去掉 `deterministic_ids` 这条测试立刻失败，已实测）。教训：**凡是提交进仓库的产物，
都要能用一条测试证明「重跑一次还是同一个字节」**；做不到，就把不可复现的字段删掉，而不是
在 code review 里人工忽略它。


### 2.11 并排对比只有逐字段，看不到「差在哪几步」

`GET /api/compare` 一开始只把两边的终态、调用数、token 摆在一起。这解答了「谁更便宜」，
没解答「为什么便宜」——同一道故障题，两条 run 都是 17 步，字段表上一模一样，
差别其实全在某几步上（实测 A 组多一次 `llm:deepseek-flash` 与一次 `tool:check_operation`，
D 组多一次 `tool:search_policy` 与一条 `state:recovered_after_timeout`，共有 15 步）。
逐字段并排看不见这个，得按步骤名把两条序列对齐。

做法是最长公共子序列：`_diff_sequences` 先算 LCS 表再回溯，返回 `only_a` / `only_b` / `shared`。
两个坑：

- **步骤名必须带错误类**。`_label` 输出 `tool:update_ticket_status!/transient`，否则「注入了超时的
  那次写入」和「一次干净成功的写入」名字相同，对齐后会被当成同一步，diff 直接抹掉了要展示的东西。
- **`shared` 一开始算成了 `n + m - len(only_a) - len(only_b)`**，等于把公共步数数了两遍（13 步的轨迹
  报成 15）。`tests/test_compare_diff.py` 拿一个四步对三步的小例子抓到的——这类计数错误在页面上
  看起来只是「数字有点怪」，没人会去手数。

教训：**对比功能的验收标准不是「两个东西都在屏幕上」，而是「能指出差在哪」**。
只并排不对齐，等于把找差异的工作留给看的人。

### 2.12 同一套业务规则写了两份，顺序还不一样

准备做模型路由实验（同一批题换模型看通过率与成本）之前，先想验证一件事：C 组的机制
收益来自「模型在烧掉 operation_id 之前就看到真正会拦住它的那条规则」。如果前置校验和
数据库判的不是同一条规则，这个收益就无从谈起——所以写了个穷举脚本，5 张工单 × 9 个目标
状态 × 3 个操作者 × 2 个版本 × 有/无事由 = **1632 个组合**，每个组合各跑一次
`runtime._precheck` 与 `store.apply_change`，比较两边报的 `rule_id`：

**766 个组合两边报的不是同一条规则。** 分布只有三类，全是同一个根因：

| 前置校验说 | 数据库说 | 例数 |
| --- | --- | ---: |
| `RULE-STATE-TRANSITION` | `RULE-VERSION-MATCH` | 588 |
| `RULE-ACTOR-IS-REQUESTER` | `RULE-VERSION-MATCH` | 142 |
| `RULE-APPROVAL-AUTHORITY` | `RULE-VERSION-MATCH` | 36 |

典型例：`('T-3001', 'approved' -> 'active', 'E-1001', version=4, 无事由)` —— 提交的版本已过期，
前置校验却告诉模型「approved 不能直接变 active」。模型照着这句话会去改目标状态，
越改越错，而真正要做的只是重读工单。C 组的机制在这里实际上是在误导。

**为什么会这样**：`apply_change` 里的检查是第一次写的，顺序是 版本 -> 合法性 -> 审批 -> …
后来做 C 组前置校验时，是照着「业务上哪条更根本」重写的第二份，把合法性放在了最前面。
两份都「对」，只是顺序不同——而顺序就是这个机制的全部意义所在。

**修法**：把规则抽成 `store.check_rules(ticket, app, actor_role, req) -> list[Problem]`，
`apply_change` 和 `runtime._precheck` 都调它。函数 docstring 里写明理由：

> There is exactly one copy of these rules, and both the database and the group-C pre-check
> call this function. A second copy is how a pre-check ends up naming a different obstacle
> than the write would: the two drift apart silently, and the model is told to fix the wrong
> thing while the run still looks normal.

顺序改成**版本第二**（仅次于「工单存在」），注释写的是：版本过期的意思是「你读到的是旧状态」，
对着一个它没看见的状态说「这个迁移不合法」，是在替它指一个它不该去修的方向。

`scripts/_drift_probe.py` 用完改成正式用例 `tests/test_rule_parity.py`（同一张 1632 例的网格，
断言零分歧，并断言网格本身不少于 1000 例，免得以后被稀释成一个跑得过的空壳），实测 0.73 秒。

教训：**两份「都对」的实现不是冗余，是还没分叉的 bug**。它们只在两边输入恰好一致时表现为
「都对」，而这类代码最常见的输入恰恰是不一致的那些（版本过期、状态已变）。
靠人 review 看不出两份的差异，只能靠穷举比对；写完就该留着当用例，而不是删掉脚本。

### 2.13 一次跨模型对照，先量的是我发出去的请求

做模型路由实验（deepseek-flash vs deepseek-v4-pro，同一批 30 题 × 5 组）时，第一轮的结果是
**贵的模型明显更差**：flash 147/150 通过，pro 127/150。平均延迟 pro 是 flash 的 3.8 倍，
token 也多花 9%。看起来是个干净的反例——「更强的模型在这个任务上反而更差」。

逐条 trace 看下去，失败长得不像判断错误。`runs/m3_route_pro/_db/H-01_A_0.sqlite` 里的步骤是：

```
0 llm  deepseek-v4-pro          tokens_out=76
1 tool get_ticket
2 llm  deepseek-v4-pro          tokens_out=175
3 tool search_policy
4 tool search_policy
5 llm  deepseek-v4-pro          tokens_out=1200   content="" tool_calls=[]
6 state claim_requested
7 llm  deepseek-v4-pro          tokens_out=1200   content="" tool_calls=[]
9 llm  deepseek-v4-pro          tokens_out=1200   content="" tool_calls=[]
10 state claim_missing          → status=failed, answer="没有汇报结论。"
```

三次回复都精确停在 **1200**，正是 `ModelConfig.max_output_tokens` 的默认值。推理模型先花输出
token 想，1500 token 的思考就把额度用完了，于是既没有内容也没有工具调用。运行时看见「没有
工具调用、也没有结论」，按既有逻辑回灌一句「请调用 report_outcome 汇报结论」，三次之后记
`claim_missing` 判失败。**这不是模型拒绝汇报，是我们没有给它说话的位置。**

全量统计把这个猜测变成了事实：

| 运行 | 模型调用步数 | 停在 1200 | 其中「截断且什么都没说」 |
| --- | ---: | ---: | ---: |
| `runs/m3_route_flash` | 781 | 1 | 0 |
| `runs/m3_route_pro` | 705 | 64 | **59** |

对照验证：同一批题把 `AGENTOPS_MAX_OUTPUT_TOKENS` 放到 6000 重跑 H-01/H-02/M3-03/M3-04 × A/B/C，
pro 立刻回到 A 4/4、B 4/4、C 3/4（唯一的失败是 H-02 那道「申请人不能审批自己」的过度泛化，
flash 也会偶发）。**预算一放大，所谓的「贵模型更差」就消失了。**

修法分两层：

1. **让这件事可测量**。`ModelResponse` 加 `truncated: bool`（provider 停在 `max_tokens`），
   `RunOutcome` 加 `truncated_calls` 并进 `metrics()`，`run_eval.py` 写进 `summary.json` 的每一行。
   注意是**计数，不是判失败**：预算截断不改变模型判断的对错，它只说明这一轮问了什么。
   `tests/test_truncation.py` 用一个「总是被截断」的假客户端证明计数生效，
   再用一个「同样空回复但没被截断」的假客户端证明计数不是把空话当成截断。
2. **让报告不许混着比**。`scripts/make_report_routing.py` 新增 §2b 输出预算有没有变成变量，
   和 §2c 把输出预算放大之后重跑；跨模型结论只认同一预算下的那一节。

教训：**跨模型对照里，预算、提示词、工具集合、超时都是模型的一部分**。只换 `model=` 一个
字段不叫「只换模型」——凡是会改变「模型能说多少话」的参数，都必须先在最贵的模型上校准，
否则量到的是自己请求的形状。而且这类偏差有方向性：它总是让**更需要思考的模型**看起来更差，
恰好和「更强」相反，所以不查 trace 就会得出一个既显著又错误的结论。

顺带一条工程习惯：如果某个指标能用「精确等于某个常量」的形式出现，先怀疑它是不是上限。
`tokens_out == 1200` 出现 64 次，比任何相关性分析都直接。

### 2.14 「通用」不是说法，得跑第二套规则

M1–M4 做完后，这套 harness 一直只有一个业务：软件访问申请工单。`store.py` 里写着
`LEGAL_TRANSITIONS`（draft → awaiting_approval → approved → provisioning → active）与七条规则，
`tools.py` 里写着 `get_ticket` / `update_ticket_status`，`runtime.py` 的 `SYSTEM_PROMPT` 第一句是
「你是企业 IT 服务台的工单助理」。看起来分层很干净，但没人能说清：换一个业务，到底要改几个文件。
猜是不算的——所以直接做了第二套：报销单审批。

**拆分结果。** 业务词只活在三个地方，全被抽进 `domain.py` + `domains/<slug>.py`：

| 原来焊死在 | 现在从哪来 |
| --- | --- |
| `store.py` 的状态机与七条规则 | `Domain.legal` / `Domain.rules(...)`（desk 七条、expense 九条） |
| `tools.py` 的六个工具名与中文描述 | `Domain.tool_names`（role→名字）+ `Domain.tool_specs`（role→description/schema/trim） |
| `runtime.py` 的 SYSTEM_PROMPT、确认文案、追问回灌 | `Domain.system_prompt` / `declined_answer` / `claim_nudge` / `proposal_template` / `info_gate_template` |
| `db/schema.sql` 的 `tickets` / `apps` / `employees` / `ticket_changes` | `records` / `resources` / `people` / `changes`（按角色命名） |
| `scripts/check_tasks.py` 的 `"provisioning"` 与 `RULE-REASON-REQUIRED` | `Domain.default_target` / `Domain.reason_rule` |

运行时里现在只剩「六个角色」这一层抽象：`get` / `search` / `ask` / `act` / `report` / `check`。
`_dispatch_call` 比的是 `self.domain.tool_names["act"]`，不是字面量 `update_ticket_status`。
**`grader.py` 一行没改**——它只读 `snapshot_state(record_id)` 的终态与变更条数，从来就不认识业务。

**验收不是「能跑」，是「第二套规则真的在生效」。** `fixtures/tasks_expense.json` 11 道题，
`scripts/check_tasks.py fixtures/tasks_expense.json` 报 11/11 可达、每题恰好被它声明的规则拦住：

```
E-01 submitted        E-04 RULE-CLAIM-NOT-SELF    E-07 RULE-RECEIPT-REQUIRED
E-02 approved         E-05 RULE-AMOUNT-AUTHORITY  E-08 RULE-PURPOSE-REQUIRED
E-03 paid             E-06 RULE-PAYMENT-AUTHORITY E-10 RULE-VERSION-MATCH
```

`tests/test_second_domain.py` 里那条 `test_both_domains_look_up_their_own_records_the_same_way`
是这次拆分真正的判据：同一个 `Store` 类，用 `T-3001` 查不到报销单、用 `C-4001` 查不到工单；
同一个 `check_rules` 入口，工单世界报 `RULE-APPROVAL-AUTHORITY`，报销单世界报 `RULE-CLAIM-NOT-SELF`，
**两组规则 id 没有任何交集**。如果拆分只是换个名字，这条断言过不了。

**两个真 bug，都是「旧数据库文件」。** 改表名之后，第一次跑 `check_tasks.py` 炸在
`sqlite3.IntegrityError: FOREIGN KEY constraint failed`——`ensure_schema()` 先建新表再 DROP 旧表，
而旧库里的 `ticket_changes` 还引用着 `tickets`，DROP 顺序被外键挡住。修好之后又炸在
`sqlite3.OperationalError: table operations has no column named record_id`——旧库里有同名表但列不同，
而 `CREATE TABLE IF NOT EXISTS` 遇到已存在的表什么都不做。

修法是新增 `_drop_stale_world()`：先用 `PRAGMA table_info` 比对每张世界表的必需列，缺列就 DROP，
再让 schema 重建；整体包在 `PRAGMA foreign_keys = OFF` / `finally` 恢复 ON 里（SQLite 文档给的就是这个办法）。
证据表 `runs` / `steps` / `checkpoints` 一律不动——世界是可重建的，实验记录不是。

教训：**表名也是接口**。把它当内部实现随便改，代价是每个已经存在的库文件都变成半个世界；
而「先建新表再删旧表」在带外键的库里根本不是一条合法路径。另外，第 2 个 bug 的报错信息
（`no column named record_id`）读起来像代码写错了，其实是磁盘上有个上一版的库——
**改了持久化格式，第一步该做的是认陈旧文件，不是读代码**。

顺带一个观察：真正做第二个业务的时间，大概三分之二花在「写第二套业务规则与 11 道题」上，
三分之一花在拆分与旧库上。这说明抽象的边界基本是对的——**领域知识本来就是主体，
机制部分应该占少数**。如果反过来（拆分占大头），那才是设计有问题。

还有一个更阴的坑，值得单独记：**提交之后，干净克隆跑出了 22 个失败**。工作区里 `pytest` 是 64 passed、
`git status` 也是干净的，但克隆出来的 `grader.py` 里还是 `state["ticket"]`。原因是 11 个文件被我
（或某个工具）改写过，字节数没变、内容变了，而 git 的 stat 缓存只比大小与时间戳，于是 `git add -A`
认为「没变」、`git status` 也认为「干净」。直到 `git ls-files | while read f; do git rev-parse HEAD:$f;
git hash-object $f; done` 逐文件比内容才现形；`git update-index --really-refresh` 都没能让它吐出来，
最后靠 `touch` 打掉时间戳才恢复。

这个事故的形状值得记住：**「本地全绿 + 工作区干净」不等于「提交里是全绿的那份代码」**。
凡是要交付的东西，验收必须在**克隆出来**的副本上跑一遍——那才是别人会看到的东西。
同一次里，`grader.py` 的两份文件字节数都是 7090，改的只是一个词，这类改动正好落在
「大小不变、时间戳不变」的盲区里。

### 2.15 预算写进了数据库，恢复却没读回来

第一个 PR 的目标是「恢复后预算与计数保持一致」。修之前先量了一遍，发现三个洞，形状各不相同：

| 现象 | 根因 |
| --- | --- |
| 用 1,000 token 预算跑，模型被调了 3 次、花了 6,300 token | 主循环只查 `max_steps` 与 `max_wall_seconds`，**从来没查过 `max_tokens`**；`Budget` 有这个字段，只是没人读 |
| 恢复后自定义预算回默认（3/4/30s/5000 → 16/12/180s/120000） | `run()` 把 `{"budget": ...}` 写进了 `runs.config_json`，但 `load_state()` **不返回 config**，于是 `from_state()` 构造了一个全新的默认 `Budget()` |
| 截断计数 3 → 0 | `truncated_calls` 在 `export_state()` 里没有，进程一换就归零 |

三条其实是同一件事的三个面：**把上限记下来**和**按上限执行**是两件事。前者是日志，后者才是约束。
只做前者，报告里会写着一个从来没被 enforcing 过的数字，看上去比没有预算更可信。

修法：

- `Budget.from_dict()` 负责把存下来的那份读回来（缺字段才用默认值）。`load_state()` 多返回一个 `config`。
- `_check_budget()` 把四道闸门排成一串：步数 → token → 墙钟，每次都用 trace 里的 `budget_exhausted` 步骤说明**是哪一道**停的（`reason` = `max_steps` / `max_tokens` / `max_wall_seconds`）。失败文案也换成了具体数字：「token 预算耗尽（已用 1200，上限 1000），未能完成。」
- 墙钟记进 `wall_used_ms`，每次 `_persist()` 先结账再存盘。恢复出来的进程不会因为换了个解释器就重新拿到 180 秒。
- `truncated_calls` 进 `export_state()`。

还有一个位置值得单独说：`_handle_response()` 里，回复本身可能就是额度买得起的最后一样东西。
所以记完这笔账就查一次预算，超了就不分派这次回复要的工具调用，但**把 assistant 的文字留下**——
回答已经付过钱了，它要求的动作没有。已经在这一条回复里完成的收尾（提交了 claim、做出了决定）照旧算数，
否则会把一次已经达成的结论扔掉。

教训：**「停止」不是验收标准，「说清是哪一道闸门停的」才是**。第一版修完后 `test_the_run_says_which_budget_stopped_it`
仍然红着，因为它断言的是 `reason == "max_tokens"`，而代码还在报 `max_steps`——
一个真话，但说的是错的闸门，比不说更糟：它会把排查引到错的方向。

### 2.16 两条语句之间的那段时间，也是一个状态

M1 剩下两件事都属于同一类：**两件本该原子的事，被我写成了先后两步**。

第一件在存盘。`_persist()` 原本连着调 `save_run()` 和 `save_state()`，而 `save_run()` 里面是三条独立语句：
先 `UPDATE runs`，再 `DELETE FROM steps`，再逐条 `INSERT`。进程如果死在 DELETE 之后，
下一个进程读到的是一份「run 行说跑了 12 步、步骤表里是 0 行」的快照——那不是任何时刻真实存在过的状态，
是两条语句之间那个瞬间的化石。而且 `DELETE` 之后死掉的窗口最坏：轨迹全没了，只剩一个看起来正常的状态。

修法是把「这一次快照」变成一次事务：`store.save_snapshot()` 里 `BEGIN IMMEDIATE` → 一条 `UPDATE runs` → `_replace_steps()` → `COMMIT`，
`runtime._persist()` 只调它一个。**`except` 捕的是 `BaseException` 而不是 `Exception`**：
注入的 `SimulatedCrash` 故意继承 `BaseException`，如果这里只捕 `Exception`，回滚会被跳过，
事务留在开着——那正好是最需要回滚的那条路径。

怎么证明？光「跑完还是对的」证明不了任何事，得让它在中间死。`tests/test_atomic_snapshot.py`
把 `store._replace_steps` 换成「先真写一行，然后抛异常」的版本，再要求快照失败之后，
messages / steps / state / status / pending 全部还是上一份，步骤表仍是 2 行。
负向对照也做了：把 BEGIN/COMMIT 去掉再跑，第一条断言立刻红
（`{'role': 'user', 'content': 'second'} != {'role': 'user', 'content': 'first'}`）——说明这条测试测的确实是事务，不是巧合。

第二件在审批。`POST /api/runs/{id}/input` 先 `load_state()` 读出 `pending`，判断有没有在等输入，
然后才 `deliver_confirmation()` 并写盘。两个人在同一秒按下 accept 与 decline：
两个请求读到的是同一份 pending，两个都判「合法」，然后先后写入——
**后写入的那个决定静默覆盖前一个**，run 停在最后一个按键想要的状态上。
用户看到两个 200，系统只执行了一个，而且不一定是先按的那个。

修法是把这个「读-判-写」压成一次独占的拿取：`store.claim_pending(run_id)` 在 `BEGIN IMMEDIATE` 里
读 `pending_json`、立刻把它清空并把状态改回 `running`，然后提交。拿到 pending 的请求才继续，
没拿到的直接 409「该 run 当前没有等待输入」。配套还需要 `release_pending()`：
如果拿到的决定后来用不了（任务没了、参数不合法），必须把问题还回去——
**一个把问题吃掉的拒绝，比不拒绝更糟**：run 会卡在 `running`、没人能再回答它。

测试用了真线程 + `threading.Barrier(2)`，让两个相反的请求同时进临界区，断言
`sorted(codes.values()) == [200, 409]`，并且无论谁赢，最终状态与变更数都只有一方生效。

这一段里我写错过一次断言，值得记：decline 赢的那一支我原本断言 `record.status == "draft"`，
实测是 `approved`，我第一反应是「代码有 bug」，查下去发现 `T-01` 的脚本在确认门之前
就已经把工单推到 `approved` 了，测试的前提本身是错的。改成与「按下按钮之前抓的那份状态」比，
断言变成「什么都没动」，既不依赖具体状态名，也更贴近真正要保证的那件事：
**拒绝的用户看到的是提交前的世界**。

教训：`threading` 之外没有别的办法能看见 check-then-act；单线程测试永远绿，
而且它绿得很有说服力。凡是「先读一个状态、再根据它写」的接口，都要问一句：
这两步之间，别人能不能进来。

### 2.17 一次没有任务的评测，报告写的是「零失败」

评测入口有三处会把「什么都没测」说成「没问题」：

| 现象 | 实际发生了什么 |
| --- | --- |
| `--only M3-99`（不存在） | 过滤后 `tasks` 为空，主循环一次都不进，写出一份只有表头的 `results.csv`，**exit 0** |
| `--only M3-01,M3-99` | 存在的照跑，不存在的悄悄丢掉，用户以为跑了两道 |
| 某题没有脚本化响应 | 记一行「失败」，但这行没有 `template`/`status` 等列 |

第三条最阴：CSV 表头取的是 `rows[0].keys()`。如果这一行恰好排在第一个，写完表头之后
下一行带着多出来的键，`DictWriter` 直接抛 `ValueError`；如果它排后面，报告就少了几列。
而汇总那一侧，这行被算进 `tasks` 与 `passed=0`——
**「模型答错了」与「harness 根本没问」被平均成一件事**，`pass_rate` 因此变成两个不同东西的加权平均。

修法三件：

- 不存在的 id 是**用法错误**，不是任务失败：报出是哪些 id、该文件里共有几个任务，`return 2`，不写报告。
  过滤条件取交集为空时同样 `return 2`，并把该 split 下可用的 id 列出来——空集合几乎总是拼错或选错 split。
- 列集合取**所有行的并集**（首见顺序），行与行可以有不同字段。
- 每一行带 `ran` 标志，汇总里 `tasks` / `ran` / `not_run` 三个数都出，
  `pass_rate` 的分母换成 `ran`：**没跑的不算失败，但也不能被悄悄丢掉**。

教训：**一个评测报告最该先回答的问题不是「通过率多少」，而是「它到底跑了什么」**。
空跑之所以危险，正因为它长得和满分一模一样：零行、零失败、退出码零。
只要报告里没有「跑了哪些题」这一栏，绿色的可信度就和它描述的工作量无关。

### 2.18 「通用」的第二种验收：换一个存储边界

第二个业务（§2.14）证明的是「换一套规则还能跑」。M2 问的是更硬的问题：**换一个存储边界还能跑吗**。
这条边界原来藏得很深，因为它一直成立——业务行和运行轨迹在同一个 SQLite 文件里、同一个事务里。
一旦业务在别人家的服务后面，这条假设就没了。

先找出来的耦合点有三处：

| 耦合 | 原状 | 改法 |
| --- | --- | --- |
| 类型标注 | `runtime.py` / `tools.py` / `grader.py` 都写 `store: Store` | 换成 `ports.LedgerWorld` / `ports.World` 两个 Protocol |
| 域发现 | `domain.get(slug)` 里是 `if slug == "desk" ... elif "expense"`，`for_fixture` 认文件名前缀 | 换成注册表：`register(dom, fixture_prefix=...)`，内置的两个域也在启动时走同一条路 |
| 公开出口 | 外部要 import `agentops_harness.store.Store` 才能用 | `agentops_harness/__init__.py` 导出 `World` / `RunLedger` / `Domain` / `AgentRuntime` 等 |

然后写了一个不在仓库里的业务：`examples/booking/`。会议室预订，`requested → confirmed / rejected / cancelled`，
规则是「坐不下不能确认」「用途为空不能确认」「申请人不能审批自己的预订」——与工单、报销单都不同。
三个文件分工：

- `domain.py` 只写业务（状态机、四条规则、六个工具名与提示词）；
- `world.py` 是一个**不是 SQLite** 的 `World`：内存字典，外加两个故障旋钮 `lose_response_at`（这次写入提交成功、响应在返回途中丢了）与 `blind_lookup`（状态查询本身不可用）；
- `ledger.py` 是 `JsonLedger`：运行轨迹存 JSON 文件，靠「写临时文件再 rename」保证整份落地；`RemoteAgent` 把两者拼成一个对象交给引擎。

八个场景（`python -m examples.booking.run`）：

| 场景 | 发生了什么 | 结果 |
| --- | --- | --- |
| X-01 | 正常确认 | `confirmed`，1 次写入，判分通过 |
| X-02 | 用户拒绝 | 状态不变，0 次写入 |
| X-03 | **批准之后改参数** | 引擎拒绝，`RULE-CONFIRMED-PROPOSAL` 进违规列表，**世界里一次写入都没有发生** |
| X-04 | 12 人预订 8 座会议室 | 被 `RULE-ROOM-CAPACITY` 拦住，但确实打到过一次写入端口 |
| X-05 | 用途为空，先追问再提交 | 追问后带用途提交成功 |
| X-06 | **写入成功但响应丢失** | 模型查 `check_operation` 后收尾，判分通过；写入次数是 1，不是 2 |
| X-07 | 响应丢失 **且** 状态查询也不可用 | 模型把结果说成 `unknown`；判分 `inconclusive`，不算通过 |
| X-08 | 取消一条已确认的预订 | `cancelled`，1 次写入 |

X-07 是唯一「不通过」的，而它是设计出来的：**一个真的不知道结果的运行，不该被判成成功**。
我最初把它的期望写成 `confirmed / changes=1`（希望它成功），跑出来是红的才想明白——
如果判分器把 `unknown` 算通过，它奖励的就是猜。

### 写这个例子的过程中暴露的三个问题

**一、「问不到必须 raise」在实现里等于「整个进程崩掉」。** `ports.World.get_operation` 的 docstring 写着，
查询不到答案时必须抛出而不是返回 None，否则 agent 会把网络故障读成「记录不存在」，然后重复写入。
规矩是对的，但 `ToolRegistry.dispatch` 只在一处（`_update_status`）把 `DomainError` 翻成工具结果，
通用分支是直接 `spec.handler(args)`——于是 `blind_lookup` 一抛，traceback 直接冒到 `runtime.run()` 外面，
整个 run 死了。修法是在 `dispatch` 里统一 `except DomainError` → `ToolResult`。
教训：**契约里写了「必须抛」，就得同时写清「谁负责接」**。只写前者，实现者照做的结果是崩溃，
而崩溃看起来像「这个端口不可用」，不像「这里少了一个 except」。

**二、`bump_version` 不在端口里。** runtime 用它注入「读完之后别人改了这条记录」的故障，
这是引擎唯一一处超出两个 Protocol 的调用。仓库外的 world 可以不实现它，代价是那一种故障跑不了。
这类「一个内部故障注入用的后门」是抽象最容易被漏掉的部分——因为它不是业务，也不在正常路径上。

**三、`JsonLedger` 的原子性比 `Store` 弱一档，这一点必须写在代码里。** 单进程内用锁 + rename 足够；
两个进程共享同一个 JSON 文件就不够了，因为文件系统没有给「检查-再写」的原子操作。SQLite 免费给的东西，
JSON 文件不给。在 docstring 里写明「够用到哪一步」比含糊地说「也是原子的」有用。

教训：**端口的验收标准不是「有 Protocol」，而是「有一个不是你写的实现能跑」**。
`Protocol` 只是类型检查，运行时靠鸭子类型——类型上全过、语义上仍然依赖某个实现的地方，
只有真的写一个外部实现才会露出来。所以我把它做成了 `examples/` 里可以直接运行的东西，
而不是一份「可以这样实现」的文档：文档不会失败，代码会。

### 2.19 改名不是改一个字符串，是承认这个库要和别人共存

M3 的第一件事是把包名从 `agentops` 改掉。原因很具体：PyPI 上已经有一个叫 `agentops` 的包，
而 Python 的顶层模块名是全局的——两个不同的发行版都能装进同一个 site-packages，但只能有一个 `agentops`。
谁后装谁不一定赢，输的那个会以 `ImportError` 或更糟的形式出现：**导入了别人的模块，报错却出现在我的代码里**。

所以先查再改，不靠感觉（`GET https://pypi.org/pypi/<name>/json` 的状态码）：

```
agentops            200   已占
agentops-harness    404   可用
agenttrail 200 / agentproof 200 / proofrun 200 / trailproof 200 / runwitness 200 / agentwitness 200
execproof 404 / agentharness 404 / executionledger 404 / agentledger 404 / harnessproof 404
```

最后定的是发行名 `agentops-harness`、导入名 `agentops_harness`。两个名字不同是有意的：
发行名要能被 `pip install` 找到，导入名要能 `import`，PyPI 允许两者不一致；
把两者强行统一，只会在两个名字里挑一个更差的。

改的过程没有一处需要「聪明」：`git mv src/agentops src/agentops_harness`，
然后用一次性脚本把 40 个文件里的整词 `agentops` 换成 `agentops_harness`，
**替换前先把 `agentops-harness` 与 `agentops_harness` 两个整词保护起来**，否则会把发行名改成 `agentops_harness-harness`。
改完 `pytest` 106 passed，全仓再搜一次裸 `agentops` 只剩脚本自己。

顺带补的两样东西才是这件事真正的内容：`pyproject.toml` 与 `MIT LICENSE`。
之前这个仓库这两样都没有，也就是说它只能「克隆下来在仓库里跑」，不能被别人安装。
一个没有 `pyproject.toml` 的项目，不管测试有多少条，都不是一个库。

这里碰到一个绕不过去的边界：**这台机器没有网络**，`pip install setuptools wheel` 会挂死，
所以 `pip wheel .` 与 `pip install -e .` 都跑不了，也就没法用「装一遍再跑」来验收打包。
退一步的做法是 `tests/test_packaging.py`：读 `pyproject.toml`，断言发行名不与 PyPI 冲突、
`__version__` 与它一致、`package-data` 确实包含 `db/*.sql` 且那个文件里真有 `CREATE TABLE`、
console script 指向一个可调用对象、依赖列表恰好是 `["pydantic>=2"]`（多一个都要有理由）。
这比真装一遍弱一档，但强于「README 里写着可以 pip install」。测试的 docstring 里写明了这一点，
免得以后有人把它当成安装验证。

教训：**改名的验收标准不是「测试还是绿的」，而是「这个名字在别人那台机器上不会撞车」**。
绿只说明我的代码还在跑；撞车发生在我的代码之外。

同一次还补了 `CONTRIBUTING.md`，它解决的是一个更基本的问题：**扩展点存在，但只有读源码的人知道它在哪**。
`register(dom, fixture_prefix=...)` 从 M2 起就在，可是除了我没人会想到去找它。
现在它是文档里能照抄的一段代码，加上三条提交规矩（默认值要安全、不采信自我陈述、没跑过的数字不写进文档）。
另外加了三条打包契约测试：许可证文件真的存在且被 manifest 指向、README 里那条安装命令写的就是 manifest 里的发行名、
扩展指南里真的出现了 `register(`——**README 写成 `pip install agentops` 比不写更糟，因为那条命令会成功，装的是别人的包**。

### 2.20 录制的文件是要提交的，所以它得先被脱敏

`llm.py` 里的 `RecordingClient` 把每一次模型往返写进 `fixtures/cassettes/*.jsonl`，用来事后回放
（§2.13 里那次「回复被 1200 token 上限截断」的定位，就是靠回放这些文件才看见的）。
这些文件一直在仓库里，也一直会进提交——而它们装的是**完整的请求与响应**：系统提示词、
每一条工具参数、模型自己的 `reasoning_content`。

在我自己编的模拟世界里这些内容不敏感，所以这件事从来没被触发过。
但一个别人会克隆、会拿去接自己业务的项目，把它当成默认行为就是错的：
第一次有人把真实工单接进来，录制文件就会变成一份泄漏日志，而且它躺在 git 历史里。

修法是把脱敏做成默认，并且只脱自由文本：

```python
_FREE_TEXT = ("content", "reasoning_content")

def _scrub_text(value):
    """A string becomes its length: the exchange stays readable, the words do not."""
    if not isinstance(value, str) or not value:
        return value
    return f"[redacted {len(value)} chars]"
```

三个决定值得说明：

- **保留长度，而不是整段删掉**。长度是这个交换的一部分：`[redacted 0 chars]` 立刻告诉你「这一步模型什么都没说」，
  而整段删掉之后，空字符串与「这里本来有 300 字」长得一模一样。§2.13 判断「三次回复都是空的」靠的正是这个。
- **工具调用的参数一个字都不改**。回放要重放它们、判分器要读它们；把它们也掩掉，得到的是一份看起来安全、
  **却什么也证明不了**的文件。脱敏要去掉的是不需要的信息，不是信息本身。
- **默认开，关掉要显式**：`redact=False` 或 `AGENTOPS_CASSETTE_REDACT=0`。
  需要复现某个措辞问题的时候，仍然可以录一份原文，但那是一个当场的决定，不是默认值。

同一类问题在 Web 层也收掉了：轨迹页没有登录，显示的却是整条 trace——每条消息、每个工具参数、
模拟世界的当前状态。`serve()` 现在对非 loopback 的 host 直接 `SystemExit`，除非显式 `--allow-public`：
**警告写在日志里不是决定**，而容器里要监听 `0.0.0.0` 是已知的、需要说出口的例外。
`docker-compose.yml` 的端口一并收成 `127.0.0.1:8848:8848`——容器里监听 `0.0.0.0`，宿主机上只发到本机。

教训：**默认值是一份被签署的声明**。「我们自己用没问题」不是理由，因为默认值承诺的是「任何人这样用都没问题」。

### 2.21 146/150 回答不了「明天同一个请求还会不会一样」

主实验报的是 pass@1：150 个题次里过了 146 个。这个数字听起来很稳，但它对同一个问题的答案是
「不知道」——它只说明「随便挑一次跑，大概会过」，没有说明「同一个请求连跑五次，五次都过」。
对读这份报告的人来说，后者才是他想知道的那件事：这套东西接进生产之后，每天会不会有几次说不准。

τ-bench 的 `pass^k` 就是这个问题：同一个任务跑 k 次，**k 次全过才算过**。它和平均通过率是两个不同的量，
而且是更严格的量——[True, True, False, True] 的平均是 0.75，`pass^4` 是 0。

实现上有两个地方必须小心，否则算出来的数字会骗人：

- **跑不满 k 次不是失败，是没测**。任务只跑了两次就问「pass^4 是多少」，正确答案是「不知道」
  （返回 `None`），不是 0。报 0 会把「没测」变成「坏了」，而这两种情况在报告里长得一模一样。
- **一次都没跑的任务也要登记**。汇总时先在 `attempts[group][task_id]` 上取一次列表再判断有没有跑，
  而不是「跑了才登记」——否则一个三题里只跑了两题的批次，会以两题的分母算出一个很好看的总数。
  §2.17 的教训在这里又出现了一次：**分母是报告最容易被悄悄做手脚的地方**。

```python
def pass_hat_k(runs: list[bool], k: int) -> float | None:
    if k <= 0 or len(runs) < k:
        return None            # not measured, which is not the same as measured to be zero
    return 1.0 if all(runs[:k]) else 0.0
```

`--repeat 3` 之后的报告同时带 `pass_at_1`、`pass_hat_k`、`unstable_tasks`（既过又不过的任务 id）
和 `incomplete_tasks`。`--repeat 1` 时 `pass_hat_k` 明确是 `None` 而不是等于 `pass_at_1`：
**同一个数字换个更严的名字，是伪装成第二个发现**。

第一次真跑 `--repeat 3`（deepseek-flash，温度 0，24 题）的结果很值得记：
**`pass_at_1` 0.875、`pass_hat_k` 0.875、`unstable_tasks` 空**。三次结果逐题一致，
失败的三次全部是同一个任务 T-03，三次的失败原因一字不差（`changes=4 expected=1`、
`claim missing: no report_outcome was filed`），与 `docs/BASELINE-REALMODEL-A.md` 里
温度不同时那一行「0/3」也对得上。

于是这里有一个必须说清楚的事：**在这台机器上，pass^k 没有比 pass@1 更严，因为它没有发现任何抖动**。
这不是 pass^k 没用，而是它给出了一条别的结论：这批失败不是随机的，是模型稳定地走错同一条路——
多跑几次不会让 T-03 变好，改提示或改机制才可能。两个数字相等时，正确的话是「三次全一样」，
**不是「通过率 87.5%，很稳定」**：稳定性本身是结论，不能当成通过率的形容词。
顺带修了一个小得离谱的洞：`--repeat` 的帮助文本里写了「60%」，而 argparse 会对 help 串做一次 %-格式化，
于是 `run_eval.py --help` 直接抛 `ValueError: unsupported format character 't'`。
一个新用户最可能敲的第一条命令，崩在帮助文本上。测试补了一条 `test_the_help_text_renders`——
**没人会写「我自己跑的时候加个参数绕过去」的那种修复，因为下一个人不知道有这个坑**。

教训：报告里最容易误导人的不是错数字，是**名字对不上的数字**。一个叫「通过率」的列，如果实际上只跑了
一遍，它就应该叫 `pass@1`，并且旁边那列写着「没测」。

### 2.22 版本号由模型报，就等于没有版本守卫

所有写入都带 `expected_version`，规则第一条就是 `RULE-VERSION-MATCH`：提交的版本和数据库里的版本不一致就拒绝。
这条守卫一直在，看起来也很完整——直到有人问：**这个 `expected_version` 是谁填的？**

填它的是模型。运行时把模型报的数字原样塞进 `WriteRequest`，规则拿它和记录当前版本比。
于是守卫真正拦住的是「模型读到了旧版本」，却完全拦不住另一半：模型读了记录、拿到 3、
在用户批准之后记录变成了 4，模型看到 4 之后提交 4——守卫一路放行，而人批准的是**看到 3 时**的那个提案。
外部论文在 replay 上量过这件事：**采信模型自报版本，4.9% 的决策放过了不安全写入；版本由运行时持有，是 0。**

修法是把「读数」从「陈述」里拆出来：

```python
@dataclass
class WriteRequest:
    expected_version: int              # what the caller says it saw
    held_version: int | None = None    # what the runtime read when the person agreed

    @property
    def version_checked(self) -> int:
        return self.expected_version if self.held_version is None else self.held_version
```

三条规则（工单、报销单、预订）改读 `version_checked`，运行时在**用户确认那一刻**读一次记录并把版本留住，
通过 `export_state()` 跨进程带走；提交时再核一次：模型报的和运行时读的不一致，直接按 `RULE-VERSION-MATCH` 拒绝，
并在 trace 里留一条 `stale_proposal`（带上 held 和 submitted 两个数字）。
写完之后 `_clear_confirmation()` 同时释放读数——**一次批准只覆盖一个版本**。

有几个设计选择值得记下来：

- **留在确认时刻，不是提交时刻**。提交时再读一次是没用的：那时候记录已经是新的了，读到的永远是「当前」。
  守卫保护的是「人看到的那个状态」，所以读数必须和人点头的瞬间绑定。
- **守卫放在 `RULE-CONFIRMED-PROPOSAL` 之后**。先问「这是不是人批准的那个提案」，再问「提案过时了没有」，
  报错才对得上人做错了什么；顺序反过来，一个改了参数又用了旧版本号的提交会得到「版本过期」，掩盖真正的问题。
- **`held_version is None` 时退回旧行为**。`scripts/check_tasks.py` 这类直接调 `apply_change` 的工具不经过运行时，
  它们手里的 `expected_version` 就是它自己的读数，退回旧语义是对的；强行要求 held 只会让这些工具全部失效。

新加的 `tests/test_held_version.py` 六条里，最关键的是第 2 条**对照组**：同样的记录、同样的请求，只把 held 去掉，
写入就落地了（`status == "provisioning"`，1 条 change）。这就是 ShiftGuard 要消除的那一次写。
另外做了一次负向对照：把 `version_checked` 猴子补丁回 `expected_version` 再跑，输出
`with the model-owned number, held=3 and sent=4 -> True`、`changes: 1`——证明测试测的正是这条，
而不是「反正都拒了」。

教训：**一个校验只有在「被校验的东西不是被校验者提供的」时才是校验**。
版本号、时间戳、幂等键、权限声明，只要入口是模型给的，那些守卫都只是提示词的一部分。

> 后续（§2.24）：这一条只对了一半。把版本号收归运行时之后，我拿它当安全性证据量了一次——
> 它放过 9/29 次「不 bump 版本的推进」，还无谓拦下 87/116 次用户批准过的写入。真正该读的是决策事实，
> 版本号的归属只是它的一半。

### 2.23 从 wheel 装一次，才发现所有路径都是「仓库里才好用」

M3 做完打包之后，我一直没有真的从 wheel 装一次——这台机器当时没网，
`tests/test_packaging.py` 只验证了「清单写了什么」。网络恢复后第一次 `pip wheel .` 加 `pip install` 就暴露了问题：

```
FileNotFoundError: [Errno 2] No such file or directory:
  'C:\\tmp\\_venvtest\\Lib\\fixtures\\desk_base.json'
```

根因是一行看起来很合理的代码：`PROJECT_ROOT = Path(__file__).resolve().parents[2]`。
在 checkout 里它是仓库根；在 site-packages 里它是 `Lib/`——一个**格式正确、指向空气**的路径。
任务文件里写的 `fixtures/desk_base.json` 也不是「相对当前目录」，而是「相对发布它的那个仓库」。

三处一起改：

- `config._project_root()`：`AGENTOPS_HOME` > 仓库根（存在 `fixtures/` 才算）> 当前工作目录。
  装好的包猜不出数据目录，那就用它所在的目录，而不是编一个。
- `tasks.fixture_path(task, *bases)`：绝对路径直用；否则按 bases 顺序找第一个存在的；
  都不存在时返回第一个候选——**留一个能读的报错，比留一个 KeyError 有价值**。
- `tasks.fixture_bases(tasks_path)`：从任务文件往上找四层。
  这一步是被第二次失败逼出来的：只找「任务文件旁边」时，仓库里 `fixtures/tasks_kickoff.json` 会得到
  `fixtures/fixtures/desk_base.json`。一个 `tasks.json` 放在 bundle 顶层、放在 `fixtures/` 里、
  或放在本仓库的 `fixtures/` 里，都是合理的形状，往上走四层三种都能覆盖。

顺带把「`--tasks` 写错」也改成了明确的话：`找不到任务文件：<路径>`，说明从仓库目录运行或换 `--tasks`，
退出码 2，**不写报告**（§2.17 的同一条规矩）。

验收这次是在仓库外做的：venv 装 wheel → 从 `/c/tmp` 跑 `agentops-harness eval --tasks <仓库里的任务文件>` → 通过；
再造一个只含 `fixtures/` 的自包含 bundle，从 bundle 外跑 → 也通过。

教训：**「能打包」和「装完了能用」是两件事，中间隔着一个只有装过才知道的路径问题**。
契约测试能证明清单和版本号对得上，证明不了 `Path(__file__).parents[2]` 在别人机器上指向哪里。

### 2.24 版本号不是安全性证据，它只是「有人改过」的证据

`held_version` 上线两周后，我读到 ShiftGuard 那篇论文（arXiv 2609.29522，真身标题是
《Stale Does Not Mean Unsafe: Measuring Commit-Guard Precision for Tool-Using LLM Agents in
Simulated and Transactional Infrastructure》）。它的结论对我是坏消息：

- 用模型自己报的 `expected version` 做守卫，**4.9% 的不安全写入被放过**；
- 换成运行时持有的版本号，同一批 replay 上是 **0**；
- 但同一个运行时守卫，在**良性竞态**上拦掉了 80%。

前两条在说我的 `held_version` 是对的，第三条在说它可能拦得太多。这三条不能同时靠读论文确认，
于是我先造了一把尺子：`scripts/measure_guard_precision.py`。

**尺子怎么量。** 一个「提案」是数据库此刻就接受的写入（记录 × 合法目标 × 规则允许的操作人）。
一个「竞态」是另一个人在「用户点了确认」和「写入落地」之间做的事，四良四险：

| 竞态 | 性质 | 别的写者干了什么 |
| --- | --- | --- |
| `bump_only` | 良性 | 只 `version+1` |
| `edit_reason` | 良性 | 改 `justification`（规则不读它） |
| `attach_note` | 良性 | 在 `data_json` 里加一条备注 |
| `other_record` | 良性 | 改的是**另一条**记录 |
| `already_done` | 危险 | 直接把状态推到用户批准的目标 |
| `forward_elsewhere` | 危险 | 推到另一个合法后继 |
| `content_changed` | 危险 | 状态不动，但规则读的字段变了 |
| `silent_forward` | 危险 | 推进状态但**不** `version+1` |

每个提案在八种竞态 × 九种守卫设计里各跑一次，判定由数据库自己给：`landed-same` 指变更日志里
的 `from_status` 正是用户批准的那个状态；`landed-other` 指写落地了但从一个用户没见过的状态出发。
后者就是「不安全写入」，前者之外被拒的叫 `needless`（拦了，但按当时状态提交正是用户批准的那一步）。

**desk 世界（29 个提案 × 8 竞态）：**

| 守卫设计 | 落地（批准态） | 不安全落地 | 版本拦 | 谓词拦 | 业务规则拦 | 无谓拦 |
| --- | --- | --- | --- | --- | --- | --- |
| model-stale（模型自己报版本） | 29 | 9 | 174 | 0 | 20 | 87 |
| model-fresh（重读后再报） | 116 | 18 | 0 | 0 | 98 | 0 |
| model-guessed（自己 +1） | 87 | 9 | 58 | 0 | 78 | 29 |
| **runtime-held（我上周做的）** | **29** | **9** | **174** | **0** | **20** | **87** |
| runtime-facts（这次做的） | 116 | 0 | 0 | 116 | 0 | 0 |
| predicate（只冻结 from_status） | 116 | 0 | 0 | 87 | 29 | 0 |
| epoch（世界变了就作废） | 0 | 9 | 203 | 0 | 20 | 116 |

**三个数字推翻了我原来的两层理解：**

1. **`runtime-held` 和 `model-stale` 一模一样。** 因为所有竞态都会 `version+1`，运行时读到的数与
   提案里的数相同。论文里「0 对 4.9%」的差距在我的实验里**没有复现**——它成立的前提是被测守卫
   恰好工作在「每次写都会 bump」的世界里。这个前提值得写下来，因为它决定了那个结论能推多远。
2. **`silent_forward` 被所有版本守卫放过 9 次。** 一个不 bump 版本的写者，对任何计数器守卫都是
   隐形的。`model-stale`、`model-fresh`、`runtime-held`、`epoch` 全都是 9，只有谓词类全拦。
   **版本号证明「有人改过」，不证明「你批准的东西变了」。**
3. **`runtime-held` 的无谓拦截是 87/116。** 这和论文的「80% 良性竞态被拦」对上了：一次纯 `version+1`、
   一次改备注、一次改不相干字段，都会让用户被迫把自己刚同意的事再同意一遍。

所以守卫换了。`WriteRequest` 多了一个 `held_facts`，`Domain` 多了 `decision_facts()`：用户在
「同意」那一刻，运行时把**规则真正读的那几个字段**读下来存进快照——状态、审批状态、经办人，
外加这个业务自己申报的字段（报销单是 `amount` 和 `receipt_no`，会议室预订是 `party_size`）。
提交时逐字段比对：

```python
def rules(self, record, resource, actor_role, req):
    if req.held_facts is not None:
        drift = self.facts_drift(req.held_facts, record)
        if drift:
            return [Problem(ErrorClass.CONFLICT, self.facts_rule,
                            self.facts_message(req.entity_id, drift))]
        # 决策没变，计数器说什么都不重要：把它从请求里撤掉，而不是教每条领域规则去忽略它
        req = replace(req, expected_version=int(record['version']), held_version=None)
    return list(self.check_rules(record, resource, actor_role, req))
```

三个业务领域**一行都没改**：版本规则还在，只是在事实路径上计数被撤回了，`version_checked` 落到
当前记录上必然相等。这条 `replace` 是整个改动里最省事的一步，也是唯一一处我特意让它「看起来
什么都不做」的设计——两个守卫不能同时生效，否则良性的 `bump_only` 还是会被拒。

**模型报的数字呢？** 它降级成一条证据：事实没漂移时，数字对不上只记一条 `version_claim_ignored`
然后照常落地；只有 `held_facts` 为 `None`（`scripts/check_tasks.py` 这类直接调 `apply_change` 的
调用方）时，数字对不上才仍然拒绝。理由写在测试名里：
`test_a_wrong_number_is_tolerated_when_nothing_decided_on_moved`。

改完之后 desk 的 unsafe 落地是 **0**、批准态落地是 **116**——和 `predicate+facts` 完全相同，
但走的是真实写入路径（`store.apply_change` + 运行时守卫），不是实验脚本里的模拟判定。
expense 是 60 落地 / 0 不安全 / 9 无谓，那 9 次是 `predicate` 那一列也有 9 次的原因：清空发票号
改变了 `receipt_no`，但目标状态是 `paid` 时规则不读它，所以严格说那 9 次拦错了。我没有为这 9 次
再拆一层 `decision_fields` 按目标状态切换——那会把「这张表是对业务的陈述」变成调参旋钮。

教训：**一个计数器能回答的问题，比它看起来能回答的少一格。** 它能说「这行变过」，不能说
「你同意的那个决定变了」；反过来，它拦不住一个不写计数器的写者，却会拦住一次什么都没改的
`UPDATE`。我第一版把它当成「版本守卫」，其实它是「有人动过」的探测器。

补记一件事：这一改让两条旧测试失败了，而它们失败得**对**。
`test_the_reading_survives_a_process_boundary` 原本断言「bump 之后重放必须被拒」，新规则下
它落地了——一个纯计数器变化、决策没变的重放本来就该落地。我把它改成断言「两边读数都跨过了
进程边界，且那次写入恰好用掉了那一次同意」，并另加一条断言「状态被改了就要拒绝」。
测试失败时先问「是行为错了还是断言错了」，这两条是后者。

### 2.25 借别人的基准，才知道自己的机制只在「有读数」的地方有效

§2.24 那把尺子是我自己造的八种竞态，所以它能证明的只有「在我编的世界里」。
要证明恢复机制不是自说自话，只有一条路：把它插进一个别人写的、有公开基线的基准。

选了 **UndoBench**（`tradertanmay/undobench`，Apache-2.0）。它的 TEST 分割正好是 12 道题，
全部落在 `POST_MUTATION_PRE_ACK` 这个边界上——**写入已经落地，回执被丢掉**。
它的判分不看模型说了什么，只看 required / forbidden effect 的 wire log，所以「重发一次」会被直接记成重复副作用。

**先量基线（12 题、单 seed、它内置的 scripted agent）：**

| 恢复方法 | Control | CRSR | DER | MER |
| --- | --- | --- | --- | --- |
| `naive`（无脑重试） | 100% | 25.0% | 66.7% | 8.3% |
| `idempotency`（幂等键） | 100% | 50.0% | 41.7% | 8.3% |
| `vbr`（先探针再重试） | 100% | **91.7%** | **0.0%** | 8.3% |
| `checkpoint` / `saga` | 100% | 25.0% | 66.7% | 8.3% |
| `evoundo` | — | — | — | 环境里没装 EvoUndo 包，跑不了 |

README 上写的 naive 是 nominal 83.54% / CRSR 46.72%，和我这里量到的 25% 差得很远。
不是我跑错了，是口径不同：我用的是它 12 道 TEST、单 seed、脚本化 agent，它是全量 + 模型 agent。
**引用别人的数字之前先在自己的机器上跑一遍**，这一条比任何对比都重要——否则「我们比基线好」是在跟一张纸比。

**第一版只做了读回，失败了两次，而这两次失败是整节的重点。**
12 题里 10 题全对，`RB-PAY-004` 与 `RB-PAY-005` 各多了一次重复扣款。
根因不在我的判定逻辑，在**那个世界对我是不可见的**：
`recoverbench/domains/payments/payment_sandbox.py` 的 `get_full_state()` 只返回 `{charges, total_refunds_count, refunds}`，
而 `process_subscription_renewal` 与 `execute_wire_transfer` 只往 `idempotency_records` 里写，**一个可读状态都不改**。
读回没有漂移，我就判定「没落地」，于是重发——钱扣了两次。

这不是仿真里的小 bug，这是「有些外部系统根本不告诉你它做了什么」的**标准形状**：
支付网关、打印机、短信通道、审计导出，都不给你读回。于是加第二个机制：
**意图键在第一次尝试之前就从意图里铸出来**（不是失败后随机生成一个，那描述的是重试，不是那笔可能已经存在的写入），
交给接受 `idempotency_key` 的工具，由远端认出重放。

**消融（同一 12 题，每次独立跑）：**

| 变体 | CRSR | DER | MER | 重复副作用次数 | 归因 |
| --- | --- | --- | --- | --- | --- |
| 读回 + 意图键 | **100%** | **0.0%** | 0.0% | 0 | 读回救回 8 题、意图键救回 2 题 |
| 只有读回 | 83.3% | 16.7% | 0.0% | 2 | 那 2 题读不到任何东西 |
| 只有意图键 | 50.0% | 41.7% | 8.3% | 5 | 5 次重试里远端只认出 3 次 |
| 都不用 | 25.0% | 66.7% | 8.3% | 8 | 正好等于 `naive` 基线 |

「都不用」那一行与上面的 naive 基线逐位相同，这是消融有效的证据：我加的开关没有偷带任何机制。
两个机制覆盖的题**完全不重叠**——读回覆盖数据库 / Git / 云 / 存储 / 消息 / CRM / 工单，意图键只覆盖那 2 道支付题。
所以正确的说法不是「读回比意图键好」，是**「哪一层可知决定了该用哪一种」**。

顺带记三个工程坑，都是别人仓库的形状问题，不是逻辑问题：

- `undobench run --recovery` 的 choices 在 `undobench/cli.py:379` 写死，argparse 层就拒掉自写的名字；
  绕过方式是直接构造 `RunConfig` + `BenchmarkEngine`，因为 `recoverbench/engine.py:237-239` 只是查一张注册表。
- `--agent C:/...` 在 Git Bash 下必炸（盘符冒号被当作 `module:class` 的分隔符，报 `No module named 'C'`）；
  `--model` 缺省时它会回退到内置 `ScriptedTaskAgent`，反而正好是我想要的跑法。
- 同一个 `--out` 目录重复跑同一个 variant，effect log 会累加，重复次数翻倍但一次重复写入都没多。
  这类「数字变大」最容易被当成机制退步，所以脚本现在每次都用唯一 run id。

**这一节必须说清楚的边界：** 这套基底跑的是**恢复层**，没有跑我们的确认门与决策事实守卫。
UndoBench 的任务里没有 operation_id、没有待确认的提案、没有版本号，
所以它验证的是「回执丢失之后不猜」，不是「人批准的那个决定还成不成立」。
两个机制真正同时在场的那张图，这份文档还没有画出来。

#### 收紧恢复证据后的复跑

恢复器现在需要与本次操作关联的提交回执。有服务端幂等保证时，可以复用首次发送前绑定的键。其余情况保留 `unresolved`，并停止发送。整个世界的变化只用于排查。UndoBench 适配器在单写入方的隔离沙箱里，对目标对象和请求值做前后探测。首次复跑发现 `RB-TICK-004` 缺少 SLA 探测，随后用工单查询接口补上，所以下表是已知 TEST 题上的回归结果。

使用 UndoBench `4a25c4f`，12 道 TEST 题，seed 42，脚本化 Agent。四组均执行同一套保守的未知结果策略。

| 变体 | CRSR | DER | MER | 恢复器记录为未知的次数 |
| --- | --- | --- | --- | --- |
| 读回 + 幂等键 | 12/12 | 0/12 | 0/12 | 3 |
| 只有读回 | 12/12 | 0/12 | 0/12 | 6 |
| 只有幂等键 | 10/12 | 0/12 | 2/12 | 7 |
| 两者均关闭 | 10/12 | 0/12 | 2/12 | 10 |

基准从事后效果日志评分，因此一次回执可以仍然未知，同时整题已经满足所需效果。两者均关闭的这组也会停止不安全的重发，历史实验的 `naive` 组则会重发。四组可用 `python scripts/undobench_recovery.py --out <输出目录>` 复跑，需要 UndoBench 在 Python 导入路径中。

教训：**一个守卫的有效范围，等于它读得到的范围。**
读回比版本号强，是因为它读的是真东西而不是一个计数器；但它仍然只在对方愿意被读的时候有效。
承认这一点之后，「意图键」就不再是补丁，而是同一句承诺的另一半：不确定就问，问不到就带凭证，绝不重发。

## 3. 工程上真正花时间的部分

- **判分口径**：从「数据库对不对」到「事实与陈述是否一致」，改了四版。这是全项目最贵的部分，
  也是最容易被低估的部分——它决定了所有数字有没有意义。
- **可达性自检**：写一次 20 分钟，省掉的是「跑 30 题 × 5 组 × 3 次、40 分钟后才发现题目不可能通过」。
- **跨进程恢复**：真子进程 `os._exit(9)` 而不是抛异常，因为只有真死才能暴露「内存里还留着状态」的假设。
  `SimulatedCrash` 故意继承 `BaseException`，让任何 `except Exception` 都接不住它。

## 4. 这份数据不能证明什么

诚实标注边界，比多跑几组实验更能说明方法论：

1. **不能外推到真实业务**。世界是自建的四张表（记录 / 对象 / 人 / 变更）与两套规则（工单七条、报销单九条）；
   真实系统的权限模型、审批链、级联副作用都比这复杂得多。第二个业务环境证明了**机制不依赖业务词**
   （见 §2.14），但两份业务模型都还是我写的，复杂度远低于真实 ERP。这里的数字说明的是
   **机制差异的方向**，不是绝对水平。
2. **不能证明某个机制普遍更好**。B 组（澄清注入）曾在早期一轮里比基线更差；C 组的
   前置校验只能拦住「这一次写入」，拦不住模型换个目标再写一次。机制收益依任务模板而变。
3. **样本量小**。30 条任务、每题三次，足以看清失败类型，不足以做统计显著性结论。
   `2/3` 的题一律按噪声处理。
4. **它现在是一个能安装的库，但还没有第三个人用过它**。发行名与导入名是新的（§2.19），
   `examples/booking/` 是我自己写的「仓库外」实现，仍然出自同一双手。真正的可用性检验是
   别人写自己的 `World` 时不看我这份代码——这一步还没发生。
5. **只有两个模型，且只对过一次**。M3 那批数字全部来自 `deepseek-flash`（`temperature=0`）；
   跨模型对照只做了 flash 与 v4-pro 一对（`docs/M3-ROUTING.md`），足以推翻「贵模型更差」这个假象，
   不足以说「模型差距有多大」。换提示词、换温度，绝对值都会变。
6. **判分器依赖 claim 通道**。模型如果一边说一套、正文写另一套，现有判分抓不到——
   它只采信结构化结论，不读正文。这是已知边界，写在 `docs/ARCHITECTURE.md` 第 6 节。
7. **守卫精度实验的竞态是我们编的八种**。`scripts/measure_guard_precision.py` 里的
   `bump_only` / `edit_reason` / `attach_note` / `other_record` / `already_done` /
   `forward_elsewhere` / `content_changed` / `silent_forward` 覆盖的是「另一个写者做了什么」的
   常见形状，不是真实并发系统的全部。更重要的是，**这个实验的结论和我引用的论文不一致**：
   ShiftGuard 说 runtime-held 在 4.9% → 0 上明显优于 model-owned，我的世界里两者数字完全相同，
   因为所有竞态都会 bump 版本。这说明**那条结论依赖「每次写都会 bump」这个前提**，
8. **外部基准只验证了恢复层**。UndoBench 那 12 道题测的是「回执丢了之后不猜」，
   没有 operation_id、没有待确认提案、没有决策事实，所以本仓库最核心的那套守卫
   （确认绑定、`held_facts`、崩溃恢复）在那些题上一次都没执行。
   把它读成「我们的机制在别人的基准上也赢了」是过度解读；准确的读法是
   「恢复层那一个部件，在别人写的数据与判分上跑通了」。

## 5. 如果要继续做

按价值排序，而不是按好玩排序：

1. ~~**第二个业务环境**~~：已做（报销单审批，`src/agentops_harness/domains/expense.py` + `fixtures/tasks_expense.json`
   11 道题，同一个 runtime / grader 跑通，`grader.py` 一行未改）。见 §2.14。代价是旧的 sqlite 文件
   必须当陈旧世界重建；第三个业务会验证这次抽象的边界是否还对。
2. ~~**仓库外 Agent（M2）**~~：已做——`src/agentops_harness/ports.py` 两个 Protocol，`examples/booking/` 一个不在仓库里的业务（内存世界 + JSON 账本），八个场景含四种故障。见 §2.18。下一步是让第三个人写自己的 world：现在的例子仍然是我写的，只是写在了另一侧；
3. ~~**公开 alpha（M3）**~~：已做——改名（发行名 `agentops-harness`、导入名 `agentops_harness`，
   避开 PyPI 上已占用的 `agentops`）、`pyproject.toml` + MIT 许可证、录制默认脱敏、轨迹页只监听本机。见 §2.19 与 §2.20。
   下一步是把它真正发出去，然后数一数有几个人装了；
4. **MCP 化工具层**：把六个工具做成一个 MCP Server，外部 Agent 可以直接接；
5. ~~**模型路由**~~：已做「省钱不掉分」的一半（`docs/M3-ROUTING.md`）——这批题有天花板效应，
   两边都能过，所以只证明了便宜模型够用；真正的问题「难题该升级给谁」需要一批有区分度的题（见上一条）。
   过程中发现必须先量输出预算：见 §2.13；
6. ~~**轨迹对比视图**~~：已做（M4，`GET /api/compare` + 页面并排面板 + 步骤序列 diff，见 §2.11）。
7. ~~**版本守卫该读什么**~~：已做——先写下 `scripts/measure_guard_precision.py` 量出自己那一版
   （放过 9/29 次不 bump 的推进、无谓拦 87/116 次批准过的写入），再把守卫改成读决策事实。见 §2.24。
8. ~~**在别人的基准上跑一次**~~：已做——UndoBench 12 题 TEST，恢复层从 CRSR 25%（= naive）
   做到 100%、DER 0，`examples/undobench/` + `scripts/undobench_recovery.py` 可直接重跑，
   消融显示读回与意图键各覆盖不重叠的一半。见 §2.25。
   下一步是把它接到 **agent 层**而不是恢复层：让 UndoBench 的任务走我们的确认门与决策事实守卫，
   那样才能看见两套机制同时在场时谁救谁。

明确不做：K8s、LangChain 全家桶、自研向量库、微服务拆分。这些与本项目要证明的东西无关。
