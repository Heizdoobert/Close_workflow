"""Data analyst pass over Close_workflow plans/ — real metrics, no guessing."""
import collections
import glob
import json

rows = []
for f in sorted(glob.glob('plans/*/state.json')):
    try:
        rows.append(json.load(open(f)))
    except Exception as e:
        print('BAD', f, e)

print('total plans:', len(rows))
print('status:', dict(collections.Counter(r.get('status') for r in rows)))

# step attempts (retries per step)
att = collections.Counter()
for r in rows:
    steps = r.get('steps', [])
    if isinstance(steps, dict):
        steps = list(steps.values())
    for s in steps:
        if isinstance(s, dict):
            a = s.get('attempts', '?')
            att[str(a) if not isinstance(a, list) else f'list[{len(a)}]'] += 1
print('step attempts:', dict(sorted(att.items(), key=lambda x: str(x[0]))))

# resumes (runner crash-respawns)
res = [r.get('resumes', 0) for r in rows]
print('plans with resumes>0:', sum(1 for x in res if x), '| max resumes:', max(res) if res else 0)

# tokens per plan
tok = []
for r in rows:
    t = r.get('tokens', {})
    tok.append(sum(v for v in t.values() if isinstance(v, (int, float))))
tok.sort()
if tok:
    print(f'tokens/plan: min={tok[0]} median={tok[len(tok)//2]} max={tok[-1]} sum={sum(tok)}')

# timeline
dates = sorted(r.get('started', '') for r in rows if r.get('started'))
print('date range:', dates[0] if dates else '?', '->', dates[-1] if dates else '?')
mon = collections.Counter(d[:7] for d in dates)
print('plans by month:', dict(sorted(mon.items())))

# failure modes: error field on failed/partial
errs = collections.Counter()
for r in rows:
    if r.get('status') in ('failed', 'partial'):
        e = (r.get('error') or '')[:80]
        errs[e or '(no error field)'] += 1
print('failure reasons:', dict(errs.most_common(8)))

# gate outcomes across steps
gates = collections.Counter()
for r in rows:
    steps = r.get('steps', [])
    if isinstance(steps, dict):
        steps = list(steps.values())
    for s in steps:
        if not isinstance(s, dict):
            continue
        g = s.get('gates') or {}
        if isinstance(g, dict):
            for k, v in g.items():
                gates[f'{k}={v}'] += 1
print('gate outcomes:', dict(gates.most_common(12)))

# backend usage in calls
back = collections.Counter()
for r in rows:
    calls = r.get('calls', [])
    if isinstance(calls, dict):
        calls = list(calls.values())
    for c in calls:
        if isinstance(c, dict):
            back[c.get('backend', '?')] += 1
print('backend calls:', dict(back.most_common(8)))

# duration per plan (finished - started)
durs = []
for r in rows:
    a, b = r.get('started'), r.get('finished')
    if a and b:
        try:
            durs.append(b - a)
        except Exception:
            pass
durs.sort()
if durs:
    print(f'plan duration s: min={durs[0]} median={durs[len(durs)//2]} max={durs[-1]}')
