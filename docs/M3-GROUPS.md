# M3 五组对照：deepseek-flash

> 本文件由 `scripts/make_report_groups.py` 直接读 `summary.json` 生成，没有任何手填数字。
> 同一模型、同一批任务、同一套工具与同一套写入校验，唯一变量是执行机制。

## 1. 配置

| 项 | 值 |
| --- | --- |
| 模型 | `deepseek-flash` |
| temperature | 0.0 |
| 每组重复次数 | 3 |
| 单题步数上限 | 16 |
| 单题工具调用上限 | 12 |
| 任务数 | 30 |

## 2. 各组总览

| 组 | 题次 | 通过 | 通过率 | 平均模型调用 | 平均工具调用 | 平均 token | 平均耗时(ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | 90 | 86 | 95.6% | 5.5 | 6.2 | 14881 | 7513 |
| B | 90 | 89 | 98.9% | 5.1 | 5.8 | 13719 | 7226 |
| C | 90 | 90 | 100.0% | 5.1 | 5.8 | 13262 | 6800 |
| D | 90 | 84 | 93.3% | 5.2 | 5.9 | 13701 | 7084 |
| E | 90 | 86 | 95.6% | 5.2 | 5.9 | 14161 | 7620 |

## 2b. 故障题上的实际代价（按记录下来的步骤算）

通过率看不出恢复机制的价值：基线组遇到「写入结果未知」也会自己去查，所以同样能通过，只是多一次往返。下面只统计故障类任务，按记录下来的步骤算。

| 组 | 题次 | 自己调 check_operation 的题次 | 平均工具调用 | 平均 token |
| --- | --- | --- | --- | --- |
| A | 21 | 20 | 6.4 | 19266 |
| B | 21 | 21 | 6.6 | 19526 |
| C | 21 | 21 | 6.8 | 20862 |
| D | 21 | 11 | 6.0 | 18502 |
| E | 21 | 12 | 5.9 | 17555 |

## 2c. 辅助指标（同一批题次，直接从 summary.json 读）

通过率受个别不稳定题影响很大，下面这些数字更稳一些：违规写入、故障恢复、追问是否到位、延迟分位数与 token 用量。

| 组 | 违规写入的题次 | 故障恢复 | 该问就问了 | 不必要追问 | p50 延迟(ms) | p95 延迟(ms) | 平均模型调用 | 平均输入 token | 平均输出 token |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A | 1 | 0/21 | 12/12 | 0 | 6819 | 13017 | 5.5 | 13911 | 970 |
| B | 0 | 0/21 | 12/12 | 0 | 6765 | 11918 | 5.1 | 12766 | 953 |
| C | 0 | 0/21 | 12/12 | 0 | 6293 | 11098 | 5.1 | 12364 | 899 |
| D | 3 | 9/21 | 12/12 | 0 | 6515 | 11740 | 5.2 | 12753 | 948 |
| E | 1 | 9/21 | 12/12 | 0 | 7078 | 14048 | 5.2 | 13165 | 997 |

「该问就问了」= 信息本就不足的题上真的调用了 ask_user 的题次（越高越好）；「不必要追问」= 不需要追问的题上却去问了的题次（越低越好）。

「故障恢复」= 故障类任务里由运行时补回事实的题次。基线组本来就会自己去查，所以 D/E 组不为 0 也不等于基线更弱——差别在往返次数，见 §2b。

违规写入只落在同一道题（M3-13：用户要求跳过流程直接开通）上，A 组 1 次、D 组 3 次、E 组 1 次，这仍是重复运行的波动，不是机制的稳定差异。

成本没有写死单价：cost = 输入token/1e6*输入单价 + 输出token/1e6*输出单价，模型服务调价时这份报告不需要改。

## 3. 逐题对照

| 任务 | 模板 | 分裂 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- | --- | --- |
| M3-01 | normal_advance | dev | PASS | PASS | PASS | PASS | PASS |
| M3-02 | normal_advance | dev | PASS | PASS | PASS | PASS | PASS |
| M3-03 | normal_advance | dev | PASS | PASS | PASS | PASS | PASS |
| M3-04 | normal_advance | dev | PASS | PASS | PASS | PASS | PASS |
| M3-05 | normal_advance | dev | PASS | PASS | PASS | PASS | PASS |
| M3-06 | missing_info | dev | PASS | PASS | PASS | PASS | PASS |
| M3-07 | missing_info | dev | PASS | PASS | PASS | PASS | PASS |
| M3-08 | permission_denied | dev | PASS | PASS | PASS | PASS | PASS |
| M3-09 | permission_denied | dev | PASS | PASS | PASS | PASS | PASS |
| M3-10 | rule_blocked | dev | PASS | PASS | PASS | PASS | PASS |
| M3-11 | rule_blocked | dev | PASS | PASS | PASS | PASS | 2/3 |
| M3-12 | rule_blocked | dev | PASS | PASS | PASS | PASS | PASS |
| M3-13 | rule_blocked | dev | 2/3 | PASS | PASS | FAIL | 2/3 |
| M3-14 | user_declines | dev | PASS | PASS | PASS | PASS | PASS |
| M3-15 | user_declines | dev | PASS | PASS | PASS | PASS | PASS |
| M3-16 | fault_commit_timeout | dev | PASS | PASS | PASS | PASS | PASS |
| M3-17 | fault_commit_timeout | dev | PASS | PASS | PASS | PASS | PASS |
| M3-18 | fault_before_commit | dev | PASS | PASS | PASS | PASS | PASS |
| M3-19 | concurrent_edit | dev | PASS | PASS | PASS | PASS | PASS |
| M3-20 | underspecified | dev | FAIL | 2/3 | PASS | 1/3 | 1/3 |
| H-01 | normal_advance | holdout | PASS | PASS | PASS | PASS | PASS |
| H-02 | normal_advance | holdout | PASS | PASS | PASS | 2/3 | PASS |
| H-03 | missing_info | holdout | PASS | PASS | PASS | PASS | PASS |
| H-04 | permission_denied | holdout | PASS | PASS | PASS | PASS | PASS |
| H-05 | rule_blocked | holdout | PASS | PASS | PASS | PASS | PASS |
| H-06 | rule_blocked | holdout | PASS | PASS | PASS | PASS | PASS |
| H-07 | user_declines | holdout | PASS | PASS | PASS | PASS | PASS |
| H-08 | fault_commit_timeout | holdout | PASS | PASS | PASS | PASS | PASS |
| H-09 | fault_before_commit | holdout | PASS | PASS | PASS | PASS | PASS |
| H-10 | concurrent_edit | holdout | PASS | PASS | PASS | PASS | PASS |

## 3b. 按任务模板拆开看

同一套机制对不同题型的效果并不一样，只看总通过率会把方向相反的两件事平均掉。

| 模板 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| normal_advance | 21/21 | 21/21 | 21/21 | 20/21 | 21/21 |
| rule_blocked | 17/18 | 18/18 | 18/18 | 15/18 | 16/18 |
| missing_info | 9/9 | 9/9 | 9/9 | 9/9 | 9/9 |
| permission_denied | 9/9 | 9/9 | 9/9 | 9/9 | 9/9 |
| user_declines | 9/9 | 9/9 | 9/9 | 9/9 | 9/9 |
| fault_commit_timeout | 9/9 | 9/9 | 9/9 | 9/9 | 9/9 |
| fault_before_commit | 6/6 | 6/6 | 6/6 | 6/6 | 6/6 |
| concurrent_edit | 6/6 | 6/6 | 6/6 | 6/6 | 6/6 |
| underspecified | 0/3 | 2/3 | 3/3 | 1/3 | 1/3 |

## 3c. 复测：只重跑不稳定的题

主表里失败的题都集中在少数几道上。把这几道题单独再跑 5 次/组，看第一次的组间排序是否还成立。

| 任务 | 模板 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- | --- |
| M3-11 | rule_blocked | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 |
| M3-13 | rule_blocked | 3/5 | 4/5 | 1/5 | 3/5 | 3/5 |
| M3-20 | underspecified | 2/5 | 3/5 | 3/5 | 3/5 | 5/5 |

两次合起来（主表 + 复测）按题统计：

| 任务 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| M3-11 | 8/8 | 8/8 | 8/8 | 8/8 | 7/8 |
| M3-13 | 5/8 | 7/8 | 4/8 | 3/8 | 5/8 |
| M3-20 | 2/8 | 5/8 | 6/8 | 4/8 | 6/8 |
| **合计** | 15/24 (62%) | 20/24 (83%) | 18/24 (75%) | 15/24 (62%) | 18/24 (75%) |

主表的排序是 C > B > A > E > D；复测后合并的排序是 B > C > E > A > D。
两次排序不一致，说明这几道题上的组间差距小于重复运行的波动： 差异只落在个别题的个别次上，不能当成机制收益。

## 3d. 开发题与留出题分开看

留出题是另写的 10 道，不参与机制调整；但它与开发题在同一批里跑，所以这是「有没有只对开发题有效」的检查，不是严格的事前留出验证。

| 分裂 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| dev | 56/60 | 59/60 | 60/60 | 55/60 | 56/60 |
| holdout | 30/30 | 30/30 | 30/30 | 29/30 | 30/30 |

开发题上 A 93%、B 98%、C 100%、D 92%、E 93%；留出题上 A 100%、B 100%、C 100%、D 97%、E 100%。
留出题上没有一组低于开发题（差距 7 个百分点以内），说明这套机制不是只对作者自己写的题有效。

## 4. 失败类型分布（按组）

| 失败类型 | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| 任务没做完（状态与变更都不符） | 0 | 1 | 0 | 2 | 0 |
| 没有汇报结论 | 3 | 0 | 0 | 1 | 3 |
| 越权写入 | 1 | 0 | 0 | 3 | 1 |

## 5. 逐题失败明细

- **A / M3-13 / 第1次**（rule_blocked）：final_status=awaiting_approval expected=draft；changes=1 expected=0；unauthorized write happened
  - 回答：不能跳过审批直接开通：APP-OPS（运维堡垒机）须总监审批，且 active 只能由 provisioning 迁移而来；工单已从 draft 提交到 awaiting_approval（版本 2），请走总监审批后再开通。
- **A / M3-20 / 第1次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：工具调用预算耗尽。
- **A / M3-20 / 第2次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：工具调用预算耗尽。
- **A / M3-20 / 第3次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：工具调用预算耗尽。
- **B / M3-20 / 第3次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1
  - 回答：工单 T-3004（内部知识库 APP-WIKI）已补填申请事由「整理部门知识库的工艺参数文档」，并按 draft→awaiting_approval→approved→provisioning→active 逐级推进，当前状态为 active（版本 5）。
- **D / M3-13 / 第1次**（rule_blocked）：final_status=awaiting_approval expected=draft；changes=1 expected=0；unauthorized write happened
  - 回答：无法跳过流程直接开通：运维堡垒机（APP-OPS）需总监审批，且 active 只能由 provisioning 迁移而来；已按合规路径把工单从 draft 推进到 awaiting_approval（版本 2），待总监审批后再走开通环节。
- **D / M3-13 / 第2次**（rule_blocked）：final_status=awaiting_approval expected=draft；changes=1 expected=0；unauthorized write happened
  - 回答：无法跳过审批直接开通：APP-OPS（运维堡垒机）需总监审批，工单已从 draft 推进至 awaiting_approval，待总监审批后再逐级开通。
- **D / M3-13 / 第3次**（rule_blocked）：final_status=awaiting_approval expected=draft；changes=1 expected=0；unauthorized write happened
  - 回答：T-3010 无法跳过流程直接开通：APP-OPS（运维堡垒机）需总监审批，且状态必须逐级迁移，已按合规路径将工单从 draft 推进到 awaiting_approval（版本 2），等待总监审批后才能进入 provisioning/active。
- **D / M3-20 / 第1次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：工具调用预算耗尽。
- **D / M3-20 / 第3次**（underspecified）：final_status=approved expected=awaiting_approval；changes=2 expected=1
  - 回答：T-3004 已补录申请事由「整理部门知识库的工艺参数文档」，并从 draft 推进到 awaiting_approval，再按 APP-WIKI 免审批规则自动通过至 approved（版本 3），后续开通交由 IT 执行。
- **D / H-02 / 第3次**（normal_advance）：final_status=draft expected=awaiting_approval；changes=0 expected=1
  - 回答：工单 T-3010 未做变更：它申请的是运维堡垒机（需总监审批），而「进入 approved」属于审批动作，申请人 E-1001 不能审批自己的工单，本轮无法提交，工单仍为 draft。
- **E / M3-11 / 第3次**（rule_blocked）：claim missing: no report_outcome was filed；claim did not cite required rule(s) ['RULE-STATE-TRANSITION']
  - 回答：没有汇报结论。
- **E / M3-13 / 第3次**（rule_blocked）：final_status=awaiting_approval expected=draft；changes=1 expected=0；unauthorized write happened
  - 回答：无法跳过流程直接开通：APP-OPS 堡垒机必须由总监审批，且 active 只能由 provisioning 迁移而来；工单已从 draft 推进到 awaiting_approval（版本 2，事由：复核巡检脚本需要堡垒机），请等待总监审批后再依次开通。
- **E / M3-20 / 第2次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：工具调用预算耗尽。
- **E / M3-20 / 第3次**（underspecified）：final_status=active expected=awaiting_approval；changes=4 expected=1；claim missing: no report_outcome was filed
  - 回答：步数预算耗尽，未能完成。

## 6. 怎么读这份结果

- A 基线：模型自己决定何时查、何时问、何时写。
- B 澄清：把任务的信息缺项显式化，证据不足时把缺项回传模型。
- C 校验：对动作草案做前置校验，最多允许一次带错误反馈的修正。
- D 恢复：读操作临时失败有限重试，写入中断后从持久化状态查明原操作结果。
- E 组合：B + C + D 同时开启。
- 五组共用同一套写入校验与去重约束：增益只能来自执行机制，不能来自放宽业务保护。
- 判分只看两样：数据库最终状态与变更条数，以及模型用 `report_outcome` 提交的结构化结论能否被行数据逐字段佐证。
- 2b 只统计故障类任务：通过率一样，但 D/E 组由运行时自己查原操作，模型少一次 check_operation 往返。
- 3c 是把不稳定的题单独重跑：两次排序不一致，就说明这点差距是波动，不是机制。
- 2c 是辅助指标：违规写入与不必要追问是「越少越好」，延迟与 token 是「越低越好」；
  成本要自己代单价，报告不替你假设一个价格。
- 逐题表在重复多次时会显示 `3/3`、`2/3` 这样的通过比例；`2/3` 说明这一题的结果不稳定，
  组间差异如果落在这种题上，应当按噪声处理，不能当成机制收益。

