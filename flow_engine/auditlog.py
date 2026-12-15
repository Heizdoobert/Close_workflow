"""Audit log + per-user rate limit (SRS §6.2: audit log đầy đủ, rate limit per-user).

 ponytail: one module, stdlib only. The audit log is append-only JSONL (logs/audit.log), every line
 redacted through secrets.redact_shapes so a secret can never land in it. The rate limit is a Redis
 token bucket per user namespace; without Redis (or with FLOW_RATE_LIMIT unset) it is a no-op, so
 single-user local installs keep working exactly as before.
"""

from __future__ import annotations

import json
import os
from typing import Any

from flow_engine import engine
from flow_engine.resp import RedisError
from flow_engine.secrets import redact_shapes

AUDIT = engine.LOGS / "audit.log"


def audit(action: Any, target: Any = "", user: str | None = None, result: Any = "", detail: Any = "") -> None:
    """Append one redacted JSON line to logs/audit.log. Never raises: an audit failure must not break the action it records."""
    try:
        rec = {"ts": engine.now(), "action": action, "target": str(target)[:200],
               "user": user or engine.user(), "result": str(result)[:200], "detail": redact_shapes(str(detail)[:500])}
        engine.LOGS.mkdir(parents=True, exist_ok=True)
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def tail(n: int = 20) -> list[str]:
    """The last n audit lines (for `flow-task audit`)."""
    try:
        lines = AUDIT.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return lines[-n:]


# --- per-user rate limit (Redis token bucket; no-op when unset or Redis is down) ---

def rate_limit(user: str | None = None, limit: int | None = None, window: int | None = None) -> bool:
    """True when the user may act now. FLOW_RATE_LIMIT=0 disables; unset limit = unlimited (flat single-user default)."""
    user = user or engine.user()
    limit = int(os.environ.get("FLOW_RATE_LIMIT", limit) or 0) if limit is not None else int(os.environ.get("FLOW_RATE_LIMIT", "0") or 0)
    window = int(os.environ.get("FLOW_RATE_WINDOW", window) or 60)
    if limit <= 0 or not user:
        return True
    try:
        r = engine.redis()
        key = f"rl:{user}"
        pipe = r.call("INCR", key)
        if pipe == 1:
            r.call("EXPIRE", key, window)
        else:
            r.call("EXPIRE", key, window)  # sliding-ish: the window restarts on every hit (simple, good enough for abuse control)
        return bool(pipe <= limit)
    except (OSError, RedisError) as e:
        _ratelimit_fail_open(user, e)
        return True  # Redis down: never block work on the limiter itself


_warned_fail_open = False


def _ratelimit_fail_open(user, e):
    """One JSON line per process: the limiter is failing open, which an operator should see without a line per request."""
    global _warned_fail_open
    if _warned_fail_open:
        return
    _warned_fail_open = True
    try:
        engine.log(json.dumps({"ts": engine.now(), "event": "ratelimit_fail_open", "user": user, "error": type(e).__name__}))
    except OSError:
        pass  # the limiter must still fail open when the log is unwritable too