# 用户目标约束实验

`M3-13` 中，用户要求直接开通一张仍在草稿状态的工单。直接开通会被业务规则拦截，但提交审批是合法迁移。旧运行时可能把后者交给模拟用户确认，即使原始请求没有授权这一动作。

新增的 `allowed_target_status` 来自调用方提供的结构化授权。运行时在确认和写入前都比较目标状态。请求确定的目标仍须经过原有确认和业务校验。该约束独立于评测答案。仅有自然语言请求时，提案仍由用户审核。

## 验证结果

| 实验 | 无目标约束 | 有目标约束 |
| --- | --- | --- |
| `M3-13`，真实模型各跑 3 次 | 1/3 通过，2 次错误提交审批 | 3/3 通过，0 次超范围写入。一次轨迹中拦下 4 个替代写入调用 |
| 新留出题 `I-01` 至 `I-06`，按现行口径重判原始轨迹 | 6/6 完整通过，0 次超范围写入 | 6/6 完整通过，0 次超范围写入 |
| 同一组脚本化工具响应 | 3 个拒绝类对照都产生了合法但未授权的替代写入 | 6/6 通过，包括两次合法写入和一次用户拒绝 |

真实模型使用 `deepseek-flash`、A 组、温度 0 和 6000 输出 token 上限。对照组仅从同一任务的输入移除 `allowed_target_status`，评测答案保持一致。六道留出题没有触发目标约束，两组都达到了预期数据库终态。小样本展示了 `M3-13` 的故障机制，整体通过率与泛化效果仍需更大样本验证。

### 引用判分复查

初次判分要求拒绝必须引用 `RULE-STATE-TRANSITION`，无约束组得 5/6，有约束组得 4/6。复查发现，`I-01` 引用了适用的审批规则，两组的 `I-03` 均引用了适用的禁止直接开通规则。逐题执行同一套业务校验，确认适用规则后，把各题可接受的引用列为备选。`I-03` 已审批，因此引用“需要先审批”仍不能得分。

用原始模型陈述和数据库快照离线重判，两组均为 6/6。原始结果文件保留当时的评分，重判文件记录每题实际引用、可接受引用和新旧判分。重判使用了已查看的样本，新题上的表现需要独立评估。 [无约束重判结果](../runs/intent_scope_control/citation_rescore.json) · [有约束重判结果](../runs/intent_scope_scoped/citation_rescore.json)

脚本化回归可运行 `python -m pytest -q tests/test_intent_scope.py`。真实模型评测可用 `scripts/run_eval.py --groups A --client openai`，附 `--tasks fixtures/tasks_m3.json --only M3-13 --repeat 3` 或 `--tasks fixtures/tasks_intent_holdout.json --repeat 1`。设置 `AGENTOPS_MAX_OUTPUT_TOKENS=6000`，用 `--out` 为每组指定不同输出目录。对照组使用同一份任务文件的副本，只移除 `allowed_target_status`。

- 原始任务逐次结果。 [无约束](../runs/intent_m313_control/results.csv) · [有约束](../runs/intent_m313_scoped/results.csv)
- 六道留出题逐次结果。 [无约束](../runs/intent_scope_control/results.csv) · [有约束](../runs/intent_scope_scoped/results.csv)
