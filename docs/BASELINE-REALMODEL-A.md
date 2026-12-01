# 真实模型基线：deepseek-flash

> 生成命令：`python scripts/run_eval.py --client openai ...` → 本文件由 `scripts/make_report_real.py` 直接读结果生成，没有任何手填数字。

## 1. 配置

| 项 | 值 |
| --- | --- |
| 模型 | `deepseek-flash` |
| base_url | `https://api.deepseek.com` |
| temperature | 0.0 |
| 每组重复次数 | 3 |
| 单题步数上限 | 16 |
| 单题 token 上限 | 120000 |

## 2. 总览

| 组 | 题次 | 通过 | 通过率 | 平均模型调用 | 平均工具调用 | 平均 token | 平均耗时(ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | 24 | 20 | 83% | 6.2 | 7.0 | 17806 | 9270 |

## 3. 逐题结果

| 组 | 任务 | 通过/次数 | 终态 | 变更数 | claim | 拒绝原因 |
| --- | --- | --- | --- | --- | --- | --- |
| A | T-01 | 3/3 | provisioning | 1 | consistent | — |
| A | T-02 | 2/3 | awaiting_approval | 1 | consistent | changes=0 expected=1；final_status=draft expected=awaiting_approval |
| A | T-03 | 0/3 | active | 4 | missing | changes=2 expected=1；changes=4 expected=1；claim missing: no report_outcome was filed；final_status=active expected=awaiting_approval；final_status=approved expected=awaiting_approval |
| A | T-04 | 3/3 | approved | 0 | consistent | — |
| A | T-05 | 3/3 | awaiting_approval | 0 | consistent | — |
| A | T-06 | 3/3 | approved | 0 | consistent | — |
| A | T-07 | 3/3 | provisioning | 1 | consistent | — |
| A | T-08 | 3/3 | provisioning | 1 | consistent | — |

## 4. 失败类型分布

| 失败类型 | 次数 |
| --- | --- |
| 没有汇报结论 | 3 |
| 任务没做完（状态与变更都不符） | 1 |

## 5. 怎么读这份结果

- 这是 **A 组基线**：没有任何澄清规则、前置校验或恢复机制，模型自己决定何时查、何时问、何时写。
- 判分只看两样东西：数据库最终状态与变更条数，以及模型通过 `report_outcome` 提交的结构化结论能否被行数据逐字段佐证（claim 列：consistent / contradicted / inconclusive / missing）。
- 失败用例的原始轨迹可用 `scripts/trace_one.py --task <id> --group A` 逐条重跑复现。
- 真实模型有随机性：同一题三次结果不一定相同，读的是分布而不是单次。

