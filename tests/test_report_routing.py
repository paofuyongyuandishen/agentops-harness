import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _row(task_id, passed, tokens_in, tokens_out, llm, tools, group='A', rep=0):
    return {'task_id': task_id, 'group': group, 'rep': rep, 'passed': passed,
            'tokens_in': tokens_in, 'tokens_out': tokens_out, 'llm_calls': llm,
            'tool_calls': tools, 'duration_ms': 1000, 'claim_verdict': 'consistent',
            'reasons': [], 'template': 'normal_advance', 'split': 'dev'}


def _summary(rows, model, cap=1200):
    return {'config': {'model': {'model': model, 'max_output_tokens': cap},
                       'budget': {'max_steps': 16, 'max_tool_calls': 12,
                                  'max_wall_seconds': 180.0, 'max_tokens': 120000}},
            'groups': [{'group': 'A'}], 'rows': rows}


def _write(tmp_path, name, rows, model, cap=1200):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'summary.json').write_text(json.dumps(_summary(rows, model, cap)), encoding='utf-8')
    return d


def _steps_db(run_dir, model_calls):
    """A per-run database holding only what the cap counter reads: llm steps.

    ``model_calls`` is a list of (tokens_out, has_output) pairs."""
    db_dir = run_dir / '_db'
    db_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_dir / 'T-1_A_0.sqlite')
    con.execute('create table steps (payload text, tokens_out integer, kind text)')
    for tokens_out, has_output in model_calls:
        payload = json.dumps({'content': '答案' if has_output else '',
                              'tool_calls': [{'name': 'get_ticket'}] if has_output else []})
        con.execute('insert into steps values (?, ?, ?)', (payload, tokens_out, 'llm'))
    con.commit()
    con.close()
    return run_dir


def _report(tmp_path, cheap, dear):
    out = tmp_path / 'routing.md'
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'make_report_routing.py'),
                           '--cheap', str(cheap), '--dear', str(dear),
                           '--out', str(out)],
                          capture_output=True, text=True, encoding='utf-8')
    assert proc.returncode == 0, proc.stderr
    return out.read_text(encoding='utf-8')


def test_report_states_that_the_dear_model_bought_nothing(tmp_path):
    cheap = _write(tmp_path, 'cheap', [_row('T-1', True, 1000, 100, 5, 6),
                                       _row('T-2', True, 1000, 100, 5, 6)], 'small')
    dear = _write(tmp_path, 'dear', [_row('T-1', True, 4000, 400, 4, 5),
                                      _row('T-2', True, 4000, 400, 4, 5)], 'big')
    text = _report(tmp_path, cheap, dear)
    assert 'small vs big' in text
    assert '2/2 | 2/2' in text
    assert '贵模型没换来任何额外的通过' in text
    assert '4.00x' in text


def test_report_lists_the_tasks_where_only_one_model_passed(tmp_path):
    cheap = _write(tmp_path, 'cheap', [_row('T-1', True, 1000, 100, 5, 6),
                                       _row('T-2', False, 900, 90, 8, 12)], 'small')
    dear = _write(tmp_path, 'dear', [_row('T-1', True, 4000, 400, 4, 5),
                                      _row('T-2', True, 3000, 300, 6, 7)], 'big')
    text = _report(tmp_path, cheap, dear)
    assert '只有一边过 1 道' in text
    assert '需要升级：T-2' in text
    assert '升级反而更差：无' in text


def test_report_counts_replies_that_hit_the_output_cap(tmp_path):
    # The whole reason this report exists: a capped reply is not a model error, and the reader
    # must be able to see how often the cap, not the model, decided the outcome.
    cheap = _write(tmp_path, 'cheap', [_row('T-1', True, 1000, 100, 5, 6)], 'small', cap=1200)
    dear = _write(tmp_path, 'dear', [_row('T-1', False, 900, 3600, 3, 4)], 'big', cap=1200)
    _steps_db(cheap, [(100, True), (120, True)])
    _steps_db(dear, [(1200, False), (1200, False), (300, True)])
    text = _report(tmp_path, cheap, dear)
    assert '## 2b. 输出预算有没有变成变量' in text
    assert '| `big` | 3 | 2 | 2 |' in text
    assert '| `small` | 2 | 0 | 0 |' in text


def test_a_bigger_budget_rerun_is_its_own_section(tmp_path):
    cheap = _write(tmp_path, 'cheap', [_row('T-1', False, 1000, 100, 5, 6)], 'small', cap=1200)
    dear = _write(tmp_path, 'dear', [_row('T-1', False, 900, 1200, 3, 4)], 'big', cap=1200)
    cheap_rerun = _write(tmp_path, 'cheap6k', [_row('T-1', True, 1000, 100, 5, 6)], 'small', cap=6000)
    dear_rerun = _write(tmp_path, 'dear6k', [_row('T-1', True, 900, 400, 3, 4)], 'big', cap=6000)
    out = tmp_path / 'routing.md'
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'make_report_routing.py'),
                           '--cheap', str(cheap), '--dear', str(dear),
                           '--rerun-cheap', str(cheap_rerun), '--rerun-dear', str(dear_rerun),
                           '--out', str(out)], capture_output=True, text=True, encoding='utf-8')
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding='utf-8')
    assert '## 2c. 把输出预算放大之后重跑' in text
    # Both rerun rows must be on the same cap, otherwise the section repeats the mistake.
    assert '| big | 6000 | 1/1 |' in text
    assert '| small | 6000 | 1/1 |' in text
    assert '跨模型结论都该以这一节为准' in text


def test_cost_is_a_formula_not_a_constant(tmp_path):
    cheap = _write(tmp_path, 'cheap', [_row('T-1', True, 1000000, 1000000, 5, 6)], 'small')
    dear = _write(tmp_path, 'dear', [_row('T-1', True, 1000000, 1000000, 5, 6)], 'big')
    text = _report(tmp_path, cheap, dear)
    assert 'cost = tokens_in / 1e6 * 输入单价 + tokens_out / 1e6 * 输出单价' in text
    assert '= 0.7000' in text

def test_section_four_quotes_the_fair_rerun_not_the_capped_one(tmp_path):
    # The old §4 read §2 and concluded "the dear model bought nothing" from 147/150 vs
    # 127/150 -- numbers that were an artifact of the 1,200-token reply cap. Once the two
    # models are compared under one budget, the conclusion has to come from there.
    cheap = _write(tmp_path, 'cheap', [_row('T-1', True, 1000, 100, 5, 6)], 'small', cap=1200)
    dear = _write(tmp_path, 'dear', [_row('T-1', False, 900, 1200, 3, 4)], 'big', cap=1200)
    cheap_rerun = _write(tmp_path, 'cheap6k', [_row('T-1', False, 1000, 100, 5, 6),
                                               _row('T-2', False, 1000, 100, 5, 6)], 'small', cap=6000)
    dear_rerun = _write(tmp_path, 'dear6k', [_row('T-1', True, 900, 400, 3, 4),
                                             _row('T-2', True, 900, 400, 3, 4)], 'big', cap=6000)
    out = tmp_path / 'routing.md'
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'make_report_routing.py'),
                           '--cheap', str(cheap), '--dear', str(dear),
                           '--rerun-cheap', str(cheap_rerun), '--rerun-dear', str(dear_rerun),
                           '--out', str(out)], capture_output=True, text=True, encoding='utf-8')
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding='utf-8')
    section = text.split('## 4. 路由能省多少')[1].split('## 5.')[0]
    assert '通过 0/2' in section and '通过 2/2' in section
    assert '贵模型多通过 2 题次' in section
    # And it must say out loud which numbers not to use.
    assert '不要拿来下结论' in section
