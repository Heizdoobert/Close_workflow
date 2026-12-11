"""Over-budget behaviour and the centralized cost module: pricing (incl. gemini-4-hydrogen), FLOW_PRICE_
overrides, TokenCounter accounting, and an agy call that estimates past its budget failing without fallback."""

import stat
import sys

import pytest

from flow_engine import agents, cost

FAKE = '''import json, os, sys
with open(os.environ["FAKE_AGY_LOG"], "a") as f:
    f.write(sys.argv[sys.argv.index("--model") + 1] + "\\n")
print(json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "done",
                  "usage": {"input_tokens": int(os.environ["FAKE_AGY_IN"]), "output_tokens": int(os.environ["FAKE_AGY_OUT"])}}))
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
    monkeypatch.setenv("FAKE_AGY_LOG", str(tmp_path / "agy.log"))
    monkeypatch.setenv("FLOW_CLAUDE", str(tmp_path / "no-claude-here"))
    return tmp_path


def set_tokens(monkeypatch, tokens_in, tokens_out):
    monkeypatch.setenv("FAKE_AGY_IN", str(tokens_in))
    monkeypatch.setenv("FAKE_AGY_OUT", str(tokens_out))


def agy_calls(d):
    p = d / "agy.log"
    return p.read_text().splitlines() if p.exists() else []


def test_gemini_4_hydrogen_pricing_and_estimate(monkeypatch):
    monkeypatch.delenv("FLOW_PRICE_GEMINI_4_HYDROGEN", raising=False)
    assert cost.PricingTable.from_env().rate_for("gemini-4-hydrogen") == (0.10, 0.40)
    estimated = cost.CostEstimator().estimate("gemini-4-hydrogen", {"input_tokens": 1_000_000, "output_tokens": 1_000_000})
    assert estimated == pytest.approx(0.10 + 0.40)


def test_pricing_table_reads_flow_price_env(monkeypatch):
    monkeypatch.setenv("FLOW_PRICE_GEMINI_4_HYDROGEN", "1.0,0.1,2.0,4.0")
    assert cost.PricingTable.from_env().rate_for("gemini-4-hydrogen") == (1.0, 4.0)
    monkeypatch.setenv("FLOW_PRICE_EXAMPLE_MODEL_X", "2,8")
    assert cost.PricingTable.from_env().rate_for("example-model-x") == (2.0, 8.0)
    estimated = cost.CostEstimator().estimate("gemini-4-hydrogen", {"input_tokens": 1_000_000, "output_tokens": 1_000_000})
    assert estimated == pytest.approx(1.0 + 4.0)


def test_token_counter_summary_against_a_budget(monkeypatch):
    monkeypatch.setenv("FLOW_PLAN_MAX_TOKENS", "1000")
    monkeypatch.delenv("FLOW_BUDGET_CACHE_READ", raising=False)
    counter = cost.TokenCounter(input_tokens=10, cache_read=100, cache_create=5, output_tokens=7, thinking=3)
    assert counter.billable_tokens() == 25 and counter.cache_read_tokens() == 100 and counter.total() == 125
    assert cost.billable(counter.tokens) == 25 and cost.billable_tokens(counter.tokens) == 25
    assert counter.summary() == {"billable": 25, "cache_read": 100, "budget": 1000, "left": 975}
    assert cost.token_summary({"tokens": counter.tokens}) == counter.summary()


def test_unknown_model_uses_the_fallback_rate():
    assert cost.PricingTable.from_env().rate_for("mystery-model-9") == cost.AGY_FALLBACK_RATE
    estimated = cost.CostEstimator().estimate("mystery-model-9", {"input_tokens": 1000, "output_tokens": 500})
    assert estimated == pytest.approx((1000 * 5.0 + 500 * 25.0) / 1_000_000)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: fake agy launcher is a shell script")
def test_over_budget_agy_call_fails_without_retry_or_fallback(fake_agy, monkeypatch):
    set_tokens(monkeypatch, 2_000_000, 0)  # 0.30 USD estimated on the 0.15 input rate, over a 0.10 budget
    trace = []
    chain = ["agy:gpt-oss-120b-medium!", "claude:haiku"]  # pinned: a transient error would be retried persistently
    res, spent, _ = agents.call(chain, "hello", agents.Opts(str(fake_agy), budget=0.10), trace, sleep=lambda s: None)
    assert not res.ok and res.over_budget and not res.transient
    assert "budget exceeded" in res.error
    assert len(agy_calls(fake_agy)) == 1  # one call only: no retry
    assert all(t["backend"] != "claude:haiku" for t in trace)  # no fallback to the next backend
    assert trace[-1]["action"] == "over budget: stop"
    assert spent == pytest.approx(res.cost) and spent > 0.10  # the overspend is booked, not hidden


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: fake agy launcher is a shell script")
def test_gemini_4_hydrogen_call_obeys_its_budget(fake_agy, monkeypatch):
    monkeypatch.delenv("FLOW_PRICE_GEMINI_4_HYDROGEN", raising=False)
    set_tokens(monkeypatch, 1_000_000, 1_000_000)  # 0.10 + 0.40 = 0.50 USD at the hydrogen rates
    res = agents.run_agy("gemini-4-hydrogen", "hello", agents.Opts(str(fake_agy), budget=1.0))
    assert res.ok and res.cost == pytest.approx(0.50)
    res = agents.run_agy("gemini-4-hydrogen", "hello", agents.Opts(str(fake_agy), budget=0.10))
    assert not res.ok and res.over_budget and res.cost == pytest.approx(0.50)
