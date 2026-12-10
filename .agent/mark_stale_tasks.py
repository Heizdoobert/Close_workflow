"""Mark stale 'running' taskstate entries as failed (cleanup 2026-12-07, approved step 3)."""
import time

from flow_engine import engine

r = engine.redis()
ts = r.call("KEYS", "taskstate:*") or []
marked = []
for k in ts:
    kk = k.decode() if isinstance(k, bytes) else k
    if r.call("HGET", kk, "status") == "running":
        started = r.call("HGET", kk, "started") or "?"
        try:
            fin = engine.now()
        except Exception:
            fin = time.strftime("%Y-%m-%dT%H:%M:%S")
        r.call("HSET", kk, "status", "failed",
               "error", f"stale running since {started}; marked by cleanup 2026-12-07",
               "finished", fin)
        marked.append(kk)
print("marked:", len(marked))
for m in marked:
    print(" ", m)