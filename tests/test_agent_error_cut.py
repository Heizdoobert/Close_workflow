"""A long backend error: classified before the cut, cause at the end kept, no half secret."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from flow_engine import agents, api, claims_llm, plan

FILLER = "x " * 400


def _run_fake(monkeypatch, spec, stdout="", stderr=""):
    """(number of CLI calls, last result) of agents.call over a fake CLI that always fails."""
    calls = []

    def fake(cmd, o, **kw):
        calls.append(1)
        return subprocess.CompletedProcess(cmd, 1, stdout, stderr)

    monkeypatch.setattr(agents, "_run", fake)
    monkeypatch.setattr(agents.sandbox, "available", lambda: None)
    monkeypatch.setattr(agents, "claude_bin", lambda: "claude")
    monkeypatch.setenv("FLOW_AGY", "agy")
    monkeypatch.delenv("FLOW_CONFIRM_MODEL", raising=False)
    res, _, _ = agents.call([spec], "p", agents.Opts(), sleep=lambda s: None)
    return len(calls), res


# the CLI's output when the text is the agent's own answer or a transcript: (backend, how stdout is built)
ANSWERS = {
    "agy response": ("agy", lambda t: json.dumps({"status": "ERROR", "response": t})),
    "agy stdout": ("agy", lambda t: t),
    "claude result": ("claude", lambda t: json.dumps({"type": "result", "is_error": True, "result": t})),
    "claude stdout": ("claude", lambda t: t),
}


# 11 and 1 are the counts of 1e03b7d: a pinned model is retried, an unpinned one only on a transient error
@pytest.mark.parametrize("words", ["permission denied", "No such file or directory", "a temporary file", '"duration_ms": 503'])
@pytest.mark.parametrize("source", ANSWERS)
@pytest.mark.parametrize("pin, expected", [("!", 11), ("", 1)])
def test_words_in_an_answer_do_not_decide_the_retry(monkeypatch, source, words, pin, expected):
    backend, stdout = ANSWERS[source]
    for text in (FILLER + words, FILLER + words + " " + FILLER):
        assert _run_fake(monkeypatch, f"{backend}:m{pin}", stdout(text))[0] == expected


@pytest.mark.parametrize("backend", ["claude", "agy"])
def test_the_end_of_a_long_stderr_is_classified(monkeypatch, backend):
    long = "x " * 3000
    calls, res = _run_fake(monkeypatch, f"{backend}:m", stderr=long + "HTTP 429 rate limit")
    assert res.transient and calls > 1
    calls, res = _run_fake(monkeypatch, f"{backend}:m!", stderr=long + "permission denied")
    assert res.permanent and calls == 1


def test_transient_marker_after_400_is_seen():
    assert agents._fail(FILLER + "429 rate limit", "claude:haiku", stream=True).transient


def test_permanent_marker_after_400_stops_the_retry(monkeypatch):
    calls = []

    def fake(model, prompt, o):
        calls.append(1)
        return agents._fail(FILLER + "invalid model: gpt-bogus\n" + FILLER, "claude:m", stream=True)

    monkeypatch.setitem(agents.BACKENDS, "claude", fake)
    monkeypatch.delenv("FLOW_CONFIRM_MODEL", raising=False)
    res, _, _ = agents.call(["claude:m!"], "p", agents.Opts(), sleep=lambda s: None)
    assert not res.ok and len(calls) == 1


def test_end_of_long_error_is_in_first_300():
    res = agents._fail("start of error\n" + FILLER + "the real cause", "agy:m")
    assert res.error.startswith("start of error") and res.error[:300].endswith("the real cause")
    assert len(res.error) <= 400


def test_trace_keeps_the_end_of_a_long_error(monkeypatch):
    monkeypatch.setitem(agents.BACKENDS, "claude", lambda model, prompt, o: agents._fail(FILLER + "invalid model: the real cause", "claude:m", stream=True))
    monkeypatch.delenv("FLOW_CONFIRM_MODEL", raising=False)
    trace = []
    agents.call(["claude:m!"], "p", agents.Opts(), trace, sleep=lambda s: None)
    assert trace[0]["error"].endswith("the real cause")


def test_short_error_is_unchanged():
    msg = "boom: " + "y" * 294
    assert agents._fail(msg, "agy:m").error == msg


def test_secret_at_a_cut_does_not_leak_in_part():
    key = "sk-ant-" + "Q7" * 20
    for pad in range(0, 420, 3):
        for msg in (f"{'a ' * pad}{key} {'b ' * 300}", f"{'a ' * 300}{key} {'b' * pad}"):
            assert "Q7" not in agents._fail(msg, "agy:m").error


def test_long_api_error_keeps_its_end_and_is_classified_before_the_cut():
    res = api._fail("start of error\n" + FILLER + "invalid model\n" + FILLER + "the real cause", "api:openai/m", stream=True)
    assert res.error.startswith("start of error") and res.error[:300].endswith("the real cause")
    assert len(res.error) <= 300 and res.permanent


def test_short_api_error_is_unchanged():
    msg = "HTTP 503 " + "y" * 291
    assert api._fail(msg, "api:openai/m", transient=True).error == msg


def test_fake_key_in_api_error_is_masked_also_across_the_cut():
    key = "sk-ant-" + "Q7" * 20
    assert "Q7" not in api._fail(f"HTTP 400 {key}", "api:openai/m").error
    for pad in range(0, 420, 3):
        for msg in (f"{'a ' * pad}{key} {'b ' * 300}", f"{'a ' * 300}{key} {'b' * pad}"):
            assert "Q7" not in api._fail(msg, "api:openai/m").error


def test_a_cause_in_the_first_half_is_kept():
    res = agents._fail("x" * 105 + " the cause " + FILLER, "agy:m")
    assert "the cause" in res.error and len(res.error) == 300


def test_a_plan_error_keeps_the_end_of_the_agent_error(monkeypatch):
    error = "start " + "x" * 270 + " the real cause"
    monkeypatch.setattr(plan.agents, "call", lambda *a: (agents.Result(False, error=error), 0.0, {}))
    ctx = SimpleNamespace(add_cost=lambda *a, **k: None)
    with pytest.raises(plan.PlanError, match="the real cause"):
        plan._json_call(ctx, [], "p", agents.Opts(), "scout")


def test_a_claims_review_keeps_the_end_of_the_agent_error():
    error = "start " + "x" * 270 + " the real cause"
    out = claims_llm.review([], "analysis", "report", [], 1.0, lambda *a: (agents.Result(False, error=error), 0.0, {}))
    assert out["error"] == error
