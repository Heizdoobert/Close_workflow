"""Behaviour tests for flow_engine.cost: token counting, price lookup, USD estimates, unknown-cost handling.

Each test pins one observable result (a count, a price, a None for unknown, a logged warning) that the
mutation run showed no existing test pinned. The invariants stay in test_prop_cost.py.
Prices are chosen so the arithmetic is exact: 2.0 USD input and 4.0 USD output per million tokens.
"""

import logging
import os

import pytest

from flow_engine import cost
from flow_engine.cost import (
    CostEstimator,
    PricingTable,
    TokenCounter,
    billable,
    billable_tokens,
    estimate_cost,
    estimate_spent,
    token_budget,
    token_summary,
    total_tokens,
    warn_unknown,
)

M = {"m": (2.0, 4.0)}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("FLOW_BUDGET_CACHE_READ", raising=False)
    monkeypatch.delenv("FLOW_PLAN_MAX_TOKENS", raising=False)
    for name in list(os.environ):  # a real FLOW_PRICE_* must not leak into a lookup
        if name.startswith("FLOW_PRICE_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(cost, "_warned", set())


def cost_records(caplog):
    return [r for r in caplog.records if r.name == "flow_engine.cost" and r.levelno == logging.WARNING]


# --- TokenCounter -------------------------------------------------------------------------------

def test_add_merges_a_counter_and_keyword_counts():
    t = TokenCounter({"input_tokens": 3}).add(TokenCounter({"output_tokens": 2}), thinking=1)
    assert t.to_dict() == {"input_tokens": 3, "output_tokens": 2, "thinking": 1}


def test_constructor_keywords_are_counted():
    assert TokenCounter(input_tokens=5).to_dict() == {"input_tokens": 5}


def test_add_sums_a_repeated_kind():
    assert TokenCounter({"input_tokens": 1}).add({"input_tokens": 2}).to_dict() == {"input_tokens": 3}


def test_add_ignores_bools_strings_and_none():
    t = TokenCounter({"input_tokens": True, "output_tokens": "7", "cache_read": 4, "thinking": None})
    assert t.to_dict() == {"cache_read": 4}


def test_to_dict_is_a_copy():
    t = TokenCounter({"input_tokens": 1})
    t.to_dict()["input_tokens"] = 99
    assert t.to_dict() == {"input_tokens": 1}


def test_explicit_dict_is_billed_instead_of_the_counter_totals():
    t = TokenCounter({"input_tokens": 1})
    assert t.billable_tokens({"output_tokens": 5}) == 5
    assert t.billable({"output_tokens": 5}) == 5
    assert t.billable() == 1


def test_billable_accepts_another_counter():
    assert TokenCounter().billable_tokens(TokenCounter({"input_tokens": 4, "cache_read": 9})) == 4


def test_cache_read_default_is_zero_and_explicit_dict_is_used():
    assert TokenCounter({"input_tokens": 3}).cache_read_tokens() == 0
    assert TokenCounter({"cache_read": 4}).cache_read_tokens() == 4
    assert TokenCounter().cache_read_tokens({"cache_read": 7}) == 7
    assert TokenCounter({"cache_read": 4}).cache_read_tokens({"input_tokens": 1}) == 0


def test_total_sums_every_numeric_kind_but_not_bools_strings_or_none():
    assert TokenCounter({"input_tokens": 2, "cache_read": 3, "flag": True, "note": "x"}).total() == 5
    assert TokenCounter().total({"output_tokens": 1.5, "bad": None, "bool": False}) == 1.5


def test_token_budget_is_zero_when_unset_and_reads_the_env(monkeypatch):
    assert TokenCounter.token_budget() == 0
    assert token_budget() == 0
    monkeypatch.setenv("FLOW_PLAN_MAX_TOKENS", "500")
    assert token_budget() == 500


def test_summary_reports_budget_used_cache_and_left(monkeypatch):
    monkeypatch.setenv("FLOW_PLAN_MAX_TOKENS", "10")
    assert TokenCounter({"input_tokens": 4, "cache_read": 2}).summary() == {"billable": 4, "cache_read": 2, "budget": 10, "left": 6}


def test_summary_of_an_explicit_dict_ignores_the_counter_totals(monkeypatch):
    monkeypatch.setenv("FLOW_PLAN_MAX_TOKENS", "10")
    assert TokenCounter({"input_tokens": 100}).summary({"output_tokens": 3, "cache_read": 5}) == {
        "billable": 3, "cache_read": 5, "budget": 10, "left": 7}


def test_summary_without_a_budget_reports_none_for_budget_and_left():
    assert TokenCounter({"input_tokens": 2}).summary() == {"billable": 2, "cache_read": 0, "budget": None, "left": None}


def test_module_level_helpers_read_the_given_dict():
    assert billable({"input_tokens": 3, "cache_read": 9}) == 3
    assert billable_tokens({"output_tokens": 2}) == 2
    assert total_tokens({"input_tokens": 2, "cache_read": 3}) == 5


def test_token_summary_reads_plan_state_tokens_or_a_raw_dict(monkeypatch):
    monkeypatch.setenv("FLOW_PLAN_MAX_TOKENS", "100")
    assert token_summary({"tokens": {"input_tokens": 30}}) == {"billable": 30, "cache_read": 0, "budget": 100, "left": 70}
    assert token_summary({"input_tokens": 4})["billable"] == 4


def test_token_summary_of_a_non_dict_or_a_non_dict_tokens_entry_is_zero():
    assert token_summary([1, 2])["billable"] == 0
    assert token_summary({"tokens": "bad"})["billable"] == 0


# --- PricingTable: construction ----------------------------------------------------------------

def test_default_table_has_the_builtin_prices():
    t = PricingTable()
    assert t.rate("gpt-oss-120b") == (0.15, 0.60)
    assert t.rate("gemini-4-hydrogen") == (0.10, 0.40)
    assert t.rate("gemini-3-flash") == (0.30, 2.50)


def test_custom_prices_are_stored_under_their_string_key():
    t = PricingTable({"Custom": (1.0, 2.0)})
    assert t.rate("custom") == (1.0, 2.0)
    assert t.rate("nope") is None


def test_malformed_constructor_price_names_its_model_in_the_error():
    with pytest.raises(ValueError, match="price for 'bad'"):
        PricingTable({"bad": (1.0, 2.0, 3.0)})
    with pytest.raises(ValueError, match="price for 'bad'"):
        PricingTable({"bad": 5})
    with pytest.raises(ValueError, match="price for 'bad' needs finite"):
        PricingTable({"bad": (float("nan"), 1.0)})


def test_tuple_error_texts_name_the_expected_shape():
    with pytest.raises(ValueError, match=r"needs \(input, output\)"):
        PricingTable({"m": 5})
    with pytest.raises(ValueError, match=r"needs 2 \(input,output\) or 4"):
        PricingTable({"m": (1.0,)})


def test_three_part_price_is_a_value_error_and_four_part_takes_input_and_output():
    with pytest.raises(ValueError, match="needs 2"):
        PricingTable({"m": (1.0, 2.0, 3.0)})
    assert PricingTable({"m": (1.0, 2.0, 3.0, 4.0)}).rate("m") == (1.0, 4.0)


def test_constructor_env_prices_are_parsed_lazily_and_a_malformed_one_names_its_variable():
    t = PricingTable(env_prices={"Some-Model": "4,5"}, environ={})
    assert t.rate("some-model") == (4.0, 5.0)
    with pytest.raises(ValueError, match="FLOW_PRICE_SOME_MODEL"):
        PricingTable(env_prices={"Some-Model": "x"}, environ={}).rate("some-model")


# --- PricingTable: lookup ------------------------------------------------------------------------

def test_prefixed_model_is_priced_by_its_bare_id():
    t = PricingTable()
    assert t.rate("agy:gpt-oss-120b") == (0.15, 0.60)
    assert t.rate_for("api:gpt-oss-120b") == (0.15, 0.60)


def test_upper_case_model_id_still_matches_the_regex_key():
    assert PricingTable().rate("GPT-OSS-120B-MEDIUM") == (0.15, 0.60)


def test_regex_key_matches_a_longer_model_id():
    assert PricingTable().rate("agy:gpt-oss-120b-medium") == (0.15, 0.60)


def test_longest_matching_regex_key_wins():
    assert PricingTable({"z": (1.0, 1.0), "aaaa.*": (2.0, 2.0)}).rate("zaaaa") == (2.0, 2.0)


def test_an_invalid_regex_key_is_skipped_and_the_search_goes_on():
    assert PricingTable({"[unclosed": (9.0, 9.0), "gpt": (2.0, 2.0)}).rate("gpt-4") == (2.0, 2.0)


def test_an_exact_key_beats_a_key_that_only_matches_after_punctuation_is_dropped():
    assert PricingTable({"ab": (1.0, 1.0), "a-b": (2.0, 2.0)}).rate("a-b") == (2.0, 2.0)


def test_punctuation_and_case_are_ignored_when_matching_a_key():
    assert PricingTable({"Gemini-4-Hydrogen": (0.1, 0.4)}).rate("gemini_4_hydrogen") == (0.1, 0.4)
    assert PricingTable({"a-b": (1.0, 1.0)}).rate("ab") == (1.0, 1.0)


def test_letters_and_digits_must_both_match_for_a_normalized_key():
    assert PricingTable({"bar-4": (1.0, 1.0)}).rate("zed-4") is None


def test_price_from_the_environment_is_read_without_an_explicit_environ(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_ZZ_MODEL", "5,6")
    assert PricingTable().rate("zz-model") == (5.0, 6.0)


def test_each_environment_price_keeps_its_own_value(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_AA", "1,1")
    monkeypatch.setenv("FLOW_PRICE_BB", "2,2")
    t = PricingTable()
    assert t.rate("aa") == (1.0, 1.0)
    assert t.rate("bb") == (2.0, 2.0)


def test_env_price_for_the_full_prefixed_id_and_for_the_bare_id(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_AGY_THING", "7,8")
    assert PricingTable().rate("agy:thing") == (7.0, 8.0)
    monkeypatch.delenv("FLOW_PRICE_AGY_THING")
    monkeypatch.setenv("FLOW_PRICE_THING", "5,6")
    assert PricingTable().rate("api:thing") == (5.0, 6.0)


def test_from_env_snapshot_keeps_prices_after_the_source_dict_changes():
    env = {"FLOW_PRICE_SNAP_ME": "3,4", "flow_price_low": "1,1", "OTHER": "5,5"}
    t = PricingTable.from_env(env)
    del env["FLOW_PRICE_SNAP_ME"]
    assert t.rate("snap-me") == (3.0, 4.0)
    assert t.rate("low") is None
    assert t.rate("other") is None


def test_from_env_without_an_argument_reads_the_process_environment(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_PROC_ENV", "2,2")
    assert PricingTable.from_env().rate("proc-env") == (2.0, 2.0)


def test_lookup_helpers_agree_and_unknown_is_none_or_the_default():
    t = PricingTable({"Custom": (1.0, 2.0)})
    assert t.rate("custom") == t.price_for("custom") == t.get("custom") == (1.0, 2.0)
    assert t.get("nope") is None
    assert t.get("nope", (9.0, 9.0)) == (9.0, 9.0)
    assert t.rate(None) is None
    assert "custom" in t and "nope" not in t
    assert t["custom"] == (1.0, 2.0)
    with pytest.raises(KeyError, match="nope"):
        t["nope"]


def test_iteration_and_views_list_the_table():
    t = PricingTable({"Custom": (1.0, 2.0)})
    assert list(t) == ["Custom"]
    assert len(t) == 1
    assert list(t.keys()) == ["Custom"]
    assert list(t.values()) == [(1.0, 2.0)]
    assert list(t.items()) == [("Custom", (1.0, 2.0))]


# --- CostEstimator -------------------------------------------------------------------------------

def test_input_and_output_are_priced_per_million_tokens():
    assert CostEstimator(M).estimate("m", {"input_tokens": 500_000, "output_tokens": 250_000}) == 2.0


def test_estimate_accepts_a_counter_an_int_and_keyword_counts():
    est = CostEstimator(M)
    assert est.estimate("m", TokenCounter({"input_tokens": 500_000})) == 1.0
    assert est.estimate("m", 500_000) == 1.0
    assert est.estimate("m", {"input_tokens": 500_000}, output_tokens=250_000) == 2.0


def test_estimate_without_tokens_is_zero_for_a_priced_model_and_none_otherwise():
    est = CostEstimator(M)
    assert est.estimate("m") == 0.0
    assert est.estimate("nope", {"input_tokens": 1}) is None


def test_estimate_refuses_a_list_of_counts():
    with pytest.raises(TypeError, match="got list"):
        CostEstimator(M).estimate("m", [1, 2])


def test_cache_reads_and_writes_bill_at_the_input_rate():
    est = CostEstimator(M)
    assert est.estimate("m", {"cache_read": 1_000_000}) == 2.0
    assert est.estimate("m", {"cache_create": 1_000_000}) == 2.0


def test_thinking_bills_at_the_output_rate():
    est = CostEstimator(M)
    assert est.estimate("m", {"thinking": 1_000_000}) == 4.0
    assert est.estimate("m", {"output_tokens": 1_000_000}) == 4.0


def test_every_kind_contributes_its_own_component():
    tokens = {"input_tokens": 1_000_000, "cache_read": 1_000_000, "cache_create": 1_000_000,
              "output_tokens": 1_000_000, "thinking": 1_000_000}
    assert CostEstimator(M).estimate("m", tokens) == 14.0  # input side 3 x 2, output side 2 x 4


def test_cost_and_estimate_cost_are_the_same_estimate():
    est = CostEstimator(M)
    tok = {"input_tokens": 500_000, "output_tokens": 250_000}
    assert est.cost("m", tok) == est.estimate_cost("m", tok) == est("m", tok) == 2.0
    assert est.cost("m", input_tokens=500_000) == 1.0
    assert est.estimate_cost("m", input_tokens=500_000) == 1.0


def test_rate_for_and_rate_return_the_table_price():
    est = CostEstimator(M)
    assert est.rate("m") == est.rate_for("m") == (2.0, 4.0)
    assert est.rate("nope") is None


def test_estimator_pricing_sources_are_resolved_in_order(monkeypatch):
    tok = {"input_tokens": 500_000}
    assert CostEstimator(prices=M).estimate("m", tok) == 1.0
    assert CostEstimator(M).estimate("m", tok) == 1.0
    table = PricingTable(M)
    est = CostEstimator(table=table)
    assert est.pricing is table and est.table is table
    assert est.estimate("m", tok) == 1.0
    assert CostEstimator(CostEstimator(M)).estimate("m", tok) == 1.0
    monkeypatch.setenv("FLOW_PRICE_ZZ_EST", "2,4")
    assert CostEstimator().estimate("zz-est", tok) == 1.0


def test_over_budget_is_strict_and_never_trips_on_unknown_cost():
    est = CostEstimator(M)
    tok = {"input_tokens": 500_000}  # 1.0 USD
    assert est.over_budget("m", tok, 0.5) is True
    assert est.over_budget("m", tok, 1.0) is False
    assert est.over_budget("m", tok, 2.0) is False
    assert est.over_budget("nope", tok, 0.0) is False


def test_module_estimate_cost_takes_a_dict_or_a_table():
    assert estimate_cost("m", {"input_tokens": 500_000}, pricing=M) == 1.0
    assert estimate_cost("m", None, pricing=PricingTable(M), input_tokens=500_000) == 1.0
    assert estimate_cost("zz-unpriced-model", {"input_tokens": 1}) is None


def test_malformed_env_price_raises_from_estimate_and_names_the_variable(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_BROKEN", "1")
    with pytest.raises(ValueError, match="FLOW_PRICE_BROKEN"):
        CostEstimator().estimate("broken", {"input_tokens": 1})


# --- estimate_spent and warn_unknown -------------------------------------------------------------

def test_estimate_spent_gives_the_usd_of_a_priced_call(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_SPENT_M", "2,4")
    assert estimate_spent("spent-m", {"input_tokens": 500_000}) == 1.0
    assert estimate_spent("spent-m", TokenCounter({"output_tokens": 250_000})) == 1.0


def test_priced_call_logs_no_unknown_cost_warning(caplog):
    caplog.set_level(logging.WARNING, logger="flow_engine.cost")
    assert estimate_spent("gpt-oss-120b", {"input_tokens": 1_000_000}) == pytest.approx(0.15)
    assert cost_records(caplog) == []


def test_unpriced_model_is_unknown_and_warned_once(caplog):
    caplog.set_level(logging.WARNING, logger="flow_engine.cost")
    assert estimate_spent("no-such-model-xyz", {"input_tokens": 9}) is None
    assert estimate_spent("no-such-model-xyz", {"input_tokens": 9}) is None
    recs = cost_records(caplog)
    assert len(recs) == 1 and "no-such-model-xyz" in recs[0].getMessage()


def test_malformed_price_is_unknown_not_zero_and_logged_without_its_value(monkeypatch, caplog):
    monkeypatch.setenv("FLOW_PRICE_BAD_PRICE", "x,y")
    caplog.set_level(logging.WARNING, logger="flow_engine.cost")
    assert estimate_spent("bad-price", {"input_tokens": 1}) is None
    recs = cost_records(caplog)
    assert len(recs) == 1
    assert "FLOW_PRICE_BAD_PRICE" in recs[0].getMessage()
    assert "x,y" not in recs[0].getMessage()


def test_warn_unknown_logs_a_model_once_whatever_its_case_and_spaces(caplog):
    caplog.set_level(logging.WARNING, logger="flow_engine.cost")
    warn_unknown("Model-A")
    warn_unknown("model-a ")
    warn_unknown("MODEL-A")
    warn_unknown("model-b")
    recs = cost_records(caplog)
    assert len(recs) == 2
    assert "Model-A" in recs[0].getMessage() and "model-b" in recs[1].getMessage()
    assert "unknown" in recs[0].getMessage().lower()  # wording may change; the model name is what matters


def test_a_missing_model_name_is_its_own_key_not_the_key_of_a_model_named_xxxx(caplog):
    caplog.set_level(logging.WARNING, logger="flow_engine.cost")
    warn_unknown(None)
    warn_unknown("XXXX")
    assert len(cost_records(caplog)) == 2


# --- second pass: the survivors of the first cost run ------------------------------------------

def test_four_part_price_rejects_a_nan_output_rate():
    with pytest.raises(ValueError, match="price for 'm' needs finite"):
        PricingTable({"m": (1.0, 2.0, 3.0, float("nan"))})


def test_env_price_with_an_empty_part_names_the_shape(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_GAPPY", "1,,2")
    with pytest.raises(ValueError, match="needs 2"):
        CostEstimator().estimate("gappy", {"input_tokens": 1})


def test_env_nan_price_error_names_its_variable(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_NANNY", "nan,1")
    with pytest.raises(ValueError, match="FLOW_PRICE_NANNY needs finite"):
        CostEstimator().estimate("nanny", {"input_tokens": 1})


def test_constructor_env_prices_dict_takes_tuples_and_names_bad_ones():
    assert PricingTable(env_prices={"Tup": (1.0, 2.0)}, environ={}).rate("tup") == (1.0, 2.0)
    with pytest.raises(ValueError, match="price for 'Bad'"):
        PricingTable(env_prices={"Bad": (1.0,)})


def test_from_env_dict_wins_over_the_process_environment(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_CLASH", "9,9")
    assert PricingTable.from_env({"FLOW_PRICE_CLASH": "3,4"}).rate("clash") == (3.0, 4.0)


def test_no_model_id_is_not_the_key_named_xxxx():
    assert PricingTable({"xxxx": (1.0, 1.0)}).rate(None) is None


def test_env_price_with_an_empty_part_is_a_shape_error(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_HALF", "1,")
    with pytest.raises(ValueError, match="needs 2"):
        CostEstimator().estimate("half", {"input_tokens": 1})


def test_a_bare_flow_price_variable_never_prices_the_empty_model_name():
    env = {"FLOW_PRICE_": "9,9"}
    t = PricingTable.from_env(env)
    del env["FLOW_PRICE_"]
    assert t.rate("") is None
