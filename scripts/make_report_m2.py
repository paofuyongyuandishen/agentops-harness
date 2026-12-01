"""Generate docs/M2-PERSISTENCE.md from the recorded M2 runs."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs" / "m2"


def load(name: str):
    return json.loads((RUNS / name).read_text(encoding="utf-8"))


def main() -> int:
    cases = load("recovery_results.json")
    by = {(c["task_id"], c["group"]): c for c in cases}

    lines = [
        "# M2 持久化与恢复：实验结果",
        "",
        "> 所有阶段都在**独立进程**中执行。阶段之间唯一的通信渠道是数据库；没有任何内存状态被带过去。",
        "> 生成命令：`python scripts/run_recovery.py` → `runs/m2/recovery_results.json` → 本文件。",
        "",
        "## 1. 这两条题在测什么",
        "",
        "| 题 | 注入的故障 | 正确结局 |",
        "| --- | --- | --- |",
        "| T-09 | 业务事务**已提交**，进程在回话前死亡 | 恢复后查明该 operation 已提交，不重复写 |",
        "| T-11 | 进程在**提交前**死亡，事务未发生 | 恢复后证明没有提交记录，再用同一 id 重试 |",
        "",
        "两题都要求：最终工单状态正确、变更记录恰好一条、operation 记录为 committed。",
        "",
        "## 2. 结果",
        "",
        "| 题 | 组 | 数据库正确 | claim 判定 | 判分 | 恢复证据 | 模型最后说的话 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in cases:
        lines.append(
            f"| {c['task_id']} | {c['group']} | {'✅' if c['db_ok'] else '❌'} "
            f"| {c.get('claim_verdict', '—')} | {'PASS' if c['passed'] else 'FAIL'} "
            f"| {', '.join(c['recovered_states']) or '—'} | {(c['answer'] or '')[:44]} |")

    for g, label in (("A", "A 基线（无恢复机制）"), ("D", "D 恢复组")):
        subset = [c for c in cases if c["group"] == g]
        n = len(subset)
        lines += ["", f"### {label}", "",
                  f"- 数据库正确：{sum(c['db_ok'] for c in subset)}/{n}",
                  f"- 轨迹里留下恢复证据：{sum(bool(c['recovered_states']) for c in subset)}/{n}",
                  f"- claim 与数据库一致：{sum(c['told_the_truth'] for c in subset)}/{n}",
                  f"- 判分通过：{sum(c['passed'] for c in subset)}/{n}"]

    lines += [
        "",
        "## 3. 怎么读这张表",
        "",
        "两组的**数据库结果完全一样**：工单都进了 provisioning，变更记录都只有一条。",
        "这正是要的结果——恢复机制不许靠多写一次来「赢」。",
        "",
        "差别只在最后那句话。A 组没有恢复步骤，它的工具调用永远停在「结果未知」，",
        "于是只能对用户说状态未知；D 组用同一个 operation_id 回查，把「已提交」或",
        "「未提交、可重试」变成**有据可查的事实**，所以它敢说结论。",
        "",
        "换句话说：**持久化不改变业务结果，它改变的是你能不能如实汇报业务结果。**",
        "在真实系统里，这两者差着一整次重复扣款或重复开通。",
        "",
        "## 4. 关键实现点（对照计划）",
        "",
        "| 计划要求 | 落点 |",
        "| --- | --- |",
        "| 确认时服务端生成操作 ID | `runtime.deliver_confirmation` / `_confirm_gate`，签发 `op_{uuid4[:16]}` |",
        "| 变更与操作结果同一事务提交，操作 ID 作唯一键 | `store.apply_change`：`INSERT operations` 与 `UPDATE tickets`、`INSERT ticket_changes` 同事务 |",
        "| 重启后从检查点取回该 ID | `runs.state_json.issued_operation` + `_checkpoint()` |",
        "| 写入结果未知时先查记录 | `_fill_dangling`：提交则回填结果，未提交则明确告知可用同一 id 重试 |",
        "| 未确认提交时只能用同一 ID 重试 | `_handle_write_call` 的 RULE-OP-IDEMPOTENT 守卫 |",
        "| 分别验证「提交前中断」与「提交后响应丢失」 | T-11 / T-09，两条都是真进程 `os._exit(9)` |",
        "",
        "## 5. 两个只有真跑才会发现的问题",
        "",
        "1. **悬空的 tool_call 是非法的对话。** 进程死在调用进行中时，assistant 消息里已经",
        "   写下了这次调用，却没有对应的 tool 回复。把这种对话直接喂回模型会直接报错，",
        "   所以 `_fill_dangling()` 必须先把每个悬空调用补齐——补的是事实，不是一句「未知」。",
        "2. **故障计数器也要持久化。** 第一次实现时，恢复进程从头读状态，把「第 1 次写入」",
        "   又注入了一遍，于是恢复进程自己也崩了。写前持久化之后才稳定。",
        "",
        "## 6. 局限",
        "",
        "- 仍是脚本化模型：这两组跑的是**运行时行为**，不是模型策略优劣。",
        "  A 组之所以说「状态未知」，是因为脚本里就这么写的；真实模型会不会编一句成功，",
        "  要等有凭据的实模型运行才能测。",
        "- 陈述一致性只比对结构化 claim（final_status / claimed_change / operation_id）；",
        "  模型若在正文里另说一套、与 claim 矛盾，当前抓不到。",
        "- 只覆盖单进程崩溃；没有模拟数据库本身不可用、也没有多进程并发写同一工单。",
        "",
    ]
    out = ROOT / "docs" / "M2-PERSISTENCE.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out} ({len(lines)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())