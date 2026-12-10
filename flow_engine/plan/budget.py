"""Token budget accounting: billable tokens, budget limits, per-backend splits."""

import os

from flow_engine import cost
from flow_engine.cost import TokenCounter

TOKEN_SPENT = "plan token budget used up"
BILLED_TOKENS = cost.BILLED_TOKENS


def _token_budget():
    """FLOW_PLAN_MAX_TOKENS (0 = off)."""
    return int(os.environ.get("FLOW_PLAN_MAX_TOKENS") or TokenCounter.token_budget())


def billable(tokens):
    """Shorthand for the billable-token count of a counter dict or TokenCounter."""
    if isinstance(tokens, TokenCounter):
        return tokens.billable_tokens()
    return TokenCounter(dict(tokens)).billable_tokens()


def _token_summary(state):
    """Per-backend billable split plus cache-read total and budget left."""
    return cost.token_summary(state)


__all__ = ["TOKEN_SPENT", "BILLED_TOKENS", "_token_budget", "billable", "_token_summary"]
