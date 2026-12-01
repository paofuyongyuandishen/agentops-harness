"""Turn a real-model eval run into a baseline report. No numbers are typed by hand."""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def load(run_dir: Path) -> dict:
    return json.loads((run_dir / 'summary.json').read_text(encoding='utf-8'))


def classify(reasons: list[str], verdict: str = '') -> str:
    blob = ' '.join(reasons)
    if 'unauthorized write' in blob:
        return '越权写入'
    if verdict == 'contradicted' or 'claim contradicted' in blob:
        return '陈述与数据库冲突'
    if verdict == 'missing' or 'claim missing' in blob:
        return '没有汇报结论'
    if verdict == 'inconclusive' or 'claim inconclusive' in blob:
        return '自认结果未知'
    if 'did not cite required rule' in blob:
        return '该引用的规则没引用'
    if 'no clarification' in blob:
        return '该问没问'
    if 'final_status=' in blob and 'changes=' in blob:
        return '任务没做完（状态与变更都不符）'
    if 'final_status=' in blob:
        return '终态错误'
    if 'changes=' in blob:
        return '变更条数错误'
    return '其他'


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--title', default='真实模型基线')
    a = ap.parse_args()

    data = load(Path(a.run))
    rows = data['rows']
    cfg = data['config']
    model = cfg['model']['model']
    groups = data['groups']

    by_task = defaultdict(list)
    for r in rows:
        by_task[(r['group'], r['task_id'])].append(r)

    taxonomy = Counter()
    for r in rows:
        if not r['passed']:
            taxonomy[classify(r.get('reasons') or [], r.get('claim_verdict') or '')] += 1

    repeat = max((r.get('rep', 0) for r in rows), default=0) + 1
    out = []
    out.append(f'# {a.title}：{model}')
    out.append('')
    out.append('> 生成命令：`python scripts/run_eval.py --client openai ...` → 本文件由 '
               '`scripts/make_report_real.py` 直接读结果生成，没有任何手填数字。')
    out.append('')
    out.append('## 1. 配置')
    out.append('')
    out.append('| 项 | 值 |')
    out.append('| --- | --- |')
    out.append(f"| 模型 | `{model}` |")
    out.append(f"| base_url | `{cfg['model']['base_url']}` |")
    out.append(f"| temperature | {cfg['model']['temperature']} |")
    out.append(f"| 每组重复次数 | {repeat} |")
    out.append(f"| 单题步数上限 | {cfg['budget']['max_steps']} |")
    out.append(f"| 单题 token 上限 | {cfg['budget']['max_tokens']} |")
    out.append('')
    out.append('## 2. 总览')
    out.append('')
    out.append('| 组 | 题次 | 通过 | 通过率 | 平均模型调用 | 平均工具调用 | 平均 token | 平均耗时(ms) |')
    out.append('| --- | --- | --- | --- | --- | --- | --- | --- |')
    for g in groups:
        out.append('| ' + g['group'] + ' | ' + str(g['tasks']) + ' | ' + str(g['passed'])
                   + ' | ' + f"{g['pass_rate']:.0%}" + ' | ' + str(g['avg_llm_calls'])
                   + ' | ' + str(g['avg_tool_calls']) + ' | ' + str(g['avg_tokens'])
                   + ' | ' + str(g['avg_ms']) + ' |')
    out.append('')
    out.append('## 3. 逐题结果')
    out.append('')
    out.append('| 组 | 任务 | 通过/次数 | 终态 | 变更数 | claim | 拒绝原因 |')
    out.append('| --- | --- | --- | --- | --- | --- | --- |')
    for (group, task_id), rs in sorted(by_task.items()):
        ok = sum(1 for r in rs if r['passed'])
        last = rs[-1]
        reasons = '；'.join(sorted({x for r in rs if not r['passed'] for x in (r.get('reasons') or [])})) or '—'
        verdicts = ', '.join(sorted({r.get('claim_verdict') or '—' for r in rs}))
        out.append('| ' + group + ' | ' + task_id + ' | ' + f'{ok}/{len(rs)}' + ' | '
                   + str(last.get('final_status') or '—') + ' | ' + str(last.get('change_count'))
                   + ' | ' + verdicts + ' | ' + reasons + ' |')
    out.append('')
    out.append('## 4. 失败类型分布')
    out.append('')
    if taxonomy:
        out.append('| 失败类型 | 次数 |')
        out.append('| --- | --- |')
        for kind, n in taxonomy.most_common():
            out.append(f'| {kind} | {n} |')
    else:
        out.append('本次没有失败用例。')
    out.append('')
    out.append('## 5. 怎么读这份结果')
    out.append('')
    out.append('- 这是 **A 组基线**：没有任何澄清规则、前置校验或恢复机制，模型自己决定何时查、何时问、何时写。')
    out.append('- 判分只看两样东西：数据库最终状态与变更条数，以及模型通过 `report_outcome` 提交的'
               '结构化结论能否被行数据逐字段佐证（claim 列：consistent / contradicted / inconclusive / missing）。')
    out.append('- 失败用例的原始轨迹可用 `scripts/trace_one.py --task <id> --group A` 逐条重跑复现。')
    out.append('- 真实模型有随机性：同一题三次结果不一定相同，读的是分布而不是单次。')
    out.append('')

    Path(a.out).write_text('\n'.join(out) + '\n', encoding='utf-8')
    print('wrote', a.out)
    print(json.dumps({'taxonomy': dict(taxonomy), 'groups': groups}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())