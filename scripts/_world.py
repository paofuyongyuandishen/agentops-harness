import json, sys
from pathlib import Path
sys.path.insert(0, "src")
from agentops.tasks import load_tasks
root = Path(r"C:/agent/agentops-harness")
for t in load_tasks(root / "fixtures" / "tasks_m3.json"):
    print(f"{t.task_id:7} {t.template:20} {t.ticket_id} {t.actor_id} exp={t.expected.final_status}/{t.expected.changes} cite={t.expected.cited_rules} attempt={t.attempt_status!r}")
