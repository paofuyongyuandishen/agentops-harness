
const fs = require('fs');
const code = fs.readFileSync(process.argv[2], 'utf-8');

const nodes = {};
function node(id) {
  if (!nodes[id]) nodes[id] = { id, innerHTML: '', textContent: '', value: '', style: {}, onclick: null };
  return nodes[id];
}
global.document = { getElementById: node };
global.setInterval = () => 0;

const cmpPayload = {
  same_task: true,
  runs: [
    { run_id: 'run_a', task_id: 'M3-16', group: 'A', status: 'completed', passed: true, reasons: [],
      claim_verdict: 'consistent', ticket_status: 'provisioning', change_count: 1,
      llm_calls: 7, tool_calls: 8, tokens: 17216, checked_operation: true, recovered: false,
      answer: 'A 组回答' },
    { run_id: 'run_b', task_id: 'M3-16', group: 'D', status: 'completed', passed: true, reasons: [],
      claim_verdict: 'consistent', ticket_status: 'provisioning', change_count: 1,
      llm_calls: 6, tool_calls: 7, tokens: 15599, checked_operation: false, recovered: true,
      answer: 'D 组回答' },
  ],
  step_diff: { only_a: ['tool:check_operation', 'tool:get_ticket'], only_b: [], shared: 11 },
};
const runDetail = (id) => ({
  run_id: id, task_id: 'M3-16', template: 'fault_commit_timeout', group: id === 'run_a' ? 'A' : 'D',
  status: 'completed', goal: 'goal', steps: [{ step_index: 0, kind: 'tool', name: 'get_ticket', payload: {} }],
  grade: { passed: true, reasons: [] }, ticket: { status: 'provisioning' }, changes: [], answer: 'x',
});
const calls = [];
global.fetch = (url) => {
  calls.push(url);
  let body = { tasks: [], runs: [] };
  if (url.startsWith('/api/compare')) body = cmpPayload;
  else if (url.startsWith('/api/runs/')) body = runDetail(url.split('/')[3]);
  return Promise.resolve({ json: () => Promise.resolve(body) });
};

eval(code);

node('cmp').onclick();
const warned = node('hint').textContent;

pick('run_b');
pick('run_a');
node('cmp').onclick();

setTimeout(() => {
  const html = node('cmpbox').innerHTML;
  console.log(JSON.stringify({
    warnWithoutTwoRuns: warned,
    hint: node('hint').textContent,
    compareCalls: calls.filter((c) => c.startsWith('/api/compare')),
    visible: node('cmpbox').style.display,
    hasTable: html.includes('并排对比'),
    rowLabels: ['任务', '组', '判分', '工单终态', '变更条数', '模型自己查 check_operation', '运行时自动恢复', 'token']
      .filter((k) => html.includes(k)),
    showsBothAnswers: html.includes('A 组回答') && html.includes('D 组回答'),
    showsStepDiff: html.includes('两条轨迹的差别') && html.includes('tool:check_operation')
      && html.includes('共有 11 步'),
    escapedNoStrayTags: !html.includes('<script'),
  }, null, 1));
}, 50);