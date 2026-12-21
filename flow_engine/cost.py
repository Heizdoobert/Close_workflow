"""Centralized token and cost accounting: the single source of truth for billable tokens and USD estimates.

TokenCounter counts what a plan budget bills (fresh input, cache writes, output, thinking; cache reads only
when FLOW_BUDGET_CACHE_READ=1). PricingTable maps a model id to USD per million tokens (input, output).
CostEstimator turns a token dict into estimated USD. agy reports tokens, not dollars, so run_agy estimates
through here; claude and the api backend report their own USD and keep it.

Prices are estimates, not the provider's price list, and can be overridden per model with
FLOW_PRICE_<MODEL> (the apiprice.py naming): either "input,output" or the 4-part
"input,cache_read,cache_create,output" form, in USD per million tokens. A model with no price has an
UNKNOWN cost: estimate() returns None (never 0, never a guessed rate). Callers keep the token budget
(exact) and skip only the USD cap; warn_unknown() logs that once per model.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import cast

BILLED_TOKENS = ("input_tokens", "cache_create", "output_tokens", "thinking")  # always billed; cache_read only with FLOW_BUDGET_CACHE_READ=1

# USD per million tokens (input, output) for the agy models in use. Keys are regexes matched against the
# model id; the longest matching key wins. These are estimates: check them against the provider's price list.
DEFAULT_PRICES: dict[str, tuple[float, float]] = {r"gpt-?oss.*120b": (0.15, 0.60), r"gemini.*flash": (0.30, 2.50), "gemini-4-hydrogen": (0.10, 0.40)}
AGY_PRICES = DEFAULT_PRICES  # backward-compatible alias: the table moved here from agents.py

_log = logging.getLogger("flow_engine.cost")
_warned: set[str] = set()  # models whose unknown cost was already logged in this process

_BACKEND_PREFIX = re.compile(r"^(agy|claude|opencode|api):(.+)$")


def _env_name(model: str | None) -> str:
    return "FLOW_PRICE_" + re.sub(r"[^A-Z0-9]", "_", (model or "").upper())


def _norm_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _bare_model(m: str) -> str:
    hit = _BACKEND_PREFIX.match(m or "")
    return hit.group(2) if hit else m


def _rate_tuple(value: object, what: str = "price") -> tuple[float, float]:
    try:
        parts = tuple(cast("Iterable[float]", value))
    except TypeError:
        raise ValueError(f"{what} needs (input, output) USD per million tokens")
    if len(parts) == 2:
        return _finite_rate(what, (parts[0], parts[1]), value)
    if len(parts) == 4:  # apiprice form (input, cache_read, cache_create, output): cache is billed at the input rate here
        _finite_rate(what, parts, value)  # every part, the cache rates too (the env path already checks all four)
        return (parts[0], parts[3])
    raise ValueError(f"{what} needs 2 (input,output) or 4 (input,cache_read,cache_create,output) numbers")


def _finite_rate(what: str, rate: Iterable[object], raw: object) -> tuple[float, float]:
    """A price must be a finite number >= 0: nan/inf/negative would make the USD stop checks never fire."""
    nums = tuple(float(x) for x in rate)  # type: ignore[arg-type]
    if not all(math.isfinite(n) and n >= 0 for n in nums):
        raise ValueError(f"{what} needs finite prices >= 0")
    return (nums[0], nums[1])


def _parse_price_env(name: str, raw: str) -> tuple[float, float]:
    parts = [p.strip() for p in str(raw).split(",")]
    if len(parts) not in (2, 4) or any(p == "" for p in parts):
        raise ValueError(f"{name} needs 2 (input,output) or 4 (input,cache_read,cache_create,output) numbers")
    try:
        nums = tuple(float(p) for p in parts)
    except ValueError as e:
        raise ValueError(f"{name} needs numeric prices") from e
    _finite_rate(name, nums, raw)  # every part, the cache rates too: a nan there is still a malformed config
    return (nums[0], nums[1]) if len(nums) == 2 else (nums[0], nums[3])


class TokenCounter:
    """Token totals for one plan or one call, with the budget's billable rules."""

    def __init__(self, tokens: Mapping[str, int | float] | TokenCounter | None = None, **more: int | float) -> None:
        self.tokens: dict[str, int | float] = {}
        if tokens is not None:
            self.add(tokens)
        if more:
            self.add(more)

    def add(self, tokens: Mapping[str, int | float] | TokenCounter | None = None, **more: int | float) -> TokenCounter:
        """Merge a token dict (or keyword counts) into the totals. Returns self for chaining."""
        if isinstance(tokens, TokenCounter):
            tokens = tokens.tokens
        for src in (tokens or {}, more):
            for k, v in src.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    self.tokens[k] = self.tokens.get(k, 0) + v
        return self

    update = add

    def _src(self, tokens: Mapping[str, int | float] | TokenCounter | None) -> Mapping[str, int | float]:
        if tokens is None:
            return self.tokens
        return tokens.tokens if isinstance(tokens, TokenCounter) else tokens

    def billable_tokens(self, tokens: Mapping[str, int | float] | TokenCounter | None = None) -> int | float:
        """Tokens the budget counts: input, cache writes, output and thinking. Cache reads count only when FLOW_BUDGET_CACHE_READ=1."""
        t = self._src(tokens)
        n = sum(t.get(k, 0) for k in BILLED_TOKENS)
        return n + (t.get("cache_read", 0) if os.environ.get("FLOW_BUDGET_CACHE_READ") == "1" else 0)

    def billable(self, tokens: Mapping[str, int | float] | TokenCounter | None = None) -> int | float:
        return self.billable_tokens(tokens)

    def cache_read_tokens(self, tokens: Mapping[str, int | float] | TokenCounter | None = None) -> int | float:
        return self._src(tokens).get("cache_read", 0)

    def total(self, tokens: Mapping[str, int | float] | TokenCounter | None = None) -> int | float:
        """Every counted token kind summed, cache reads included."""
        return sum(v for v in self._src(tokens).values() if isinstance(v, (int, float)) and not isinstance(v, bool))

    @staticmethod
    def token_budget() -> int:
        """FLOW_PLAN_MAX_TOKENS: billable tokens one plan may spend. 0 (the default) means no token budget."""
        return int(os.environ.get("FLOW_PLAN_MAX_TOKENS") or 0)

    def summary(self, tokens: Mapping[str, int | float] | TokenCounter | None = None) -> dict[str, object]:
        """budget and left are None when no token budget is set, as plan.status always showed them."""
        budget = self.token_budget()
        used = self.billable_tokens(tokens)
        return {"billable": used, "cache_read": self.cache_read_tokens(tokens), "budget": budget or None,
                "left": budget - used if budget else None}

    def to_dict(self) -> dict[str, int | float]:
        return dict(self.tokens)

    def __repr__(self) -> str:
        return f"TokenCounter({self.tokens!r})"


def billable_tokens(tokens: Mapping[str, int | float]) -> int | float:
    return TokenCounter(tokens).billable_tokens()


def billable(tokens: Mapping[str, int | float]) -> int | float:
    """Tokens the budget counts for a raw token dict; moved here from plan.py (plan.py historically defined it)."""
    return TokenCounter(tokens).billable_tokens()


def total_tokens(tokens: Mapping[str, int | float]) -> int | float:
    return TokenCounter(tokens).total()


def token_budget() -> int:
    return TokenCounter.token_budget()


def token_summary(state: Mapping[str, object]) -> dict[str, object]:
    """Token totals for a plan state dict (or a raw token dict): billable, cache_read, budget, left."""
    t = state.get("tokens") if isinstance(state, dict) else None
    if not isinstance(t, dict):
        t = state if isinstance(state, dict) else {}
    return TokenCounter(t).summary()


class PricingTable:
    """model -> (input_per_m, output_per_m) USD, with regex keys and FLOW_PRICE_<MODEL> overrides. No match = None (unknown)."""

    def __init__(self, prices: Mapping[str, object] | None = None, *, env_prices: Mapping[str, object] | None = None, environ: Mapping[str, str] | None = None) -> None:
        self.prices: dict[str, tuple[float, float]] = {str(k): _rate_tuple(v, f"price for {k!r}") for k, v in (DEFAULT_PRICES if prices is None else prices).items()}
        self._env_prices: dict[str, tuple[str, str]] = {}  # normalized model key -> (env name, raw value), parsed lazily on lookup
        self._env_cache: dict[tuple[str, str], tuple[float, float]] = {}
        self._environ: Mapping[str, str] | None = environ
        for k, v in (env_prices or {}).items():
            if isinstance(v, str):
                name = _env_name(k)
                self._env_prices[_norm_key(k)] = (name, v)
            else:
                self.prices[str(k)] = _rate_tuple(v, f"price for {k!r}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> PricingTable:
        """Defaults plus every FLOW_PRICE_<MODEL> in the environment. Values stay raw until their model is
        priced, so a malformed price for an unrelated model cannot break an agy call that never uses it."""
        env = os.environ if environ is None else environ
        table = cls(environ=environ)
        for name, raw in env.items():
            if name.startswith("FLOW_PRICE_") and len(name) > len("FLOW_PRICE_"):
                table._env_prices[_norm_key(name[len("FLOW_PRICE_"):])] = (name, raw)
        return table

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _parse_cached(self, name: str, raw: str) -> tuple[float, float]:
        key = (name, raw)
        if key not in self._env_cache:
            self._env_cache[key] = _parse_price_env(name, raw)
        return self._env_cache[key]

    def _lookup(self, model: str | None) -> tuple[float, float] | None:
        m = (model or "").strip().lower()
        bare = _bare_model(m)
        candidates = [bare] if bare == m else [bare, m]
        env = self._env()
        for cand in candidates:  # a per-model FLOW_PRICE_<MODEL> wins over the built-in table (apiprice precedence)
            name = _env_name(cand)
            raw = env.get(name) if hasattr(env, "get") else None
            if raw is not None:
                return self._parse_cached(name, raw)
        for cand in candidates:  # the from_env snapshot, under its normalized key (gemini_4_hydrogen ~ gemini-4-hydrogen)
            entry = self._env_prices.get(_norm_key(cand))
            if entry:
                return self._parse_cached(*entry)
        for cand in candidates:
            for k, v in self.prices.items():
                if k.lower() == cand:
                    return v
        nb = _norm_key(bare)
        if nb:
            for k, v in self.prices.items():
                if _norm_key(k) == nb:
                    return v
        keys: list[str] = []
        for cand in candidates:
            for k in self.prices:
                try:
                    if re.search(k, cand):
                        keys.append(k)
                except re.error:
                    continue
        return self.prices[max(keys, key=len)] if keys else None

    def rate_for(self, model: str | None) -> tuple[float, float] | None:
        """(input, output) USD per million tokens for a model id; None when no price is known."""
        return self._lookup(model)

    def rate(self, model: str | None) -> tuple[float, float] | None:
        return self.rate_for(model)

    def price_for(self, model: str | None) -> tuple[float, float] | None:
        return self.rate_for(model)

    def get(self, model: str | None, default: tuple[float, float] | None = None) -> tuple[float, float] | None:
        found = self._lookup(model)
        return found if found is not None else default

    def __getitem__(self, model: str) -> tuple[float, float]:
        found = self.rate_for(model)
        if found is None:
            raise KeyError(model)
        return found

    def __contains__(self, model: str | None) -> bool:
        return self._lookup(model) is not None

    def keys(self) -> Iterable[str]:
        return self.prices.keys()

    def items(self) -> Iterable[tuple[str, tuple[float, float]]]:
        return self.prices.items()

    def values(self) -> Iterable[tuple[float, float]]:
        return self.prices.values()

    def __iter__(self) -> Iterator[str]:
        return iter(self.prices)

    def __len__(self) -> int:
        return len(self.prices)

    def __repr__(self) -> str:
        return f"PricingTable({self.prices!r})"


class CostEstimator:
    """Estimated USD for one call from its token counts and a PricingTable (from_env by default)."""

    def __init__(self, pricing: PricingTable | Mapping[str, object] | CostEstimator | None = None, table: PricingTable | None = None, prices: Mapping[str, object] | None = None) -> None:
        if isinstance(pricing, PricingTable):
            self.pricing = pricing
        elif isinstance(table, PricingTable):
            self.pricing = table
        elif prices is not None or isinstance(pricing, dict):
            self.pricing = PricingTable(pricing if isinstance(pricing, dict) else prices)
        elif isinstance(pricing, CostEstimator):
            self.pricing = pricing.pricing
        else:
            self.pricing = PricingTable.from_env()
        self.table: PricingTable = self.pricing

    def rate_for(self, model: str | None) -> tuple[float, float] | None:
        return self.pricing.rate_for(model)

    def rate(self, model: str | None) -> tuple[float, float] | None:
        return self.rate_for(model)

    def estimate(self, model: str | None, tokens: Mapping[str, int | float] | TokenCounter | int | float | None = None, **more: int | float) -> float | None:
        """Estimated USD for one call, or None when the model has no known price (cost unknown, never 0).
        Cache reads and writes are billed at the input rate: a conservative estimate. Thinking tokens are billed at the
        output rate (no separate thinking rate is known), so the USD estimate covers every kind BILLED_TOKENS counts.
        `tokens` is a token dict (or a TokenCounter); counts may also be passed as keywords. A malformed FLOW_PRICE raises ValueError."""
        if isinstance(tokens, TokenCounter):
            src = dict(tokens.tokens)
        elif isinstance(tokens, dict):
            src = dict(tokens)
        elif tokens is None:
            src = {}
        elif isinstance(tokens, (int, float)):
            src = {"input_tokens": tokens}
        else:
            raise TypeError(f"tokens must be a dict, a TokenCounter or a number, got {type(tokens).__name__}")
        src.update(more)
        rates = self.rate_for(model)
        if rates is None:
            return None
        rate_in, rate_out = rates
        billed_in = float(src.get("input_tokens", 0)) + float(src.get("cache_read", 0)) + float(src.get("cache_create", 0))
        billed_out = float(src.get("output_tokens", 0)) + float(src.get("thinking", 0))
        return (billed_in * rate_in + billed_out * rate_out) / 1_000_000

    def cost(self, model: str | None, tokens: Mapping[str, int | float] | TokenCounter | int | float | None = None, **more: int | float) -> float | None:
        return self.estimate(model, tokens, **more)

    def estimate_cost(self, model: str | None, tokens: Mapping[str, int | float] | TokenCounter | int | float | None = None, **more: int | float) -> float | None:
        return self.estimate(model, tokens, **more)

    def over_budget(self, model: str | None, tokens: Mapping[str, int | float] | TokenCounter | int | float | None, budget: float) -> bool:
        """False when the cost is unknown: the USD cap cannot be enforced then (the token budget still is)."""
        est = self.estimate(model, tokens)
        return est is not None and est > budget

    __call__ = estimate


def estimate_cost(model: str | None, tokens: Mapping[str, int | float] | TokenCounter | int | float | None = None, pricing: PricingTable | Mapping[str, object] | None = None, **more: int | float) -> float | None:
    return CostEstimator(pricing).estimate(model, tokens, **more)


def estimate_spent(model: str | None, tokens: Mapping[str, int | float] | TokenCounter | None) -> float | None:
    """USD for a call that is ALREADY PAID: never raises. None = unknown (no price, or a malformed FLOW_PRICE_<MODEL>),
    and the unknown is logged once per model. The ValueError text names the env var, never its value."""
    try:
        est = CostEstimator().estimate(model, tokens)
    except ValueError as e:
        _log.warning("malformed price, USD cost unknown for this call: %s", e)
        return None
    if est is None:
        warn_unknown(model)
    return est


def warn_unknown(model: str | None) -> None:
    """Log once per model that its USD cost is unknown. The token budget still applies; only the USD cap cannot."""
    key = (model or "").strip().lower()
    if key in _warned:
        return
    _warned.add(key)
    _log.warning("no price for model %r: USD cost unknown (set FLOW_PRICE_<MODEL>); the token budget still applies, the USD cap does not", model)
