"""A3: the scout never sends a tool call to an api entry (it falls to the CLI, or is not_run with a reason); map and scout ask for 12 facts at most."""

import sys

import pytest
from test_plan import sh

from flow_engine import agents, method, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


def _scout_ctx(tmp_path, explorer):
    d = tmp_path / "plan"
    wt = d / "wt" / "_plan"
    wt.mkdir(parents=True)
    sh(wt, "git", "init", "-q", "-b", "main")
    sh(wt, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x")
    base = sh(wt, "git", "rev-parse", "HEAD")
    ctx = plan.Ctx("p1", d, {"goal": "g", "repo": str(wt), "base": base, "steps": []}, {"steps": {}})
    ctx.explorer_chain = explorer
    ctx.chain = ["claude:haiku"]  # differs from the scout chain, so the scout is not switched off
    return ctx


def test_scout_never_sends_a_tool_call_to_an_api_entry(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOW_SCOUT", raising=False)
    seen = []

    def call(chain, prompt, opts, trace):
        seen.append((list(chain), opts.prompt_only))
        return agents.Result(False, error="stop"), 0.0, {}
    monkeypatch.setattr(plan.agents, "call", call)
    out = plan.scout_pass(_scout_ctx(tmp_path, ["api:anthropic/some-model", "claude:haiku"]))
    assert seen == [(["claude:haiku"], False)]  # the api entry is dropped before the call; the CLI entry runs with tools
    assert out["status"] == "not_run"


def test_scout_with_only_an_api_entry_is_not_run_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOW_SCOUT", raising=False)
    monkeypatch.setattr(plan.agents, "call", lambda *a, **k: pytest.fail("no call may be made"))
    out = plan.scout_pass(_scout_ctx(tmp_path, ["api:anthropic/some-model"]))
    assert out["status"] == "not_run" and "CLI" in out["error"] and "prompt-only" in out["error"]


def test_map_and_scout_ask_for_at_most_12_facts():
    """The prompts ask for 12. The parser ceiling (40) is kept: tests/test_mut_method.py pins it, and only ~6000 characters of facts are forwarded."""
    assert "Up to 12 facts" in method.map_prompt("g") and "40" not in method.map_prompt("g")
    scout = method.scout_prompt("g", "", ["a.py"])
    assert "up to 12 facts" in scout.lower() and "40" not in scout
