import json
d=json.load(open('runs/realmodel_A3/summary.json',encoding='utf-8'))
for r in d['rows']:
    if r['task_id'] in ('T-07','T-08'):
        print(r['task_id'], r['rep'], r['passed'], r.get('status'))
        print('  ANS:', (r.get('answer') or '').replace(chr(10),' ')[:220])
        print('  WHY:', r.get('reasons'))
