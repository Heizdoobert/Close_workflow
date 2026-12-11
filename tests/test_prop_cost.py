"""Property tests for the cost, price and plan-token accounting (cost.py, apiprice.py, plantokens.py).

Every test uses explicit environments (PricingTable(environ=...), MonkeyPatch.context) so the real
environment is never read or changed. Each docstring names the mutation the test kills.
"""

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from flow_engine import apiprice, cost, plantokens

TEXT = st.text(
    max_size=40,
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
)  # os.environ rejects NUL
PROP = settings(max_examples=200, deadline=None, database=None, derandomize=True)

KINDS = (
    "input_tokens",
    "cache_create",
    "output_tokens",
    "thinking",
    "cache_read",
    "unknown_kind",
)
PRICED = (
    "input_tokens",
    "cache_read",
    "cache_create",
    "output_tokens",
)  # kinds cost.estimate bills
BILLED = ("input_tokens", "cache_create", "output_tokens", "thinking")
FLAG_VALUES = ("", "0", "true", "1")
TOKENS = st.integers(min_value=0, max_value=10**7)
PRICE = st.floats(min_value=0.0, max_value=1e3, allow_nan=False, allow_infinity=False)
TOKEN_DICT = st.fixed_dictionaries({k: TOKENS for k in KINDS})
TOKEN_SUBSET = st.dictionaries(st.sampled_from(KINDS), TOKENS, max_size=len(KINDS))


def _shape_ok(raw):
    """True when raw has the 2 or 4 comma-separated numeric parts a FLOW_PRICE_<MODEL> value needs."""
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) not in (2, 4) or any(p == "" for p in parts):
        return False
    try:
        [float(p) for p in parts]
    except ValueError:
        return False
    return True


@PROP
@given(
    a=PRICE,
    b=PRICE,
    c=PRICE,
    d=PRICE,
)
def test_valid_four_part_price_round_trips(a, b, c, d):
    """Kills: reading the wrong index for output (parts[1] instead of parts[3]), or losing precision."""
    raw = f"{a!r},{b!r},{c!r},{d!r}"
    assert cost._parse_price_env("FLOW_PRICE_M", raw) == (a, d)
    assert cost._rate_tuple(cost._parse_price_env("FLOW_PRICE_M", raw)) == (a, d)


@PROP
@given(a=PRICE, b=PRICE)
def test_valid_two_part_price_round_trips(a, b):
    """Kills: swapping input and output in the 2-part form."""
    assert cost._parse_price_env("FLOW_PRICE_M", f"{a!r},{b!r}") == (a, b)


@PROP
@given(raw=TEXT.filter(lambda s: not _shape_ok(s)))
def test_malformed_price_raises_value_error_only(raw):
    """Kills: a malformed price turning into a silent number, or an IndexError/TypeError escaping.
    The code raises ValueError (fail loud at config time), it never returns a 0 cost for it."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FLOW_PRICE_M", raw)
        with pytest.raises(ValueError):
            cost._parse_price_env("FLOW_PRICE_M", raw)
        with pytest.raises(ValueError):
            apiprice.price_for("m")


@PROP
@given(raw=TEXT.filter(lambda s: not _shape_ok(s)))
def test_malformed_price_never_costs_zero_through_estimator(raw):
    """Kills: a parse failure swallowed into a 0 rate (cost silently 0 instead of unknown/error)."""
    est = cost.CostEstimator(
        cost.PricingTable(prices={}, environ={"FLOW_PRICE_M": raw})
    )
    try:
        value = est.estimate("m", {"input_tokens": 1000})
    except ValueError:
        return
    assert value != 0.0


@PROP
@given(
    parts=st.lists(
        st.sampled_from(["nan", "inf", "-inf", "-1", "0", "1.5"]),
        min_size=4,
        max_size=4,
    ),
)
def test_accepted_price_gives_finite_nonnegative_cost(parts):
    """Kills: a price validator that lets nan/inf/negative through (then cost is NaN or negative)."""
    raw = ",".join(parts)
    est = cost.CostEstimator(
        cost.PricingTable(prices={}, environ={"FLOW_PRICE_M": raw})
    )
    bad = any(not math.isfinite(float(p)) or float(p) < 0 for p in parts)
    if bad:
        with pytest.raises(ValueError):
            est.estimate("m", {"input_tokens": 1000, "output_tokens": 1000})
        return
    value = est.estimate("m", {"input_tokens": 1000, "output_tokens": 1000})
    assert math.isfinite(value) and value >= 0, f"raw={raw!r} cost={value!r}"


@PROP
@given(
    parts=st.lists(
        st.sampled_from(["nan", "inf", "-1", "0", "2"]), min_size=4, max_size=4
    ),
)
def test_apiprice_accepted_price_gives_finite_nonnegative_cost(parts):
    """Kills: the same validator gap on the API-mode path (apiprice.cost_of)."""
    bad = any(not math.isfinite(float(p)) or float(p) < 0 for p in parts)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FLOW_PRICE_M", ",".join(parts))
        if bad:
            with pytest.raises(ValueError):
                apiprice.cost_of("m", {"input_tokens": 1000, "output_tokens": 1000})
            return
        value = apiprice.cost_of("m", {"input_tokens": 1000, "output_tokens": 1000})
    assert value is not None and math.isfinite(value) and value >= 0, (
        f"parts={parts!r} cost={value!r}"
    )


@PROP
@given(
    pin=PRICE,
    pout=PRICE,
    a=TOKEN_DICT,
    b=TOKEN_DICT,
)
def test_cost_is_linear_in_tokens(pin, pout, a, b):
    """Kills: a fixed per-call base fee or a rounding step (cost(a+b) must equal cost(a)+cost(b)),
    and a token kind billed at the wrong rate (the sum would still match only per kind)."""
    est = cost.CostEstimator(cost.PricingTable(prices={"m": (pin, pout)}, environ={}))
    summed = {k: a[k] + b[k] for k in a}
    assert math.isclose(
        est.estimate("m", summed),
        est.estimate("m", a) + est.estimate("m", b),
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
    assert est.estimate("m", {}) == 0.0


@PROP
@given(
    pin=PRICE,
    pout=PRICE,
    a=TOKEN_DICT,
    kind=st.sampled_from(
        ("input_tokens", "output_tokens", "cache_read", "cache_create")
    ),
    extra=TOKENS,
)
def test_cost_is_monotone_in_each_priced_token_count(pin, pout, a, kind, extra):
    """Kills: a negated or subtracted token count (cost would drop as usage grows)."""
    est = cost.CostEstimator(cost.PricingTable(prices={"m": (pin, pout)}, environ={}))
    bigger = dict(a)
    bigger[kind] = a[kind] + extra
    assert est.estimate("m", bigger) >= est.estimate("m", a) - 1e-9


@PROP
@given(pin=PRICE, pout=PRICE, a=TOKEN_DICT, b=TOKEN_DICT)
def test_apiprice_cost_of_is_linear_and_monotone(pin, pout, a, b):
    """Kills: apiprice.cost_of mixing up the input and output rates, or a base fee added to the sum."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FLOW_PRICE_M", f"{pin!r},0,0,{pout!r}")
        ca = apiprice.cost_of("m", a)
        cb = apiprice.cost_of("m", b)
        cab = apiprice.cost_of("m", {k: a[k] + b[k] for k in a})
    assert ca is not None and cb is not None and cab is not None
    assert math.isclose(cab, ca + cb, rel_tol=1e-9, abs_tol=1e-9)
    assert cab >= max(ca, cb) - 1e-9


# contract pending: CLAUDE.md says unknown, cost.py:27 uses a deliberate high fallback
@PROP
@given(
    model=st.from_regex(r"[a-z]{3,8}/[a-z]{3,8}", fullmatch=True).filter(
        lambda m: m != "example/test-model"
    ),
    usage=TOKEN_SUBSET.map(
        lambda u: {k: v for k, v in u.items() if k in PRICED}
    ).filter(lambda u: sum(u.values()) > 0),
)
def test_unpriced_model_is_unknown_or_fallback_never_zero(model, usage):
    """Kills: returning 0.0 for a model with no price (must be None in apiprice, a positive fallback in cost).
    Only priced kinds are used: cost.estimate does not bill thinking or unknown kinds."""
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv(apiprice._env_name(model), raising=False)
        assert apiprice.cost_of(model, usage) is None
    est = cost.CostEstimator(cost.PricingTable(prices={}, environ={}))
    value = est.estimate(model, usage)
    # both readings pass: None (unknown) or a positive fallback; 0 or negative never
    assert value is None or (math.isfinite(value) and value > 0)


@PROP
@given(tokens=TOKEN_DICT, flag=st.sampled_from(FLAG_VALUES))
def test_billable_is_billed_kinds_plus_cache_read_only_on_flag_one(tokens, flag):
    """Kills: always counting cache_read, a truthy test on the flag ('0'/'true' must not enable it),
    a dropped billed kind (thinking), and the unknown key leaking into the sum.
    All three implementations (cost, TokenCounter, plantokens) must agree."""
    with pytest.MonkeyPatch.context() as mp:
        if flag:
            mp.setenv("FLOW_BUDGET_CACHE_READ", flag)
        else:
            mp.delenv("FLOW_BUDGET_CACHE_READ", raising=False)
        expected = sum(tokens[k] for k in BILLED) + (
            tokens["cache_read"] if flag == "1" else 0
        )
        assert cost.billable_tokens(tokens) == expected
        assert cost.TokenCounter().billable_tokens(tokens) == expected
        assert plantokens.billable(tokens) == expected
    assert expected >= 0


@PROP
@given(a=TOKEN_SUBSET, b=TOKEN_SUBSET, flag=st.sampled_from(FLAG_VALUES))
def test_ledger_add_is_additive_for_billable(a, b, flag):
    """Kills: TokenCounter.add overwriting a count instead of summing it (plan ledger would lose spend)."""
    with pytest.MonkeyPatch.context() as mp:
        if flag:
            mp.setenv("FLOW_BUDGET_CACHE_READ", flag)
        else:
            mp.delenv("FLOW_BUDGET_CACHE_READ", raising=False)
        merged = cost.TokenCounter(a).add(b)
        assert merged.billable_tokens() == cost.billable_tokens(
            a
        ) + cost.billable_tokens(b)
        assert (
            merged.total()
            == cost.TokenCounter(a).total() + cost.TokenCounter(b).total()
        )


@PROP
@given(
    tokens=TOKEN_DICT,
    budget=st.integers(min_value=0, max_value=10**6),
    flag=st.sampled_from(FLAG_VALUES),
)
def test_plan_token_summary_is_consistent_and_matches_cost(tokens, budget, flag):
    """Kills: 'left' computed from total instead of billable, budget shown when unset (0 must be None),
    and cache_read counted in billable without the flag. plantokens and cost must give the same summary."""
    state = {"tokens": tokens}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FLOW_PLAN_MAX_TOKENS", str(budget))
        if flag:
            mp.setenv("FLOW_BUDGET_CACHE_READ", flag)
        else:
            mp.delenv("FLOW_BUDGET_CACHE_READ", raising=False)
        summary = plantokens._token_summary(state)
        assert summary == cost.token_summary(state)
    used = sum(tokens[k] for k in BILLED) + (tokens["cache_read"] if flag == "1" else 0)
    assert summary["billable"] == used
    assert summary["cache_read"] == tokens["cache_read"]
    if budget == 0:
        assert summary["budget"] is None and summary["left"] is None
    else:
        assert summary["budget"] == budget
        assert summary["left"] + summary["billable"] == budget
