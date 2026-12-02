"""A thin web layer over the runtime: start a run, watch its trace, answer, confirm.

Every run gets its own database file, because a run resets the world to the fixture
snapshot before it starts. Sharing one file would mean the second run wipes the first
run's evidence -- exactly the evidence this project exists to show.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .config import Budget, load_settings
from .grader import grade
from .llm import OpenAICompatClient
from .runtime import AgentRuntime, RunOutcome, TraceStep
from .scripted_runner import PendingAwareScriptedClient, attach_issued_hook
from .store import Store
from .tasks import fixture_path, load_tasks

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Overridable so tests never write into the same folder a demo reads from.
RUNS_DIR = Path(os.environ.get("AGENTOPS_WEB_RUNS") or PROJECT_ROOT / "runs" / "web")
TASK_FILES = (PROJECT_ROOT / "fixtures" / "tasks_kickoff.json",
              PROJECT_ROOT / "fixtures" / "tasks_m3.json")
SCRIPTS = PROJECT_ROOT / "fixtures" / "scripts_kickoff.json"

_tasks_cache: dict[str, object] | None = None
_locks: dict[str, threading.Lock] = {}


def _tasks() -> dict:
    global _tasks_cache
    if _tasks_cache is None:
        merged: dict = {}
        for path in TASK_FILES:
            if path.exists():
                merged.update({t.task_id: t for t in load_tasks(path)})
        _tasks_cache = merged
    return _tasks_cache


def _db_path(run_id: str) -> Path:
    return RUNS_DIR / f"{run_id}.sqlite"


def _open(run_id: str) -> Store:
    store = Store(_db_path(run_id))
    store.ensure_schema()
    return store


def _meta_path(run_id: str) -> Path:
    return RUNS_DIR / f"{run_id}.json"


def _write_meta(run_id: str, meta: dict) -> None:
    """The run row cannot hold this: the runtime rewrites its own row on start."""
    _meta_path(run_id).write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                  encoding="utf-8")


def _read_meta(run_id: str) -> dict:
    path = _meta_path(run_id)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _scripts() -> dict:
    return json.loads(SCRIPTS.read_text(encoding="utf-8"))


def _make_client(task, mode: str, snap: dict | None = None):
    """Same model wiring as the eval CLI, so the page shows what the reports measure."""
    settings = load_settings()
    if mode == "scripted":
        entry = _scripts().get(task.task_id)
        if entry is None:
            raise HTTPException(400, f"任务 {task.task_id} 没有脚本化响应，无法用 scripted 模式")
        done = 0
        if snap:
            done = len([s for s in snap.get("steps") or [] if s.get("kind") == "llm"])
        return PendingAwareScriptedClient(entry, start_index=done)
    return OpenAICompatClient(settings.model)


def _outcome_of(snap: dict) -> RunOutcome:
    steps = [TraceStep(index=int(s.get("step_index", 0)), kind=s.get("kind", ""),
                        name=s.get("name"), payload=s.get("payload") or {},
                        latency_ms=int(s.get("latency_ms") or 0),
                        error_class=s.get("error_class"),
                        tokens_in=int(s.get("tokens_in") or 0),
                        tokens_out=int(s.get("tokens_out") or 0))
             for s in snap.get("steps") or []]
    st = snap.get("state") or {}
    return RunOutcome(run_id=snap["run_id"], task_id=snap["task_id"], group=snap["group"],
                      status=snap["status"], answer=snap.get("answer"), steps=steps,
                      tokens_in=st.get("tokens_in", 0) or 0,
                      tokens_out=st.get("tokens_out", 0) or 0,
                      llm_calls=st.get("llm_calls", 0) or 0,
                      tool_calls=st.get("tool_calls", 0) or 0,
                      confirmations=st.get("confirmations", 0) or 0,
                      clarifications=st.get("clarifications", 0) or 0,
                      violations=st.get("violations") or [],
                      claim=st.get("claim"))


def _spawn(run_id: str, runtime: AgentRuntime, resume: bool) -> None:
    lock = _locks.setdefault(run_id, threading.Lock())

    def work() -> None:
        with lock:
            try:
                if resume:
                    runtime.resume_run()
                else:
                    runtime.run()
            except BaseException as exc:  # the run must leave a record, not vanish
                runtime.status = "failed"
                runtime.answer = f"运行异常：{type(exc).__name__}: {exc}"
                runtime._persist()

    threading.Thread(target=work, daemon=True).start()


class RunIn(BaseModel):
    task_id: str
    group: str = "A"
    mode: str = "real"


class InputIn(BaseModel):
    answer: str | None = None
    decision: str | None = None


app = FastAPI(title="AgentOps Harness")


@app.get("/api/tasks")
def list_tasks() -> dict:
    return {"tasks": [{"task_id": t.task_id, "template": t.template, "goal": t.goal,
                       "ticket_id": t.ticket_id, "split": t.split,
                       "expected": t.expected.__dict__}
                      for t in _tasks().values()]}


@app.post("/api/runs")
def start_run(body: RunIn) -> dict:
    task = _tasks().get(body.task_id)
    if task is None:
        raise HTTPException(404, f"没有任务 {body.task_id}")
    group = body.group.upper()
    if group not in ("A", "B", "C", "D", "E"):
        raise HTTPException(400, "group 必须是 A/B/C/D/E")
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    store = _open(run_id)
    store.load_fixture(fixture_path(task, PROJECT_ROOT), reset=True)
    settings = load_settings()
    client = _make_client(task, body.mode)
    runtime = AgentRuntime(store, client, task, group=group, run_id=run_id, durable=True)
    if isinstance(client, PendingAwareScriptedClient):
        attach_issued_hook(runtime, client)
    _write_meta(run_id, {"mode": body.mode, "task_id": task.task_id, "group": group,
                         "settings": settings.describe()})
    _spawn(run_id, runtime, resume=False)
    return {"run_id": run_id, "status": "running"}


@app.get("/api/runs")
def list_runs() -> dict:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for path in sorted(RUNS_DIR.glob("*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True):
        run_id = path.stem
        store = _open(run_id)
        snap = store.load_state(run_id)
        store.close()
        if snap:
            rows.append({"run_id": run_id, "task_id": snap["task_id"],
                         "group": snap["group"], "status": snap["status"],
                         "answer": (snap.get("answer") or "")[:80]})
    return {"runs": rows[:40]}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    if not _db_path(run_id).exists():
        raise HTTPException(404, "没有这个 run")
    store = _open(run_id)
    snap = store.load_state(run_id)
    if snap is None:
        store.close()
        raise HTTPException(404, "没有这个 run")
    row = store.get_run(run_id) or {}
    task = _tasks().get(snap["task_id"])
    ticket_id = task.ticket_id if task else ""
    state = store.snapshot_state(ticket_id) if ticket_id else {"record": None, "changes": []}
    outcome = _outcome_of(snap)
    graded = grade(store, task, outcome).as_row() if task else None
    store.close()
    return {"run_id": run_id, "task_id": snap["task_id"], "group": snap["group"],
            "status": snap["status"], "answer": snap.get("answer"),
            "pending": snap.get("pending"), "claim": (snap.get("state") or {}).get("claim"),
            "steps": snap.get("steps") or [], "grade": graded,
            "config": row.get("config") or {},
            "record": state.get("record"), "changes": state.get("changes") or [],
            "goal": task.goal if task else "",
            "template": task.template if task else "",
            "expected": task.expected.__dict__ if task else {}}


def _label(step: dict) -> str:
    name = step.get("name") or ""
    kind = step.get("kind") or ""
    err = step.get("error_class")
    return f"{kind}:{name}" + (f"!/{err}" if err else "")


def _diff_sequences(a: list[str], b: list[str]) -> dict:
    """What each run did that the other did not, keeping order.

    Told as a plain list of extras per side rather than an edit script: the question the
    demo answers is "why did these two end up the same place with different costs", and
    the answer is always a handful of steps one side took and the other did not.
    """
    n, m = len(a), len(b)
    lcs = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            lcs[i][j] = (lcs[i + 1][j + 1] + 1 if a[i] == b[j]
                         else max(lcs[i + 1][j], lcs[i][j + 1]))
    only_a: list[str] = []
    only_b: list[str] = []
    i = j = 0
    while i < n and j < m:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif lcs[i + 1][j] >= lcs[i][j + 1]:
            only_a.append(a[i])
            i += 1
        else:
            only_b.append(b[j])
            j += 1
    only_a.extend(a[i:])
    only_b.extend(b[j:])
    # shared counts the common steps once: n - len(only_a) == m - len(only_b) == LCS length.
    return {"only_a": only_a, "only_b": only_b, "shared": n - len(only_a)}


@app.get("/api/compare")
def compare(a: str, b: str) -> dict:
    """Two runs side by side.

    The demo has to switch between two traces of the same task and say what differed.
    Reading that out of two full traces by eye is exactly the step that goes wrong, so
    the comparison is computed here, from the same recorded state the grader reads.
    """
    out = []
    for run_id in (a, b):
        if not _db_path(run_id).exists():
            raise HTTPException(404, f"没有 run {run_id}")
        store = _open(run_id)
        snap = store.load_state(run_id)
        if snap is None:
            store.close()
            raise HTTPException(404, f"没有 run {run_id}")
        task = _tasks().get(snap["task_id"])
        ticket_id = task.ticket_id if task else ""
        state = store.snapshot_state(ticket_id) if ticket_id else {"record": None, "changes": []}
        graded = grade(store, task, _outcome_of(snap)).as_row() if task else {}
        store.close()
        st = snap.get("state") or {}
        steps = snap.get("steps") or []
        out.append({
            "run_id": run_id, "task_id": snap["task_id"], "group": snap["group"],
            "status": snap["status"], "passed": bool(graded.get("passed")),
            "reasons": graded.get("reasons") or [],
            "claim_verdict": graded.get("claim_verdict"),
            "record_status": (state.get("record") or {}).get("status"),
            "change_count": len(state.get("changes") or []),
            "llm_calls": st.get("llm_calls", 0) or 0,
            "tool_calls": st.get("tool_calls", 0) or 0,
            "tokens": (st.get("tokens_in", 0) or 0) + (st.get("tokens_out", 0) or 0),
            "checked_operation": any(s.get("kind") == "tool"
                                     and s.get("name") == "check_operation" for s in steps),
            "recovered": any(s.get("kind") == "state"
                             and str(s.get("name") or "").startswith("recovered_") for s in steps),
            "answer": (snap.get("answer") or "")[:200],
            "_seq": [_label(s) for s in steps],
        })
    same_task = out[0]["task_id"] == out[1]["task_id"]
    diff = _diff_sequences(out[0].pop("_seq"), out[1].pop("_seq")) if same_task else None
    for run in out:
        run.pop("_seq", None)
    return {"runs": out, "same_task": same_task, "step_diff": diff}

@app.post("/api/runs/{run_id}/input")
def submit_input(run_id: str, body: InputIn) -> dict:
    if not _db_path(run_id).exists():
        raise HTTPException(404, "没有这个 run")
    store = _open(run_id)
    snap = store.load_state(run_id)
    if snap is None:
        store.close()
        raise HTTPException(404, "没有这个 run")
    # The claim is what makes this endpoint safe to press twice: it is a single exclusive
    # take of the pending record, so exactly one request ever acts on one question. Reading
    # snap["pending"] and then deciding would let two people accept and decline at the same
    # moment, and the run would end in whichever state arrived last.
    pending = store.claim_pending(run_id)
    if not pending:
        store.close()
        raise HTTPException(409, "该 run 当前没有等待输入")
    task = _tasks().get(snap["task_id"])
    if task is None:
        store.close()
        missing = snap["task_id"]
        raise HTTPException(404, f"任务 {missing} 已不在任务集中")
    mode = _read_meta(run_id).get("mode", "real")
    client = _make_client(task, mode, snap)
    runtime = AgentRuntime.from_state(store, client, task, snap)
    if isinstance(client, PendingAwareScriptedClient):
        attach_issued_hook(runtime, client)
        if (snap.get("state") or {}).get("issued_operation"):
            client.note_issued((snap["state"]).get("issued_operation"))
    try:
        if pending.get("kind") == "ask_user":
            if not (body.answer or "").strip():
                raise HTTPException(400, "这个 run 在等一个回答，answer 不能为空")
            runtime.deliver_answer(body.answer.strip())
        else:
            if body.decision not in ("accept", "decline"):
                raise HTTPException(400, "这个 run 在等一个确认，decision 必须是 accept 或 decline")
            runtime.deliver_confirmation(body.decision)
    except (RuntimeError, HTTPException) as exc:
        # The decision was taken but not used: hand the question back so it can still be
        # answered. A rejection that eats the question is worse than no rejection.
        store.release_pending(run_id, pending, snap["status"])
        store.close()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(409, str(exc)) from exc
    runtime._persist()
    _spawn(run_id, runtime, resume=True)
    return {"run_id": run_id, "status": runtime.status}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def serve(host: str = "127.0.0.1", port: int = 8848, *,
          allow_public: bool = False) -> None:
    """Start the viewer on loopback unless somebody says otherwise, out loud.

    This page has no login and shows whole traces: every message, every tool argument,
    the state of the simulated world. Binding it to 0.0.0.0 by default would put that
    on whatever network the machine is attached to, and the failure would be silent --
    the page looks the same to whoever finds it.

    So a non-loopback host is refused rather than warned about: a warning in a log file
    is not a decision, and the container that needs 0.0.0.0 has to pass --allow-public.
    """
    if host not in _LOOPBACK and not allow_public:
        raise SystemExit(
            f"refusing to listen on {host}: the trace viewer has no authentication and"
            " shows full run traces. Use 127.0.0.1, or pass --allow-public if this is a"
            " container behind your own network boundary.")
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="info")


PAGE = r"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>AgentOps Harness</title>
<style>
body{font:14px/1.5 -apple-system,Segoe UI,Microsoft YaHei,sans-serif;margin:0;background:#0f1115;color:#d7dae0}
header{padding:14px 20px;border-bottom:1px solid #23262e;display:flex;gap:16px;align-items:center}
h1{font-size:16px;margin:0;font-weight:600}
main{display:grid;grid-template-columns:320px 1fr;height:calc(100vh - 53px)}
#side{border-right:1px solid #23262e;overflow:auto;padding:12px}
#detail{overflow:auto;padding:16px 20px}
select,input,button{font:inherit;background:#171a21;color:#d7dae0;border:1px solid #2c303a;border-radius:6px;padding:5px 8px}
button{cursor:pointer}button:hover{border-color:#4a5a7a}
.row{display:flex;gap:8px;margin-bottom:8px;flex-wrap:wrap}
.item{padding:7px 9px;border:1px solid #23262e;border-radius:6px;margin-bottom:6px;cursor:pointer}
.item:hover{border-color:#4a5a7a}.item.sel{border-color:#5b8def;background:#151a24}
.tag{font-size:11px;padding:1px 6px;border-radius:99px;background:#23262e;margin-left:6px}
.ok{color:#5fd48b}.bad{color:#ef6b6b}.warn{color:#e6b455}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{border-bottom:1px solid #23262e;padding:5px 8px;text-align:left;vertical-align:top}
th{color:#8c93a3;font-weight:500}code{color:#8ab4f8}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;white-space:pre-wrap;word-break:break-all}
section{margin-bottom:18px}h2{font-size:14px;margin:0 0 8px;color:#aab1c0}
</style></head><body>
<header><h1>AgentOps Harness</h1><span id="hint" style="color:#8c93a3">
选一个任务，点开始；等待输入或确认时，右侧会接管。</span></header>
<main><div id="side"><div class="row"><select id="task"></select></div>
<div class="row"><select id="group">
<option>A 基线</option><option>B 澄清</option><option>C 校验</option>
<option>D 恢复</option><option>E 组合</option></select>
<select id="mode"><option value="real">真实模型</option><option value="scripted">脚本化</option></select>
<button id="start">开始</button><button id="refresh">刷新</button><button id="cmp">并排对比</button></div><div id="cmpbox" style="display:none"></div>
<div id="runs"></div></div><div id="detail"><p style="color:#8c93a3">还没有选中 run。</p></div></main>
<script>
var cur=null;
function el(id){return document.getElementById(id)}
function esc(s){return String(s==null?"":s).replace(/[&<>]/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;"}[c]})}
function loadTasks(){return fetch("/api/tasks").then(function(r){return r.json()}).then(function(d){
  el("task").innerHTML=d.tasks.map(function(t){
    return "<option value=\""+t.task_id+"\">"+t.task_id+" · "+t.template+"</option>"}).join("")});}
function loadRuns(){return fetch("/api/runs").then(function(r){return r.json()}).then(function(d){
  el("runs").innerHTML=d.runs.map(function(r){
    return "<div class=\"item"+(r.run_id===cur?" sel":"")+"\" onclick=\"pick(\u0027"+r.run_id+"\u0027)\">"
      +"<b>"+r.task_id+"</b><span class=\"tag\">"+r.group+"</span>"
      +"<span class=\"tag\">"+r.status+"</span>"
      +"<div style=\"color:#8c93a3;font-size:12px\">"+esc(r.answer||"")+"</div></div>"}).join("")});}
var prev=null;
function pick(id){if(id!==cur)prev=cur;cur=id;render();loadRuns()}
function render(){fetch("/api/runs/"+cur).then(function(r){return r.json()}).then(show)}
function show(d){
  var g=d.grade||{};
  var h="<section><h2>任务</h2><div>"+esc(d.goal)+"</div>"
  h+="<div style=\"color:#8c93a3;margin-top:6px\">"+d.task_id+" · "+d.template+" · 组 "+d.group
  +" · 状态 <b>"+d.status+"</b></div></section>";
  if(d.pending){
    if(d.pending.kind==="ask_user"){
      h+="<section><h2>等待回答</h2><div>"+esc(d.pending.question)+"</div>"
      h+="<div class=\"row\" style=\"margin-top:8px\"><input id=\"ans\" style=\"flex:1\" placeholder=\"以用户身份回答\">"
      h+="<button onclick=\"sendAnswer()\">提交回答</button></div></section>";
    }else{
      h+="<section><h2>等待确认</h2><div>模型请求变更：</div>"
      h+="<div class=\"mono\">"+esc(JSON.stringify(d.pending.args,null,2))+"</div>"
      h+="<div class=\"row\" style=\"margin-top:8px\"><button onclick=\"decide(\u0027accept\u0027)\">确认并签发操作号</button>"
      h+="<button onclick=\"decide(\u0027decline\u0027)\">拒绝</button></div></section>";
    }
  }
  h+="<section><h2>判分</h2><div class=\""+(g.passed?"ok":"bad")+"\">"
  h+=(g.passed?"PASS":"FAIL")+"</div>";
  if(g.reasons&&g.reasons.length)h+="<div class=\"mono bad\">"+esc(g.reasons.join("\n"))+"</div>";
  if(d.claim)h+="<div class=\"mono\" style=\"margin-top:6px\">claim: "+esc(JSON.stringify(d.claim))+"</div>";
  if(d.answer)h+="<div style=\"margin-top:6px\">模型回答："+esc(d.answer)+"</div>";
  h+="</section>";
  h+="<section><h2>工单最终状态</h2><div class=\"mono\">"
  h+=esc(JSON.stringify(d.record,null,2))+"</div><h2 style=\"margin-top:10px\">变更记录</h2>"
  h+="<div class=\"mono\">"+esc(JSON.stringify(d.changes,null,2))+"</div></section>";
  h+="<section><h2>轨迹（"+d.steps.length+" 步）</h2><table><tr><th>#</th><th>类型</th><th>名称</th><th>状态/错误</th><th>摘要</th></tr>";
  d.steps.forEach(function(s){
    var pay=JSON.stringify(s.payload||{});
    if(pay.length>220)pay=pay.slice(0,220)+"…";
    h+="<tr><td>"+s.step_index+"</td><td>"+esc(s.kind)+"</td><td><code>"+esc(s.name||"")+"</code></td><td>";
    h+=esc(s.error_class||"")+"</td><td class=\"mono\">"+esc(pay)+"</td></tr>"});
  h+="</table></section>";
  el("detail").innerHTML=h;
}
function sendAnswer(){var v=el("ans").value;fetch("/api/runs/"+cur+"/input",{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify({answer:v})})
  .then(function(){setTimeout(function(){render();loadRuns()},300)})}
function decide(d){fetch("/api/runs/"+cur+"/input",{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify({decision:d})})
  .then(function(){setTimeout(function(){render();loadRuns()},300)})}
el("start").onclick=function(){fetch("/api/runs",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({task_id:el("task").value,group:el("group").value,mode:el("mode").value})})
  .then(function(r){return r.json()}).then(function(d){
    if(d.run_id){cur=d.run_id;setTimeout(function(){render();loadRuns()},400)}
    else{el("hint").textContent=JSON.stringify(d)}})};
function cell(v){return v?"是":"否"}
el("cmp").onclick=function(){
  if(!cur||!prev){el("hint").textContent="先点两条 run，再点并排对比。";return}
  fetch("/api/compare?a="+encodeURIComponent(prev)+"&b="+encodeURIComponent(cur))
    .then(function(r){return r.json()}).then(function(d){
      if(!d.runs){el("hint").textContent=JSON.stringify(d);return}
      el("hint").textContent=(d.same_task?"同一道题":"不同题目，对比数字没有意义")+" · a="+d.runs[0].run_id+" · b="+d.runs[1].run_id;
      var rows=[["任务",function(x){return x.task_id}],["组",function(x){return x.group}],
        ["状态",function(x){return x.status}],["判分",function(x){return x.passed?"PASS":"FAIL"}],
        ["claim 判定",function(x){return x.claim_verdict}],["工单终态",function(x){return x.record_status}],
        ["变更条数",function(x){return x.change_count}],
        ["模型自己查 check_operation",function(x){return cell(x.checked_operation)}],
        ["运行时自动恢复",function(x){return cell(x.recovered)}],
        ["模型调用",function(x){return x.llm_calls}],["工具调用",function(x){return x.tool_calls}],
        ["token",function(x){return x.tokens}]];
      var h="<section><h2>并排对比</h2><table><tr><th>项目</th><th>a</th><th>b</th></tr>";
      rows.forEach(function(r){h+="<tr><td>"+r[0]+"</td><td>"+esc(r[1](d.runs[0]))+"</td><td>"+esc(r[1](d.runs[1]))+"</td></tr>"});
      h+="</table>";
      d.runs.forEach(function(x,i){var tag=i===0?"a":"b";
        if(x.reasons&&x.reasons.length)h+="<div class=\"mono bad\">"+tag+": "+esc(x.reasons.join("; "))+"</div>";
        h+="<div>"+tag+": "+esc(x.answer)+"</div>"});
      if(d.step_diff&&d.same_task){
        h+="<h3 style=\"margin:14px 0 4px;font-size:14px\">两条轨迹的差别（共有 "+d.step_diff.shared+" 步）</h3>";
        h+="<table><tr><th>只有 a 做了</th><th>只有 b 做了</th></tr><tr><td class=\"mono\">"+
           (d.step_diff.only_a.length?d.step_diff.only_a.map(esc).join("<br>"):"—")+
           "</td><td class=\"mono\">"+
           (d.step_diff.only_b.length?d.step_diff.only_b.map(esc).join("<br>"):"—")+
           "</td></tr></table>";
        h+="<div style=\"color:#8c93a3;font-size:12px;margin-top:4px\">按步骤名字对齐后取最长公共子序列，剩下的就是一方多做、另一方没做的那几步。</div>";
      }
      h+="<div style=\"color:#8c93a3;margin-top:8px\">对比只读已经记录的步骤与数据库结果，不重跑。点左侧条目可切回单条轨迹。</div></section>";
      el("cmpbox").style.display="block";el("cmpbox").innerHTML=h;});};
el("refresh").onclick=function(){loadRuns();if(cur)render()};
loadTasks().then(loadRuns);
setInterval(function(){if(cur)render();loadRuns()},2500);
</script></body></html>"""