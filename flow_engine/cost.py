"""Centralized token and cost accounting: the single source of truth for billable tokens and USD estimates.

TokenCounter counts what a plan budget bills (fresh input, cache writes, output, thinking; cache reads only
when FLOW_BUDGET_CACHE_READ=1). PricingTable maps a model id to USD per million tokens (input, output).
CostEstimator turns a token dict into estimated USD. agy reports tokens, not dollars, so run_agy estimates
through here; claude and the api backend report their own USD and keep it.

Prices are estimates, not the provider's price list, and can be overridden per model with
FLOW_PRICE_<MODEL> (the apiprice.py naming): either "input,output" or the 4-part
"input,cache_read,cache_create,output" form, in USD per million tokens. A model with no price uses the
fallback rate, deliberately high so an unknown model cannot overspend silently.
"""

import os
import re

BILLED_TOKENS = ("input_tokens", "cache_create", "output_tokens", "thinking")  # always billed; cache_read only with FLOW_BUDGET_CACHE_READ=1

# USD per million tokens (input, output) for the agy models in use. Keys are regexes matched against the
# model id; the longest matching key wins. These are estimates: check them against the provider's price list.
DEFAULT_PRICES = {r"gpt-?oss.*120b": (0.15, 0.60), r"gemini.*flash": (0.30, 2.50), "gemini-4-hydrogen": (0.10, 0.40)}
AGY_PRICES = DEFAULT_PRICES  # backward-compatible alias: the table moved here from agents.py
FALLBACK_RATE = (5.0, 25.0)  # a model not in the table is billed at this rate, deliberately high
AGY_FALLBACK_RATE = FALLBACK_RATE

_BACKEND_PREFIX = re.compile(r"^(agy|claude|opencode|api):(.+)$")


def _env_name(model):
    return "FLOW_PRICE_" + re.sub(r"[^A-Z0-9]", "_", (model or "").upper())


def _norm_key(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _bare_model(m):
    hit = _BACKEND_PREFIX.match(m or "")
    return hit.group(2) if hit else m


def _rate_tuple(value, what="price"):
    try:
        parts = tuple(value)
    except TypeError:
        raise ValueError(f"{what} needs (input, output) USD per million tokens, got {value!r}")
    if len(parts) == 2:
        return parts
    if len(parts) == 4:  # apiprice form (input, cache_read, cache_create, output): cache is billed at the input rate here
        return (parts[0], parts[3])
    raise ValueError(f"{what} needs 2 (input,output) or 4 (input,cache_read,cache_create,output) numbers, got {value!r}")


def _parse_price_env(name, raw):
    parts = [p.strip() for p in str(raw).split(",")]
    if len(parts) not in (2, 4) or any(p == "" for p in parts):
        raise ValueError(f"{name} needs 2 (input,output) or 4 (input,cache_read,cache_create,output) numbers, got {raw!r}")
    try:
        nums = tuple(float(p) for p in parts)
    except ValueError as e:
        raise ValueError(f"{name} needs numeric prices, got {raw!r}") from e
    return (nums[0], nums[1]) if len(nums) == 2 else (nums[0], nums[3])


class TokenCounter:
    """Token totals for one plan or one call, with the budget's billable rules."""

    def __init__(self, tokens=None, **more):
        self.tokens = {}
        if tokens is not None:
            self.add(tokens)
        if more:
            self.add(more)

    def add(self, tokens=None, **more):
        """Merge a token dict (or keyword counts) into the totals. Returns self for chaining."""
        if isinstance(tokens, TokenCounter):
            tokens = tokens.tokens
        for src in (tokens or {}, more):
            for k, v in src.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    self.tokens[k] = self.tokens.get(k, 0) + v
        return self

    update = add

    def _src(self, tokens):
        if tokens is None:
            return self.tokens
        return tokens.tokens if isinstance(tokens, TokenCounter) else tokens

    def billable_tokens(self, tokens=None):
        """Tokens the budget counts: input, cache writes, output and thinking. Cache reads count only when FLOW_BUDGET_CACHE_READ=1."""
        t = self._src(tokens)
        n = sum(t.get(k, 0) for k in BILLED_TOKENS)
        return n + (t.get("cache_read", 0) if os.environ.get("FLOW_BUDGET_CACHE_READ") == "1" else 0)

    def billable(self, tokens=None):
        return self.billable_tokens(tokens)

    def cache_read_tokens(self, tokens=None):
        return self._src(tokens).get("cache_read", 0)

    def total(self, tokens=None):
        """Every counted token kind summed, cache reads included."""
        return sum(v for v in self._src(tokens).values() if isinstance(v, (int, float)) and not isinstance(v, bool))

    @staticmethod
    def token_budget():
        """FLOW_PLAN_MAX_TOKENS: billable tokens one plan may spend. 0 (the default) means no token budget."""
        return int(os.environ.get("FLOW_PLAN_MAX_TOKENS") or 0)

    def summary(self, tokens=None):
        """budget and left are None when no token budget is set, as plan.status always showed them."""
        budget = self.token_budget()
        used = self.billable_tokens(tokens)
        return {"billable": used, "cache_read": self.cache_read_tokens(tokens), "budget": budget or None,
                "left": budget - used if budget else None}

    def to_dict(self):
        return dict(self.tokens)

    def __repr__(self):
        return f"TokenCounter({self.tokens!r})"


def billable_tokens(tokens):
    return TokenCounter(tokens).billable_tokens()


def billable(tokens):
    """Tokens the budget counts for a raw token dict; moved here from plan.py (plan.py historically defined it)."""
    return TokenCounter(tokens).billable_tokens()


def total_tokens(tokens):
    return TokenCounter(tokens).total()


def token_budget():
    return TokenCounter.token_budget()


def token_summary(state):
    """Token totals for a plan state dict (or a raw token dict): billable, cache_read, budget, left."""
    t = state.get("tokens") if isinstance(state, dict) else None
    if not isinstance(t, dict):
        t = state if isinstance(state, dict) else {}
    return TokenCounter(t).summary()


def sum_tokens(calls):
    """Per-counter total of ledger rows (state['calls']): state['tokens'] starts from the planning calls so it agrees with them."""
    total = {}
    for c in calls or []:
        if isinstance(c, dict):
            for k, v in c.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    total[k] = total.get(k, 0) + v
    return total


class PricingTable:
    """model -> (input_per_m, output_per_m) USD, with regex keys, FLOW_PRICE_<MODEL> overrides and a fallback rate."""

    def __init__(self, prices=None, fallback=None, *, fallback_rate=None, default_rate=None, env_prices=None, environ=None):
        chosen = fallback if fallback is not None else fallback_rate if fallback_rate is not None else default_rate
        self.fallback = _rate_tuple(FALLBACK_RATE if chosen is None else chosen, "fallback rate")
        self.prices = {str(k): _rate_tuple(v, f"price for {k!r}") for k, v in (DEFAULT_PRICES if prices is None else prices).items()}
        self._env_prices = {}  # normalized model key -> (env name, raw value), parsed lazily on lookup
        self._env_cache = {}
        self._environ = environ
        for k, v in (env_prices or {}).items():
            if isinstance(v, str):
                name = _env_name(k)
                self._env_prices[_norm_key(k)] = (name, v)
            else:
                self.prices[str(k)] = _rate_tuple(v, f"price for {k!r}")
        self.fallback_rate = self.fallback

    @classmethod
    def from_env(cls, environ=None):
        """Defaults plus every FLOW_PRICE_<MODEL> in the environment. Values stay raw until their model is
        priced, so a malformed price for an unrelated model cannot break an agy call that never uses it."""
        env = os.environ if environ is None else environ
        table = cls(environ=environ)
        for name, raw in env.items():
            if name.startswith("FLOW_PRICE_") and len(name) > len("FLOW_PRICE_"):
                table._env_prices[_norm_key(name[len("FLOW_PRICE_"):])] = (name, raw)
        return table

    def _env(self):
        return os.environ if self._environ is None else self._environ

    def _parse_cached(self, name, raw):
        key = (name, raw)
        if key not in self._env_cache:
            self._env_cache[key] = _parse_price_env(name, raw)
        return self._env_cache[key]

    def _lookup(self, model):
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
        keys = []
        for cand in candidates:
            for k in self.prices:
                try:
                    if re.search(k, cand):
                        keys.append(k)
                except re.error:
                    continue
        return self.prices[max(keys, key=len)] if keys else None

    def rate_for(self, model):
        """(input, output) USD per million tokens for a model id; the fallback rate when nothing matches."""
        found = self._lookup(model)
        return found if found is not None else self.fallback

    def rate(self, model):
        return self.rate_for(model)

    def price_for(self, model):
        return self.rate_for(model)

    def get(self, model, default=None):
        found = self._lookup(model)
        return found if found is not None else default

    def __getitem__(self, model):
        return self.rate_for(model)

    def __contains__(self, model):
        return self._lookup(model) is not None

    def keys(self):
        return self.prices.keys()

    def items(self):
        return self.prices.items()

    def values(self):
        return self.prices.values()

    def __iter__(self):
        return iter(self.prices)

    def __len__(self):
        return len(self.prices)

    def __repr__(self):
        return f"PricingTable({self.prices!r}, fallback={self.fallback!r})"


class CostEstimator:
    """Estimated USD for one call from its token counts and a PricingTable (from_env by default)."""

    def __init__(self, pricing=None, table=None, prices=None, fallback=None):
        if isinstance(pricing, PricingTable):
            self.pricing = pricing
        elif isinstance(table, PricingTable):
            self.pricing = table
        elif prices is not None or isinstance(pricing, dict):
            self.pricing = PricingTable(pricing if isinstance(pricing, dict) else prices, fallback=fallback)
        elif isinstance(pricing, CostEstimator):
            self.pricing = pricing.pricing
        else:
            self.pricing = PricingTable.from_env()
        self.table = self.pricing

    def rate_for(self, model):
        return self.pricing.rate_for(model)

    def rate(self, model):
        return self.rate_for(model)

    def estimate(self, model, tokens=None, **more) -> float:
        """Estimated USD for one call. Cache reads and writes are billed at the input rate: a conservative estimate.
        `tokens` is a token dict (or a TokenCounter); counts may also be passed as keywords."""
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
        rate_in, rate_out = self.rate_for(model)
        billed_in = src.get("input_tokens", 0) + src.get("cache_read", 0) + src.get("cache_create", 0)
        return (billed_in * rate_in + src.get("output_tokens", 0) * rate_out) / 1_000_000

    def cost(self, model, tokens=None, **more) -> float:
        return self.estimate(model, tokens, **more)

    def estimate_cost(self, model, tokens=None, **more) -> float:
        return self.estimate(model, tokens, **more)

    def over_budget(self, model, tokens, budget) -> bool:
        return self.estimate(model, tokens) > budget

    __call__ = estimate


def estimate_cost(model, tokens=None, pricing=None, **more) -> float:
    return CostEstimator(pricing).estimate(model, tokens, **more)
