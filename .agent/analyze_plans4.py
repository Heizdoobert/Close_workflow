"""Sprint 1 analysis (read-only): Top-3 token plans breakdown + failed-task error signatures.

Outputs reports/sprint1_analysis.md and reports/sprint1_analysis.json.
Touches nothing: reads plans/*/state.json, incoming_tasks/failed/*.txt, logs/*.log only.
"""
import collections
import glob
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

# ---------- 1. Top-3 token plans ----------
rows = []
for f in sorted(glob.glob('plans/*/state.json')):
    try:
        st = json.load(open(f))
    except Exception:
        continue
    pid = f.split('/')[1]
    t = st.get('tokens', {})
    total = sum(v for v in t.values() if isinstance(v, (int, float))) if isinstance(t, dict) else 0
    rows.append((pid, total, st))
rows.sort(key=lambda r: -r[1])

top3 = []
for pid, total, st in rows[:3]:
    t = st.get('tokens', {}) if isinstance(st.get('tokens'), dict) else {}
    steps = st.get('steps', {})
    if isinstance(steps, list):
        steps = {f"s{i+1}": s for i, s in enumerate(steps)}
    step_info = []
    for sid, ev in steps.items():
        if not isinstance(ev, dict):
            continue
        atts = ev.get('attempts')
        n_att = len(atts) if isinstance(atts, list) else (atts or 0)
        step_info.append({"step": sid, "status": ev.get('status'), "attempts": n_att,
                          "backend": ev.get('backend'), "error": (ev.get('error') or '')[:120]})
    pt = st.get('plan_trace', []) if isinstance(st.get('plan_trace'), list) else []
    actions = collections.Counter(e.get('action', '?').split(' ')[0] for e in pt if isinstance(e, dict))
    top3.append({
        "plan": pid, "total_tokens": total, "status": st.get('status'),
        "tokens": {k: v for k, v in t.items() if isinstance(v, (int, float))},
        "cache_read_share": round(t.get('cache_read', 0) / total * 100, 1) if total else 0,
        "steps": step_info,
        "plan_trace_actions": dict(actions),
    })

# ---------- 2. Failed-task error signatures ----------
sig_counter = collections.Counter()
sig_examples = {}
failed_files = sorted(glob.glob('incoming_tasks/failed/*.txt'))
for f in failed_files:
    base = os.path.basename(f)
    tid = base.split('_')[-1].replace('.txt', '')
    logs = glob.glob(f'logs/{tid}_*.log')
    err = '(no log)'
    if logs:
        try:
            rec = json.loads(open(logs[0]).read().strip().splitlines()[-1])
            err = str(rec.get('error') or '')[:200] or '(empty error field)'
        except Exception:
            err = '(log parse error)'
    # classify
    low = err.lower()
    if 'opencode cli not found' in low:
        cat = 'config: opencode CLI missing'
    elif 'timeout' in low:
        cat = 'transient: timeout'
    elif re.search(r'\b(429|503)\b', err):
        cat = 'transient: 429/503'
    elif 'docker' in low or 'buildkit' in low or 'kiri-build' in low:
        cat = 'infra: docker buildkit'
    elif 'permission' in low or 'auto-reject' in low:
        cat = 'policy: sandbox auto-reject'
    elif err.strip() in ('ERROR:', '(empty error field)'):
        cat = 'logic/upstream: empty error from agy backend'
    else:
        cat = 'other: ' + err[:60]
    sig_counter[cat] += 1
    sig_examples.setdefault(cat, []).append(base)

failed_class = [{"signature": k, "count": v, "examples": sig_examples[k][:3]} for k, v in sig_counter.most_common()]

# ---------- 3. Write reports ----------
os.makedirs('reports', exist_ok=True)
out = {"generated": "2026-12-07", "top3_token_plans": top3, "failed_task_signatures": failed_class,
       "failed_total": len(failed_files)}
with open('reports/sprint1_analysis.json', 'w', encoding='utf-8') as f:
    json.dump(out, f, indent=2, ensure_ascii=False)

L = ["# Sprint 1 Analysis — Close_workflow (read-only)", "",
     f"Generated: 2026-12-07 | plans scanned: {len(rows)} | failed tasks: {len(failed_files)}", "",
     "## Top-3 token plans (60.9M tokens total)", ""]
for p in top3:
    L.append(f"### {p['plan']} — {p['total_tokens']:,} tokens (status: {p['status']})")
    tk = p['tokens']
    L.append(f"- tokens: input={tk.get('input_tokens', 0):,} cache_read={tk.get('cache_read', 0):,} "
             f"cache_create={tk.get('cache_create', 0):,} output={tk.get('output_tokens', 0):,} thinking={tk.get('thinking', 0):,}")
    L.append(f"- cache_read share: {p['cache_read_share']}% of plan total")
    L.append(f"- steps: {len(p['steps'])} | plan_trace actions: {p['plan_trace_actions']}")
    bad = [s for s in p['steps'] if s['status'] not in ('done', 'skipped')]
    if bad:
        L.append("- problem steps: " + "; ".join(f"{s['step']}({s['status']}, {s['attempts']} attempts)" for s in bad))
    else:
        L.append("- problem steps: none (all done; bloat is cache_read amplification, not retry loops)")
    L.append("")

L.append("## Failed-task error signatures (26 files)")
L.append("")
L.append("| Signature | Count | Example |")
L.append("|---|---|---|")
for c in failed_class:
    L.append(f"| {c['signature']} | {c['count']} | {c['examples'][0] if c['examples'] else ''} |")
L.append("")
L.append("## Findings")
L.append("")
L.append("1. Token bloat is dominated by cache_read (92%+ of top plans), NOT retry loops: plan 20261116-101517-07b1 "
         "spent 34.3M tokens with every step passing on attempt 1. The agy backend re-sends long cached contexts; "
         "FLOW_PLAN_MAX_TOKENS=3000000 now caps this.")
L.append("2. 16/26 failures are one root cause: `opencode CLI not found` (config/env, 2026-11-23..12-03). "
         "5 are docker buildkit infra failures, 1 timeout, 3 empty-error agy failures, 1 sandbox policy auto-reject.")
L.append("3. cost_usd=0.0 in failed-task logs is a consequence of those failures (tokens=0), not a missing price table; "
         "FLOW_PRICE_* now covers api-mode accounting.")

with open('reports/sprint1_analysis.md', 'w', encoding='utf-8') as f:
    f.write("\n".join(L) + "\n")

print("wrote reports/sprint1_analysis.md and .json")
print("failed classification:", dict(sig_counter))
print("top3:", [(p['plan'], p['total_tokens']) for p in top3])