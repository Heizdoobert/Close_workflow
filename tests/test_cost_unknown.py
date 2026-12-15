"""Cost contract: an unpriced model reports cost unknown (None), never a guessed or zero number; thinking tokens
are billed at the output rate; a malformed FLOW_PRICE_<MODEL> on the agy path never raises after the call is paid."""

import logging
import stat
import sys

import pytest

from flow_engine import agents, cost

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake agy launcher is a POSIX script")

FAKE = '''import json, os
print(json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "done",
                  "usage": {"input_tokens": int(os.environ["FAKE_AGY_IN"]), "output_tokens": int(os.environ["FAKE_AGY_OUT"]),
                            "thinking_tokens": int(os.environ.get("FAKE_AGY_THINK", "0"))}}))
'''


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE)
    launcher = tmp_path / "agy"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FLOW_AGY", str(launcher))
    monkeypatch.setenv("FLOW_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("FLOW_CLAUDE", str(tmp_path / "no-claude-here"))
    monkeypatch.setattr(cost, "_warned", set())  # the once-per-model warning starts fresh in each test
    monkeypatch.setenv("FAKE_AGY_IN", "1000")
    monkeypatch.setenv("FAKE_AGY_OUT", "500")
    monkeypatch.setenv("FAKE_AGY_THINK", "0")
    return tmp_path


def test_unpriced_model_estimate_is_unknown_not_a_number():
    est = cost.CostEstimator(cost.PricingTable(prices={}, environ={}))
    assert est.estimate("mystery-model-9", {"input_tokens": 1000, "output_tokens": 500}) is None
    assert est.pricing.rate_for("mystery-model-9") is None


def test_thinking_tokens_are_billed_at_the_output_rate():
    est = cost.CostEstimator(cost.PricingTable(prices={"m": (1.0, 4.0)}, environ={}))
    assert est.estimate("m", {"input_tokens": 0, "output_tokens": 0, "thinking": 1_000_000}) == pytest.approx(4.0)
    assert est.estimate("m", {"input_tokens": 1_000_000, "output_tokens": 500_000, "thinking": 500_000}) == pytest.approx(1.0 + 4.0 * 1.0)


def test_unknown_cost_call_succeeds_and_is_not_blocked_by_a_usd_cap(fake_agy, monkeypatch, caplog):
    monkeypatch.delenv("FLOW_PRICE_MYSTERY_MODEL_9", raising=False)
    with caplog.at_level(logging.WARNING, logger="flow_engine"):
        res = agents.run_agy("mystery-model-9", "hello", agents.Opts(str(fake_agy), budget=0.000001))
    assert res.ok and not res.over_budget
    assert res.cost is None
    assert res.tokens["input_tokens"] == 1000
    assert sum("mystery-model-9" in r.getMessage() for r in caplog.records) == 1  # warned once, naming the model


def test_agents_call_sums_an_unknown_cost_as_a_finite_number(fake_agy, monkeypatch):
    monkeypatch.delenv("FLOW_PRICE_MYSTERY_MODEL_9", raising=False)
    res, spent, tokens = agents.call(["agy:mystery-model-9"], "hello", agents.Opts(str(fake_agy), budget=1.0), [])
    assert res.ok and isinstance(spent, float) and spent == 0.0
    assert tokens["input_tokens"] == 1000


def test_agy_thinking_tokens_are_in_the_estimate(fake_agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_IN", "0")
    monkeypatch.setenv("FAKE_AGY_OUT", "0")
    monkeypatch.setenv("FAKE_AGY_THINK", "1000000")
    res = agents.run_agy("gemini-4-hydrogen", "hello", agents.Opts(str(fake_agy), budget=5.0))
    assert res.ok and res.cost == pytest.approx(0.40)  # hydrogen output rate, the thinking tokens billed as output


def test_malformed_price_on_agy_path_is_unknown_and_never_raises_after_the_call(fake_agy, monkeypatch, caplog):
    secret_value = "9.9.9,SECRETVALUE"
    monkeypatch.setenv("FLOW_PRICE_GPT_OSS_120B_MEDIUM", secret_value)
    with caplog.at_level(logging.WARNING, logger="flow_engine"):
        res = agents.run_agy("gpt-oss-120b-medium", "hello", agents.Opts(str(fake_agy), budget=5.0))
    assert res.ok, res.error  # the paid answer is kept, not turned into an exception
    assert res.cost is None
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "FLOW_PRICE_GPT_OSS_120B_MEDIUM" in text
    assert "SECRETVALUE" not in text and "9.9.9" not in text  # the value is never logged


def test_unknown_cost_is_counted_on_the_call_result(fake_agy):
    res, spent, tokens = agents.call(["agy:mystery-model-9"], "hello", agents.Opts(str(fake_agy), budget=1.0), [])
    assert res.ok and res.cost is None
    assert res.unknown_cost == 1  # one attempt paid without a known price
    assert spent == 0.0 and tokens["input_tokens"] == 1000


def test_priced_call_has_no_unknown_cost(fake_agy, monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_MYSTERY_MODEL_9", "1,2")
    res, spent, _ = agents.call(["agy:mystery-model-9"], "hello", agents.Opts(str(fake_agy), budget=1.0), [])
    assert res.ok and res.unknown_cost == 0 and spent > 0


def test_unknown_price_warning_is_logged_once_per_model_across_calls(fake_agy, monkeypatch, caplog):
    monkeypatch.delenv("FLOW_PRICE_MYSTERY_MODEL_9", raising=False)
    with caplog.at_level(logging.WARNING, logger="flow_engine"):
        for _ in range(3):
            agents.run_agy("mystery-model-9", "hello", agents.Opts(str(fake_agy), budget=1.0))
    assert sum("mystery-model-9" in r.getMessage() for r in caplog.records) == 1


def test_warn_unknown_dedupes_per_model_ignoring_case_and_spaces(monkeypatch, caplog):
    monkeypatch.setattr(cost, "_warned", set())
    with caplog.at_level(logging.WARNING, logger="flow_engine"):
        cost.warn_unknown("Mystery-Model")
        cost.warn_unknown(" mystery-model ")
        cost.warn_unknown("other-model")
    assert sum("Mystery-Model" in r.getMessage() or "mystery-model" in r.getMessage() for r in caplog.records) == 1
    assert sum("other-model" in r.getMessage() for r in caplog.records) == 1


def test_add_cost_marks_an_unknown_row_and_counts_it(tmp_path, monkeypatch):
    from flow_engine import plan

    monkeypatch.setenv("FLOW_WORKDIR", str(tmp_path))  # plan.Ctx resolves its repo from the cwd unless this is set
    ctx = plan.Ctx("p1", tmp_path, {"goal": "g", "steps": []}, {})
    ctx.add_cost(0.0, {"input_tokens": 10, "output_tokens": 5}, role="scout", backend="agy:m", unknown=1)
    ctx.add_cost(0.25, {"input_tokens": 1}, role="step:s1", backend="agy:n")
    assert ctx.state["cost_unknown_calls"] == 1
    assert ctx.state["calls"][0]["cost_usd"] is None  # the unknown row says so, never a 0
    assert "cost_usd" not in ctx.state["calls"][1]
    assert ctx.state["cost_usd"] == 0.25  # totals still sum the known calls
    assert ctx.state["tokens"] == {"input_tokens": 11, "output_tokens": 5}  # token accounting unchanged


def test_cost_text_is_the_known_total_and_names_unknown_calls_as_a_lower_bound():
    from flow_engine import plan

    assert plan._cost_text({"cost_usd": 0.1, "plan_cost_usd": 0.2}) == "$0.3000"
    text = plan._cost_text({"cost_usd": 0.0, "plan_cost_usd": 0.0, "cost_unknown_calls": 2})
    assert text.startswith("$0.0000") and "cận dưới" in text and "2 lượt" in text


def test_four_part_price_rejects_a_non_finite_cache_rate():
    # the constructor path checked only input and output: a nan/inf cache rate was accepted and billed nowhere
    from flow_engine.cost import PricingTable

    for bad in ((1.0, float("nan"), 1.0, 2.0), (1.0, 1.0, float("inf"), 2.0), (1.0, -1.0, 1.0, 2.0)):
        with pytest.raises(ValueError, match="needs finite"):
            PricingTable({"m": bad})
