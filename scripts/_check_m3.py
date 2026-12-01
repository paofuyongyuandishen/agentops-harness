
import json, sys
sys.path.insert(0, "src")
from agentops.tasks import load_tasks
from agentops.store import Store, WriteRequest
from pathlib import Path

world = json.loads(Path("fixtures/desk_base.json").read_text(encoding="utf-8"))
tickets = {t["ticket_id"]: t for t in world["tickets"]}
tasks = load_tasks("fixtures/tasks_m3.json")
print("tasks", len(tasks), "dev", sum(1 for t in tasks if t.split == "dev"),
      "holdout", sum(1 for t in tasks if t.split == "holdout"))
bad = []
for t in tasks:
    tk = tickets.get(t.ticket_id)
    if tk is None:
        bad.append(f"{t.task_id}: unknown ticket {t.ticket_id}")
        continue
    if tk["status"] != t.expected.final_status and t.expected.changes == 0:
        pass
    print(f'{t.task_id:6} {t.split:8} {t.template:22} {t.ticket_id} {tk["status"]:18} -> '
          f'{t.expected.final_status:18} n={t.expected.changes} clar={int(t.expected.requires_clarification)} '
          f'cite={t.expected.cited_rules} faults={[f.mode for f in t.faults]}')
print("BAD:", bad)
tpl = {}
for t in tasks:
    tpl[t.template] = tpl.get(t.template, 0) + 1
print("templates", tpl)
