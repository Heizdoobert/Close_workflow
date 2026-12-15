"""The plan token budget: what counts as spend and what is left (audit R2: split out of plan.py).

Leaf module: imports os only. plan.py re-exports these names, so plan.TOKEN_SPENT /
plan.billable / plan._token_summary keep resolving exactly as before.
"""

import os
from typing import Any

TOKEN_SPENT = "plan token budget used up"
BILLED_TOKENS = ("input_tokens", "cache_create", "output_tokens", "thinking")  # always billed; cache_read only with FLOW_BUDGET_CACHE_READ=1


def _token_budget() -> int:
    """FLOW_PLAN_MAX_TOKENS: billable tokens one plan may spend. 0 (the default) means no token budget."""
    return int(os.environ.get("FLOW_PLAN_MAX_TOKENS") or 0)


def billable(tokens: dict[str, int]) -> int:
    """Tokens the budget counts: fresh input, cache writes, output and thinking. Cache reads are billed at a fraction, so they count only when FLOW_BUDGET_CACHE_READ=1."""
    n = sum(tokens.get(k, 0) for k in BILLED_TOKENS)
    return n + (tokens.get("cache_read", 0) if os.environ.get("FLOW_BUDGET_CACHE_READ") == "1" else 0)


def _token_summary(st: dict[str, Any]) -> dict[str, Any]:
    """The plan's token totals as plan.status and the report show them. budget and left are None when no token budget is set."""
    t, budget = st.get("tokens", {}), _token_budget()
    used = billable(t)
    return {"billable": used, "cache_read": t.get("cache_read", 0), "budget": budget or None, "left": budget - used if budget else None}
