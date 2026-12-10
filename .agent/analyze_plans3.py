"""Pass 3: step status/merged/drift, cost_usd fields, duration, reflection recipes."""
import collections
import glob
import json

rows = []
for f in sorted(glob.glob('plans/*/state.json')):
    try:
        rows.append((f.split('/')[1], json.load(open(f))))
    except Exception:
        pass

step_status = collections.Counter()
merged = collections.Counter()
drift = collections.Counter()
recipe_used = recipe_recorded = 0
durs = []
costs = []
for pid, r in rows:
    steps = r.get('steps', [])
    if isinstance(steps, dict):
        steps = list(steps.values())
    for s in steps:
        if isinstance(s, dict):
            step_status[s.get('status', '?')] += 1
            merged[str(s.get('merged'))] += 1
            d = s.get('drift')
            drift['has_drift' if d else 'clean'] += 1
            recipe_used += 1 if s.get('recipe_used') else 0
            recipe_recorded += 1 if s.get('recipe_recorded') else 0
    c = r.get('cost_usd')
    if isinstance(c, (int, float)):
        costs.append(c)
    d = r.get('duration_s')
    if isinstance(d, (int, float)):
        durs.append(d)

print('step status:', dict(step_status))
print('merged:', dict(merged))
print('drift:', dict(drift))
print(f'recipe_used={recipe_used} recipe_recorded={recipe_recorded}')
costs.sort()
if costs:
    print(f'cost_usd/plan: n={len(costs)} min={costs[0]} median={costs[len(costs)//2]} max={costs[-1]} sum={sum(costs):.2f}')
durs.sort()
if durs:
    print(f'duration_s: n={len(durs)} min={durs[0]} median={durs[len(durs)//2]} max={durs[-1]}')

# integration field shape
integ = collections.Counter()
for pid, r in rows:
    i = r.get('integration')
    if isinstance(i, dict):
        integ[str(i.get('status', i.get('ok', '?')))] += 1
    elif i is not None:
        integ[str(i)[:40]] += 1
print('integration:', dict(integ))

# parent_model distribution
pm = collections.Counter(str(r.get('parent_model')) for _, r in rows)
print('parent_model:', dict(pm.most_common(6)))
