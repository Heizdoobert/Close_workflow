"""Deeper pass: per-plan token distribution, duration, gate fields, rejected/partial reasons."""
import json, glob, collections, statistics

rows = []
for f in sorted(glob.glob('plans/*/state.json')):
    try:
        rows.append((f.split('/')[1], json.load(open(f))))
    except Exception:
        pass

# token distribution per plan
toks = []
for pid, r in rows:
    t = r.get('tokens', {})
    if isinstance(t, dict):
        toks.append((pid, sum(v for v in t.values() if isinstance(v, (int, float)))))
toks.sort(key=lambda x: x[1])
vals = [v for _, v in toks]
print(f'token/plan: n={len(vals)} min={vals[0]} p25={vals[len(vals)//4]} median={vals[len(vals)//2]} p75={vals[3*len(vals)//4]} max={vals[-1]}')
print('top-3 token plans:', [(p, v) for p, v in toks[-3:]])
print('bottom-3 token plans:', [(p, v) for p, v in toks[:3]])

# duration
durs = []
for pid, r in rows:
    a, b = r.get('started'), r.get('finished')
    if a and b:
        try:
            durs.append((pid, b - a))
        except Exception:
            pass
durs.sort(key=lambda x: x[1])
ds = [d for _, d in durs]
if ds:
    print(f'duration s: n={len(ds)} min={ds[0]} median={ds[len(ds)//2]} max={ds[-1]}')

# what keys does a step actually have?
for pid, r in rows[:1]:
    steps = r.get('steps', [])
    if isinstance(steps, dict):
        steps = list(steps.values())
    for s in steps[:2]:
        if isinstance(s, dict):
            print('step keys:', sorted(s.keys()))

# gate-like fields anywhere in state
gate_keys = collections.Counter()
for pid, r in rows:
    for k in r.keys():
        gate_keys[k] += 1
print('state top-level keys:', dict(gate_keys.most_common(20)))

# rejected plans: why?
for pid, r in rows:
    if r.get('status') == 'rejected':
        print('REJECTED', pid, '| error:', str(r.get('error'))[:100], '| goal:', str(r.get('goal', ''))[:60])

# partial plans
for pid, r in rows:
    if r.get('status') == 'partial':
        print('PARTIAL', pid, '| error:', str(r.get('error'))[:100])
