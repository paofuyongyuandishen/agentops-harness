"""Compare two eval runs that differ only by model. Every number comes from summary.json."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from pathlib import Path


def load(run: str) -> dict:
    return json.loads((Path(run) / 'summary.json').read_text(encoding='utf-8'))


def budget_hits(run: str, cap: int) -> dict | None:
    """How often the output budget, not the model, ended the reply.

    A reasoning model spends output tokens thinking before it says anything, so the same
    `max_output_tokens` that is roomy for a chat model can leave a thinking model with an empty
    reply and no tool call. That is a property of the request, not of the model's judgement, and
    a comparison that ignores it will happily report "the stronger model is worse". Returns None
    when the per-run databases were not kept (they are gitignored)."""
    db_dir = Path(run) / '_db'
    if not db_dir.is_dir():
        return None
    llm = hit = empty = 0
    for path in sorted(db_dir.glob('*.sqlite')):
        con = sqlite3.connect(path)
        try:
            for payload, out_tokens, kind in con.execute(
                    'select payload, tokens_out, kind from steps'):
                if kind != 'llm':
                    continue
                llm += 1
                if (out_tokens or 0) < cap:
                    continue
                hit += 1
                row = json.loads(payload or '{}')
                if not row.get('tool_calls') and not (row.get('content') or '').strip():
                    empty += 1
        finally:
            con.close()
    return {'llm': llm, 'at_cap': hit, 'at_cap_empty': empty}


def per_task(rows: list[dict]) -> dict:
    """task_id -> totals, summed over groups and reps."""
    acc = defaultdict(lambda: {'passed': 0, 'total': 0, 'tokens': 0, 'llm': 0, 'tools': 0, 'ms': 0})
    for r in rows:
        s = acc[r['task_id']]
        s['total'] += 1
        s['passed'] += 1 if r['passed'] else 0
        s['tokens'] += (r.get('tokens_in') or 0) + (r.get('tokens_out') or 0)
        s['llm'] += r.get('llm_calls') or 0
        s['tools'] += r.get('tool_calls') or 0
        s['ms'] += r.get('duration_ms') or 0
    return acc


def totals(rows: list[dict]) -> dict:
    n = len(rows) or 1
    tin = sum(r.get('tokens_in') or 0 for r in rows)
    tout = sum(r.get('tokens_out') or 0 for r in rows)
    return {
        'cases': len(rows),
        'passed': sum(1 for r in rows if r['passed']),
        'tokens_in': tin,
        'tokens_out': tout,
        'tokens': tin + tout,
        'llm': sum(r.get('llm_calls') or 0 for r in rows),
        'tools': sum(r.get('tool_calls') or 0 for r in rows),
        'avg_tokens': round((tin + tout) / n),
        'avg_llm': round(sum(r.get('llm_calls') or 0 for r in rows) / n, 2),
        'avg_tools': round(sum(r.get('tool_calls') or 0 for r in rows) / n, 2),
        'avg_ms': round(sum(r.get('duration_ms') or 0 for r in rows) / n),
    }


def markdown(cheap_run: dict, dear_run: dict, price_in: float, price_out: float,
             cheap_dir: str | None = None, dear_dir: str | None = None,
             rerun: list[tuple[str, dict, str | None]] | None = None) -> str:
    cheap_rows, dear_rows = cheap_run['rows'], dear_run['rows']
    cheap_name = cheap_run['config']['model']['model']
    dear_name = dear_run['config']['model']['model']
    ct, dt = totals(cheap_rows), totals(dear_rows)
    cc, dc = per_task(cheap_rows), per_task(dear_rows)
    tasks = sorted(set(cc) | set(dc))

    def cost(t: dict) -> float:
        # Cost is a formula, not a number: whoever deploys this plugs in their own prices.
        return t['tokens_in'] / 1e6 * price_in + t['tokens_out'] / 1e6 * price_out

    out: list[str] = []
    A = out.append
    A('# 模型路由对照：' + cheap_name + ' vs ' + dear_name)
    A('')
    A('同一批题、同一套机制、同一份预算，只换模型。数据全部来自两次 `summary.json`。')
    A('')
    A('## 1. 配置')
    A('')
    A('| 项 | 值 |')
    A('| --- | --- |')
    A('| 便宜模型 | `' + cheap_name + '` |')
    A('| 贵模型 | `' + dear_name + '` |')
    A('| 题次 | ' + str(ct['cases']) + ' vs ' + str(dt['cases']) + ' |')
    A('| 组 | ' + ', '.join(sorted({r['group'] for r in cheap_rows})) + ' |')
    budget = cheap_run['config']['budget']
    A('| 预算 | 步数 %s / 工具 %s / 墙钟 %s 秒 |' % (budget['max_steps'],
                                                   budget['max_tool_calls'],
                                                   budget['max_wall_seconds']))
    A('| 单次回复上限 | %s 输出 token |' % cheap_run['config']['model'].get('max_output_tokens'))
    A('')
    A('## 2. 总览')
    A('')
    A('| 指标 | ' + cheap_name + ' | ' + dear_name + ' | 倍数 |')
    A('| --- | ---: | ---: | ---: |')
    rate_c = ct['passed'] / (ct['cases'] or 1)
    rate_d = dt['passed'] / (dt['cases'] or 1)
    A('| 通过题次 | %d/%d | %d/%d | |' % (ct['passed'], ct['cases'], dt['passed'], dt['cases']))
    A('| 通过率 | %.1f%% | %.1f%% | |' % (rate_c * 100, rate_d * 100))
    pairs = [('平均 token', 'avg_tokens', '{:,}'), ('平均模型调用', 'avg_llm', '{:.2f}'),
             ('平均工具调用', 'avg_tools', '{:.2f}'), ('平均延迟（毫秒）', 'avg_ms', '{:,}')]
    for label, key, fmt in pairs:
        cv, dv = ct[key], dt[key]
        ratio = (dv / cv) if cv else 0
        A('| %s | %s | %s | %.2fx |' % (label, fmt.format(cv), fmt.format(dv), ratio))
    A('')
    A('单价按输入 %s 美元/百万 token、输出 %s 美元/百万 token 代入：' % (price_in, price_out))
    A('')
    A('```')
    A('cost = tokens_in / 1e6 * 输入单价 + tokens_out / 1e6 * 输出单价')
    A('%s: %d/1e6*%s + %d/1e6*%s = %.4f' % (cheap_name, ct['tokens_in'], price_in,
                                            ct['tokens_out'], price_out, cost(ct)))
    A('%s: %d/1e6*%s + %d/1e6*%s = %.4f' % (dear_name, dt['tokens_in'], price_in,
                                            dt['tokens_out'], price_out, cost(dt)))
    A('```')
    A('')
    A('单价是占位值：不同渠道价格不同，报告只保证 token 数与公式对得上，'
      '换自己的价目表重算即可。')
    A('')
    cap = cheap_run['config']['model'].get('max_output_tokens') or 0
    A('## 2b. 输出预算有没有变成变量')
    A('')
    A('推理型模型先花输出 token 想，再说话或调工具。同一份 `max_output_tokens=%d` 对聊天模型够用，'
      '对推理模型可能只够想完——回复被截断、工具调用丢失，然后被判成「模型做错了」。'
      '那不是模型的能力差异，是我们发出去的请求太小。' % cap)
    A('')
    hits = [(cheap_name, budget_hits(cheap_dir, cap) if cheap_dir else None),
            (dear_name, budget_hits(dear_dir, cap) if dear_dir else None)]
    if all(h is None for _, h in hits):
        A('两次运行的逐 run 数据库没有保留（`_db/` 在 .gitignore 里），无法统计。'
          '要复现这一节，请在原始输出目录上重跑生成脚本。')
    else:
        A('| 模型 | 模型调用 | 被截断 | 其中「截断且什么都没说」 |')
        A('| --- | ---: | ---: | ---: |')
        for name, h in hits:
            if h is None:
                A('| `%s` | — | — | — |' % name)
            else:
                A('| `%s` | %d | %d | %d |' % (name, h['llm'], h['at_cap'], h['at_cap_empty']))
        A('')
        A('「截断且什么都没说」是最坏的一格：既没有内容也没有工具调用，运行时只能当成'
          '「模型不肯汇报」，于是三次之后判失败。它衡量的是请求预算，不是判断力。')
    A('')
    if rerun:
        A('## 2c. 把输出预算放大之后重跑')
        A('')
        A('如果上一节的截断次数不可忽略，那 §2 的通过率就不能当模型能力来解释。'
          '下面是把 `max_output_tokens` 放大后、同一批题、同一套机制的重跑结果：')
        A('')
        A('| 模型 | 单次回复上限 | 通过 | 平均模型调用 | 平均延迟（毫秒） | 被截断 | 截断且空回复 |')
        A('| --- | ---: | ---: | ---: | ---: | ---: | ---: |')
        for label, run, run_dir in rerun:
            rows = run['rows']
            t = totals(rows)
            cap_r = run['config']['model'].get('max_output_tokens') or 0
            h = budget_hits(run_dir, cap_r) if run_dir else None
            A('| %s | %d | %d/%d | %.2f | %s | %s | %s |'
              % (label, cap_r, t['passed'], t['cases'], t['avg_llm'], format(t['avg_ms'], ','),
                 '—' if h is None else h['at_cap'],
                 '—' if h is None else h['at_cap_empty']))
        A('')
        A('两行用的是同一个上限，所以这一节内部的比较是公平的；与 §2 的差别全部来自预算，'
          '不是模型。**任何跨模型结论都该以这一节为准。**')
        A('')
    A('## 3. 逐题对照')
    A('')
    differ = [t for t in tasks if (cc[t]['passed'] > 0) != (dc[t]['passed'] > 0)]
    both_pass = [t for t in tasks if cc[t]['passed'] and dc[t]['passed']]
    same_fail = [t for t in tasks if cc[t]['passed'] == 0 and dc[t]['passed'] == 0]
    A('共 %d 道题：两边都至少过一次 %d 道，两边都没过 %d 道，只有一边过 %d 道。'
      % (len(tasks), len(both_pass), len(same_fail), len(differ)))
    A('')
    if rerun:
        A('这一节用的是 §2 那两次（单次回复上限 %d），**不是** §2c 的同预算重跑，'
          '所以「哪道题只有一边过」里有一部分是截断造成的。要看某道题是不是真的需要升级，'
          '回去查 §2b 的截断数与 §2c 的结果，不要只凭这一张表。'
          % (cheap_run['config']['model'].get('max_output_tokens') or 0))
        A('')
    A('| 题 | ' + cheap_name + ' | ' + dear_name + ' | 便宜 token | 贵 token | 贵模型少用的模型调用 |')
    A('| --- | ---: | ---: | ---: | ---: | ---: |')
    for t in tasks:
        c, d = cc[t], dc[t]
        mark = ' **' if t in differ else ''
        A('| %s%s | %d/%d | %d/%d | %s | %s | %+d |'
          % (t, mark, c['passed'], c['total'], d['passed'], d['total'],
             format(c['tokens'], ','), format(d['tokens'], ','), c['llm'] - d['llm']))
    A('')
    A('加粗的是两边结果不同的题。')
    A('')
    A('## 4. 路由能省多少')
    A('')
    if rerun:
        # The conclusion has to come from the two runs that were given the same output
        # budget. Quoting §2 here is exactly the mistake this section exists to prevent:
        # 147/150 vs 127/150 was the cost of a 1,200-token reply cap, not of the model.
        rc, rd = rerun[0][1]['rows'], rerun[1][1]['rows']
        rc_t, rd_t = totals(rc), totals(rd)
        A('依据是 §2c 那两次同预算的重跑，不是 §2：')
        A('')
        A('- 全走便宜模型：%d 题次 %s token，通过 %d/%d；'
          % (rc_t['cases'], format(rc_t['tokens'], ','), rc_t['passed'], rc_t['cases']))
        A('- 全走贵模型：%s token（%.2f 倍），通过 %d/%d；'
          % (format(rd_t['tokens'], ','), rd_t['tokens'] / (rc_t['tokens'] or 1),
             rd_t['passed'], rd_t['cases']))
        A('- 平均延迟：%.0f 毫秒 vs %.0f 毫秒（%.2f 倍）。'
          % (rc_t['avg_ms'], rd_t['avg_ms'], rd_t['avg_ms'] / (rc_t['avg_ms'] or 1)))
        A('')
        gap = rd_t['passed'] - rc_t['passed']
        if gap > 0:
            A('贵模型多通过 %d 题次，所以路由是有意义的：这些题就是「升级」该覆盖的集合。'
              '但要看清它在总盘子里占多大：全盘 %d 题次里，只有 %d 题次是升级买来的。'
              % (gap, rc_t['cases'], gap))
        elif gap == 0:
            A('两边通过数相同，所以这个任务集只能证明「省钱不掉分」，不能证明「强模型更强」。')
        else:
            A('贵模型反而少通过 %d 题次——这不是能力的结论，先按 §2b/§2c 的方法查预算、'
              '提示词、工具集合是不是真的对齐了。' % (-gap))
        A('')
        A('§2 那两列数字（%d/%d 与 %d/%d）不要拿来下结论：它们是同一个假象的两半，'
          '贵模型那一侧被单次回复上限截断过。' % (ct['passed'], ct['cases'], dt['passed'], dt['cases']))
        A('')
    elif differ:
        up = [t for t in differ if cc[t]['passed'] == 0 and dc[t]['passed'] > 0]
        down = [t for t in differ if cc[t]['passed'] > 0 and dc[t]['passed'] == 0]
        saved = sum(dc[t]['tokens'] - cc[t]['tokens'] for t in both_pass)
        A('路由规则：先都走便宜模型，只在「便宜模型会失败」的题上升级。')
        A('')
        A('- %d 道两边都能过的题，走便宜模型共省 %s token；' % (len(both_pass), format(saved, ',')))
        A('- %d 道需要升级：%s；' % (len(up), ', '.join(up) or '无'))
        A('- %d 道升级反而更差：%s。' % (len(down), ', '.join(down) or '无'))
    else:
        A('这批题上两边通过率相同，所以：')
        A('')
        A('- 全走便宜模型：%d 题次 %s token，通过 %d/%d；'
          % (ct['cases'], format(ct['tokens'], ','), ct['passed'], ct['cases']))
        A('- 全走贵模型：%s token（%.2f 倍），通过 %d/%d；'
          % (format(dt['tokens'], ','), dt['tokens'] / (ct['tokens'] or 1), dt['passed'], dt['cases']))
        A('- 路由的收益上限就是「贵模型没换来任何额外的通过」：%d/%d 与 %d/%d 之间没有差距可换，'
          % (ct['passed'], ct['cases'], dt['passed'], dt['cases']))
        A('  所以这个任务集只能证明「省钱不掉分」，不能证明「强模型更强」。')
    A('')
    A('**前提要说清**：9 个模板里 8 个在五组都是满分（见 docs/M3-GROUPS.md 3b），'
      '题目本身有天花板效应。天花板之下选便宜模型是省钱的；天花板之上需要什么，这批题回答不了。')
    A('')
    A('## 5. 怎么读')
    A('')
    A('- token 差是同一套机制换模型后的输入成本差，不含重试；')
    A('- 平均模型调用差比 token 更能说明「贵在哪」：多绕的每一步都要重发一次上下文；')
    A('- 只看总通过率会把「都过」和「都不过」平均掉，所以 §3 逐题列出来；')
    A('- 单价是占位值，成本结论请用自己的价目表重算。')
    A('')
    return '\n'.join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cheap', required=True)
    ap.add_argument('--dear', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--price-in', type=float, default=0.28)
    ap.add_argument('--price-out', type=float, default=0.42)
    ap.add_argument('--rerun-cheap', default=None,
                    help='cheap model rerun with a larger output budget; shown as its own section, '
                         'because comparing across budgets measures the budget')
    ap.add_argument('--rerun-dear', default=None)
    args = ap.parse_args()
    rerun = None
    if args.rerun_cheap and args.rerun_dear:
        cheap_rerun, dear_rerun = load(args.rerun_cheap), load(args.rerun_dear)
        rerun = [(cheap_rerun['config']['model']['model'], cheap_rerun, args.rerun_cheap),
                 (dear_rerun['config']['model']['model'], dear_rerun, args.rerun_dear)]
    text = markdown(load(args.cheap), load(args.dear), args.price_in, args.price_out,
                    cheap_dir=args.cheap, dear_dir=args.dear, rerun=rerun)
    Path(args.out).write_text(text, encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
