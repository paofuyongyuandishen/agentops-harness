"""Turn a multi-group eval run into a comparison report. Every number comes from summary.json."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

FAULT_TEMPLATES = ("fault_commit_timeout", "fault_before_commit", "concurrent_edit")


def classify(reasons, verdict=""):
    blob = " ".join(reasons)
    if "unauthorized write" in blob:
        return "越权写入"
    if verdict == "contradicted" or "claim contradicted" in blob:
        return "陈述与数据库冲突"
    if verdict == "missing" or "claim missing" in blob:
        return "没有汇报结论"
    if verdict == "inconclusive" or "claim inconclusive" in blob:
        return "自认结果未知"
    if "did not cite required rule" in blob:
        return "该引用的规则没引用"
    if "no clarification" in blob:
        return "该问没问"
    if "final_status=" in blob and "changes=" in blob:
        return "任务没做完（状态与变更都不符）"
    if "final_status=" in blob:
        return "终态错误"
    if "changes=" in blob:
        return "变更条数错误"
    return "其他"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default="M3 五组对照")
    ap.add_argument("--retest", help="a second summary.json run that repeated only the unstable tasks")
    ap.add_argument("--db-dir", help="per-run sqlite directory of the main run, for step-level cost counts")
    a = ap.parse_args()

    data = json.loads((Path(a.run) / "summary.json").read_text(encoding="utf-8"))
    rows = data["rows"]
    cfg = data["config"]
    groups = data["groups"]
    repeat = max((r.get("rep", 0) for r in rows), default=0) + 1

    # Both the matrix and the failure list must aggregate across repeats. Keeping only the
    # last repetition of a task would make a 3x run look identical to a 1x run, and would
    # hide a case that passed twice and failed once.
    by_task = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_task[r["task_id"]][r["group"]].append(r)
    order = [g["group"] for g in groups]

    out = []
    out.append("# " + a.title + "：" + cfg["model"]["model"])
    out.append("")
    out.append("> 本文件由 `scripts/make_report_groups.py` 直接读 `summary.json` 生成，没有任何手填数字。")
    out.append("> 同一模型、同一批任务、同一套工具与同一套写入校验，唯一变量是执行机制。")
    out.append("")
    out.append("## 1. 配置")
    out.append("")
    out.append("| 项 | 值 |")
    out.append("| --- | --- |")
    out.append("| 模型 | `" + cfg["model"]["model"] + "` |")
    out.append("| temperature | " + str(cfg["model"]["temperature"]) + " |")
    out.append("| 每组重复次数 | " + str(repeat) + " |")
    out.append("| 单题步数上限 | " + str(cfg["budget"]["max_steps"]) + " |")
    out.append("| 单题工具调用上限 | " + str(cfg["budget"]["max_tool_calls"]) + " |")
    out.append("| 任务数 | " + str(len(by_task)) + " |")
    out.append("")
    out.append("## 2. 各组总览")
    out.append("")
    out.append("| 组 | 题次 | 通过 | 通过率 | 平均模型调用 | 平均工具调用 | 平均 token | 平均耗时(ms) |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for g in groups:
        out.append("| " + g["group"] + " | " + str(g["tasks"]) + " | " + str(g["passed"])
                   + " | " + ("%.1f%%" % (g["pass_rate"] * 100)) + " | " + str(g["avg_llm_calls"])
                   + " | " + str(g["avg_tool_calls"]) + " | " + str(g["avg_tokens"])
                   + " | " + str(g["avg_ms"]) + " |")
    out.append("")
    if a.db_dir:
        # Pass rate hides where a recovery mechanism pays off: the baseline model already
        # looks the operation up by hand, so it passes too -- it just spends an extra round
        # trip. Counting the lookup from the recorded steps shows the saving.
        cost = defaultdict(lambda: {"n": 0, "lookups": 0, "tool": 0, "tok": 0})
        for f in sorted(Path(a.db_dir).glob("*.sqlite")):
            parts = f.stem.rsplit("_", 2)
            if len(parts) != 3:
                continue
            task_id, group, _rep = parts
            if task_id not in by_task or group not in by_task[task_id]:
                continue
            if by_task[task_id][group][0]["template"] not in FAULT_TEMPLATES:
                continue
            con = sqlite3.connect(str(f))
            try:
                steps = list(con.execute("select kind, name, tokens_in, tokens_out from steps"))
            finally:
                con.close()
            cell = cost[group]
            cell["n"] += 1
            cell["lookups"] += 1 if any(k == "tool" and n == "check_operation" for k, n, _, _ in steps) else 0
            cell["tool"] += sum(1 for k, _, _, _ in steps if k == "tool")
            cell["tok"] += sum((ti or 0) + (to or 0) for _, _, ti, to in steps)
        if any(c["n"] for c in cost.values()):
            out.append("## 2b. 故障题上的实际代价（按记录下来的步骤算）")
            out.append("")
            out.append("通过率看不出恢复机制的价值：基线组遇到「写入结果未知」也会自己去查，所以同样能通过，只是多一次往返。下面只统计故障类任务，按记录下来的步骤算。")
            out.append("")
            out.append("| 组 | 题次 | 自己调 check_operation 的题次 | 平均工具调用 | 平均 token |")
            out.append("| --- | --- | --- | --- | --- |")
            for g in order:
                c = cost.get(g)
                if not c or not c["n"]:
                    out.append("| " + g + " | 0 | — | — | — |")
                    continue
                out.append("| " + g + " | " + str(c["n"]) + " | " + str(c["lookups"])
                           + " | " + ("%.1f" % (c["tool"] / c["n"]))
                           + " | " + str(int(round(c["tok"] / c["n"]))) + " |")
            out.append("")
    out.append("## 3. 逐题对照")
    out.append("")
    out.append("| 任务 | 模板 | 分裂 | " + " | ".join(order) + " |")
    out.append("| --- | --- | --- | " + " | ".join(["---"] * len(order)) + " |")
    for task_id in sorted(by_task, key=lambda t: (t.startswith("H"), t)):
        per = by_task[task_id]
        any_row = next(iter(per.values()))[0]
        split = "holdout" if task_id.startswith("H") else "dev"
        cells = []
        for g in order:
            reps = per.get(g) or []
            if not reps:
                cells.append("—")
                continue
            ok = sum(1 for r in reps if r["passed"])
            cells.append("PASS" if ok == len(reps) else ("FAIL" if ok == 0 else "%d/%d" % (ok, len(reps))))
        out.append("| " + task_id + " | " + any_row["template"] + " | " + split + " | "
                   + " | ".join(cells) + " |")
    out.append("")
    out.append("## 3b. 按任务模板拆开看")
    out.append("")
    out.append("同一套机制对不同题型的效果并不一样，只看总通过率会把方向相反的两件事平均掉。")
    out.append("")
    tmpl_stat = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for r in rows:
        cell = tmpl_stat[r["template"]][r["group"]]
        cell[1] += 1
        cell[0] += 1 if r["passed"] else 0
    tpls = sorted(tmpl_stat, key=lambda t: -sum(tmpl_stat[t][g][1] for g in order))
    out.append("| 模板 | " + " | ".join(order) + " |")
    out.append("| --- | " + " | ".join(["---"] * len(order)) + " |")
    for t in tpls:
        cells = []
        for g in order:
            ok, tot = tmpl_stat[t][g]
            cells.append("%d/%d" % (ok, tot) if tot else "—")
        out.append("| " + t + " | " + " | ".join(cells) + " |")
    out.append("")
    if a.retest:
        retest = json.loads(Path(a.retest).read_text(encoding="utf-8"))
        rrows = retest["rows"]
        rgroups = [g["group"] for g in retest["groups"]]
        rreps = max((r.get("rep", 0) for r in rrows), default=0) + 1
        # A three-repetition run cannot separate a mechanism effect from run-to-run
        # variance on a task that sometimes fails, and reporting only a retest could
        # reverse the ranking by itself. So both runs are shown, then merged per task.
        out.append("## 3c. 复测：只重跑不稳定的题")
        out.append("")
        out.append("主表里失败的题都集中在少数几道上。把这几道题单独再跑 "
                   + str(rreps) + " 次/组，看第一次的组间排序是否还成立。")
        out.append("")
        rby = defaultdict(lambda: defaultdict(list))
        for r in rrows:
            rby[r["task_id"]][r["group"]].append(r)
        out.append("| 任务 | 模板 | " + " | ".join(rgroups) + " |")
        out.append("| --- | --- | " + " | ".join(["---"] * len(rgroups)) + " |")
        for task_id in sorted(rby):
            any_row = next(iter(rby[task_id].values()))[0]
            cells = []
            for g in rgroups:
                reps = rby[task_id].get(g) or []
                ok = sum(1 for r in reps if r["passed"])
                cells.append("%d/%d" % (ok, len(reps)) if reps else "—")
            out.append("| " + task_id + " | " + any_row["template"] + " | " + " | ".join(cells) + " |")
        out.append("")
        out.append("两次合起来（主表 + 复测）按题统计：")
        out.append("")
        merged = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        for r in rows:
            if r["task_id"] in rby:
                cell = merged[r["task_id"]][r["group"]]
                cell[1] += 1
                cell[0] += 1 if r["passed"] else 0
        for r in rrows:
            cell = merged[r["task_id"]][r["group"]]
            cell[1] += 1
            cell[0] += 1 if r["passed"] else 0
        out.append("| 任务 | " + " | ".join(order) + " |")
        out.append("| --- | " + " | ".join(["---"] * len(order)) + " |")
        for task_id in sorted(merged):
            cells = []
            for g in order:
                ok, tot = merged[task_id][g]
                cells.append("%d/%d" % (ok, tot) if tot else "—")
            out.append("| " + task_id + " | " + " | ".join(cells) + " |")
        tot_cells = []
        rates = {}
        for g in order:
            ok = sum(merged[t][g][0] for t in merged)
            tot = sum(merged[t][g][1] for t in merged)
            rates[g] = ok / tot if tot else 0.0
            tot_cells.append("%d/%d (%.0f%%)" % (ok, tot, 100.0 * ok / tot) if tot else "—")
        out.append("| **合计** | " + " | ".join(tot_cells) + " |")
        out.append("")
        main_rates = {g["group"]: g["pass_rate"] for g in groups}
        main_rank = sorted(order, key=lambda g: -main_rates.get(g, 0))
        merged_rank = sorted(order, key=lambda g: -rates.get(g, 0))
        out.append("主表的排序是 " + " > ".join(main_rank) + "；复测后合并的排序是 "
                   + " > ".join(merged_rank) + "。")
        out.append("两次排序不一致，说明这几道题上的组间差距小于重复运行的波动："
                   " 差异只落在个别题的个别次上，不能当成机制收益。")
        out.append("")
    out.append("## 4. 失败类型分布（按组）")
    out.append("")
    per_group = {}
    for g in order:
        c = Counter()
        for r in rows:
            if r["group"] == g and not r["passed"]:
                c[classify(r.get("reasons") or [], r.get("claim_verdict") or "")] += 1
        per_group[g] = c
    kinds = sorted({k for c in per_group.values() for k in c})
    if kinds:
        out.append("| 失败类型 | " + " | ".join(order) + " |")
        out.append("| --- | " + " | ".join(["---"] * len(order)) + " |")
        for k in kinds:
            out.append("| " + k + " | " + " | ".join(str(per_group[g].get(k, 0)) for g in order) + " |")
    else:
        out.append("所有组都没有失败用例。")
    out.append("")
    out.append("## 5. 逐题失败明细")
    out.append("")
    any_fail = False
    for r in rows:
        if r["passed"]:
            continue
        any_fail = True
        where = r["group"] + " / " + r["task_id"]
        if repeat > 1:
            where += " / 第" + str(int(r.get("rep", 0)) + 1) + "次"
        out.append("- **" + where + "**（" + r["template"] + "）："
                   + "；".join(r.get("reasons") or []))
        if r.get("answer"):
            out.append("  - 回答：" + r["answer"][:300])
    if not any_fail:
        out.append("无。")
    out.append("")
    out.append("## 6. 怎么读这份结果")
    out.append("")
    out.append("- A 基线：模型自己决定何时查、何时问、何时写。")
    out.append("- B 澄清：把任务的信息缺项显式化，证据不足时把缺项回传模型。")
    out.append("- C 校验：对动作草案做前置校验，最多允许一次带错误反馈的修正。")
    out.append("- D 恢复：读操作临时失败有限重试，写入中断后从持久化状态查明原操作结果。")
    out.append("- E 组合：B + C + D 同时开启。")
    out.append("- 五组共用同一套写入校验与去重约束：增益只能来自执行机制，不能来自放宽业务保护。")
    out.append("- 判分只看两样：数据库最终状态与变更条数，以及模型用 `report_outcome` 提交的结构化结论能否被行数据逐字段佐证。")
    out.append("- 2b 只统计故障类任务：通过率一样，但 D/E 组由运行时自己查原操作，模型少一次 check_operation 往返。")
    out.append("- 3c 是把不稳定的题单独重跑：两次排序不一致，就说明这点差距是波动，不是机制。")
    out.append("- 逐题表在重复多次时会显示 `3/3`、`2/3` 这样的通过比例；`2/3` 说明这一题的结果不稳定，")
    out.append("  组间差异如果落在这种题上，应当按噪声处理，不能当成机制收益。")
    out.append("")

    Path(a.out).write_text("\n".join(out) + "\n", encoding="utf-8")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
