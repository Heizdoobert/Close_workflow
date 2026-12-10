"""Sprint 2 daily health dashboard: one page, reports/daily_health.md.

 ponytail: read-only. Redis memory + queue depth, plan counts by status, real USD cost today/this week,
 average age of stuck tasks, and a warning when failed/dead_letter grew since the last run (state: reports/.health_state.json).
"""

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from flow_engine import engine  # noqa: E402  (import loads .env + config.toml)

STATE = ROOT / "reports" / ".health_state.json"


def _redis_stats():
    try:
        r = engine.redis()
        mem = r.call("INFO", "memory") or ""
        used = "?"
        for line in mem.splitlines():
            if line.startswith("used_memory_human:"):
                used = line.split(":", 1)[1].strip()
        dbsize = r.call("DBSIZE")
        queued = sum(1 for key in (r.call("KEYS", "task:*") or []) if not key.startswith("taskstate:"))
        return {"ok": True, "used_memory_human": used, "dbsize": dbsize, "queued_tasks": queued}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:120]}


def _plan_counts():
    c = Counter()
    for sf in sorted((ROOT / "plans").glob("*/state.json")):
        try:
            c[json.loads(sf.read_text(encoding="utf-8")).get("status", "?")] += 1
        except (OSError, ValueError):
            c["parse_error"] += 1
    return dict(c)


def _cost_window(days):
    """Sum cost_usd of exec log records whose file mtime is within `days`."""
    cutoff = time.time() - days * 86400
    total, n = 0.0, 0
    logs = ROOT / "logs"
    if not logs.is_dir():
        return 0.0, 0
    for f in logs.glob("*.log"):
        if f.stat().st_mtime < cutoff:
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8").strip().splitlines()[-1])
            total += float(rec.get("cost_usd") or 0)
            n += 1
        except (OSError, ValueError, IndexError):
            continue
    return round(total, 4), n


def _stuck_age():
    """Average age (days) of plans not in a terminal status."""
    ages = []
    for sf in sorted((ROOT / "plans").glob("*/state.json")):
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if st.get("status") in ("done", "rejected", "failed"):
            continue
        ages.append((time.time() - sf.stat().st_mtime) / 86400.0)
    return round(sum(ages) / len(ages), 1) if ages else 0.0


def _dead_letter_count():
    d = ROOT / "incoming_tasks" / "dead_letter"
    return len(list(d.glob("*.txt"))) if d.is_dir() else 0


def main():
    now = time.strftime("%Y-%m-%d %H:%M:%S %z")
    redis = _redis_stats()
    plans = _plan_counts()
    cost_day, n_day = _cost_window(1)
    cost_week, n_week = _cost_window(7)
    stuck = _stuck_age()
    dead = _dead_letter_count()
    failed = len(list((ROOT / "incoming_tasks" / "failed").glob("*.txt"))) if (ROOT / "incoming_tasks" / "failed").is_dir() else 0

    prev = {}
    try:
        prev = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    warnings = []
    if failed > prev.get("failed", 0):
        warnings.append(f"failed tasks grew: {prev.get('failed', 0)} -> {failed}")
    if dead > prev.get("dead_letter", 0):
        warnings.append(f"dead_letter grew: {prev.get('dead_letter', 0)} -> {dead}")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"failed": failed, "dead_letter": dead, "checked": now}, ensure_ascii=False), encoding="utf-8")

    L = ["# Daily Health — Close_workflow", "", f"Generated: {now}", ""]
    L.append("## Redis")
    L.append(f"- ok: {redis['ok']} | used_memory: {redis.get('used_memory_human', '-')} | dbsize: {redis.get('dbsize', '-')} | queued tasks: {redis.get('queued_tasks', '-')}")
    if not redis["ok"]:
        L.append(f"- ERROR: {redis['error']}")
    L.append("")
    L.append("## Plans by status")
    L.append("- " + ", ".join(f"{k}={v}" for k, v in sorted(plans.items())) + f" | total={sum(plans.values())}")
    L.append(f"- avg age of non-terminal plans: {stuck} days")
    L.append("")
    L.append("## Cost (real USD from logs)")
    L.append(f"- last 24h: ${cost_day} ({n_day} tasks) | last 7d: ${cost_week} ({n_week} tasks)")
    L.append("")
    L.append("## Backlog")
    L.append(f"- incoming_tasks/failed: {failed} | dead_letter (NEEDS_HUMAN): {dead}")
    L.append("")
    L.append("## Warnings")
    if warnings:
        L.extend(f"- ⚠ {w}" for w in warnings)
    else:
        L.append("- none")
    out = ROOT / "reports" / "daily_health.md"
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
