"""USD price per model for API-mode calls (stdlib only).

Each price is (input, cache_read, cache_create, output) in USD per million tokens.
PRICES holds no real provider prices on purpose: an invented price is wrong accounting.
Set the real price for a model with FLOW_PRICE_<MODEL>, e.g.
FLOW_PRICE_ANTHROPIC_CLAUDE_HAIKU_5_5="1.0,0.1,1.25,5.0".
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from typing import Any

# test fixture only, not a real provider price
PRICES: dict[str, tuple[float, float, float, float]] = {
    "example/test-model": (1.0, 0.1, 1.25, 5.0),
}


def _env_name(model: str) -> str:
    return "FLOW_PRICE_" + re.sub(r"[^A-Z0-9]", "_", model.upper())


def price_for(model: str) -> tuple[float, float, float, float] | None:
    raw = os.environ.get(_env_name(model))
    if raw is not None:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 4:
            raise ValueError(f"{_env_name(model)} needs 4 comma-separated numbers (input,cache_read,cache_create,output)")
        nums = [float(p) for p in parts]
        if not all(math.isfinite(n) and n >= 0 for n in nums):  # nan/inf/negative would break the USD stop checks
            raise ValueError(f"{_env_name(model)} needs finite prices >= 0 (input,cache_read,cache_create,output)")
        return (nums[0], nums[1], nums[2], nums[3])
    return PRICES.get(model)


def cost_of(model: str, usage: Mapping[str, Any]) -> float | None:
    price = price_for(model)
    if price is None:
        return None
    counts = (
        float(usage.get("input_tokens", 0)),
        float(usage.get("cache_read", 0)),
        float(usage.get("cache_create", 0)),
        float(usage.get("output_tokens", 0)),
    )
    return sum(n * p for n, p in zip(counts, price)) / 1_000_000
