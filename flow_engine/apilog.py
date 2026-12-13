"""One JSON line per API attempt, written to the flow log (logs/flow_engine.log) so API calls can be counted and costed.

The line carries counts, cost, latency and status only: no prompt, no answer and no key. Its fields are fixed by line().
"""

from __future__ import annotations

import datetime
import json
from typing import Any

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read", "cache_create")


def line(role: Any, backend: Any, model: Any, usage: dict[str, Any] | None, cost: float | None, latency_ms: float, status: Any, tag: str = "") -> str:
    """Single-line JSON. cost None means the price is unknown: it is written as null, never as 0."""
    counts = {k: int((usage or {}).get(k) or 0) for k in TOKEN_KEYS}
    rec = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "event": "api",
        "role": str(role or ""),
        "backend": str(backend),
        "model": str(model),
        "tag": str(tag or ""),  # caller label, e.g. "<plan>/<step>"; empty when the caller sets none
        **counts,
        "cost_usd": None if cost is None else round(float(cost), 10),  # a small call is 1e-5 USD: keep the digits
        "duration_ms": int(latency_ms),
        "status": str(status),
    }
    return json.dumps(rec, ensure_ascii=False)
