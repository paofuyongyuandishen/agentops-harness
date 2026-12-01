import json, sys
from pathlib import Path
sys.path.insert(0, "src")
from agentops.config import load_settings
from agentops.store import Store
from agentops.tasks import load_tasks

root = Path(r"C:/agent/agentops-harness")
s = load_settings()
tasks = {t.task_id: t for t in load_tasks(root / "fixtures" / "tasks_m3.json")}
rows = json.loads((root / "runs" / "m3_A1" / "summary.json").read_text(encoding="utf-8"))["rows"]
for row in rows:
    if row["passed"]:
        continue
    print("=" * 70)
    print(row["task_id"], row.get("template"), "->", row.get("final_status"), row.get("change_count"))
    print("answer:", (row.get("answer") or "")[:300])
    print("reasons:", row.get("reasons"))
    task = tasks[row["task_id"]]
    st = Store(s.database_path)
    st.ensure_schema()
    ch = st.list_changes(task.ticket_id)
    print("changes:", [(c["from_status"], c["to_status"]) for c in ch])
    st.close()
