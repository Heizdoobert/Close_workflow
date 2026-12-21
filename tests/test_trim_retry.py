"""B1: a retry carries what the agent needs to act (goal, files, rules, analysis, dependency handoffs, the full step text) and the failure, the diff stat
and the journal once. Also: the reflection of an earlier attempt does not leak into a later one."""

import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import plan
from flow_engine.planprompts import GATE_RULES as GATE_RULES_TEXT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


@pytest.fixture
def prompts(monkeypatch):
    """Every step-agent prompt, in call order. A reply to a retry opens with a REFLECTION line, as a real agent would."""
    seen = []
    real = plan.agents.call

    def call(chain, prompt, opts, trace):
        res, cost, tok = real(chain, prompt, opts, trace)
        if "Your step [" in prompt:
            seen.append(prompt)
            if "failed these automated checks" in prompt:
                res.text = f"REFLECTION: the file was wrong, I write GOOD\n{res.text}"
        return res, cost, tok
    monkeypatch.setattr(plan.agents, "call", call)
    return seen


def test_retry_prompt_carries_the_step_failure_diff_recipe_and_journal_once(env, prompts, monkeypatch):
    monkeypatch.setattr(plan.bridge, "get_recipe", lambda names: "RECIPE-XYZ fix it by writing GOOD" if names else "")
    env.script([step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")],
               {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    first, retry = prompts[0], prompts[1]
    assert len(retry) <= len(first) + 1200  # no second copy of the whole first prompt
    for kept in ("Overall goal: g", "Files you are expected to touch: notes.txt", "Instructions: please do s1", "Do not commit.",
                 "file:line \"verbatim quote\"", "The harness runs this acceptance command itself", "CLAIM: PASS"):
        assert kept in retry, kept
    assert "Your previous attempt failed these automated checks" in retry and "rc=1" in retry  # the failure
    assert "RECIPE-XYZ" in retry  # the stored recipe
    assert retry.count("Changes so far (") == 1 and retry.count("notes.txt") >= 1  # the diff stat appears once
    assert retry.count("attempt 1 acceptance-failed") == 1  # the journal summary, once
    assert retry.count(plan.EARLIER) <= 1
    assert "already holds that attempt" in retry and "REFLECTION:" in retry and GATE_RULES_TEXT in retry


def test_retry_prompt_carries_the_dependency_handoffs_and_the_full_step_text(env, prompts):
    long_text = "please do s2 " + "detail " * 200  # longer than 600 characters: must not be cut
    s2 = step("s2", deps=["s1"], files=["b.txt"], acc="grep -q GOOD b.txt")
    s2["prompt"] = long_text
    env.script([step("s1", files=["a.py"], acc="test -f a.py"), s2],
               {"s1": {"files": {"a.py": "x = 1\n"}}, "s2": {"files": {"b.txt": "BAD\n"}, "fixed_files": {"b.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    retry = next(p for p in prompts if "failed these automated checks" in p and "Your step [s2]" in p)
    assert "already merged into your tree) reported:" in retry and "Changed files: a.py." in retry
    assert long_text in retry


def test_retry_prompt_passes_the_stat_through_redaction(env, prompts, monkeypatch):
    seen = []
    real = plan._retry_prompt

    def spy(*a, **k):
        seen.append(True)
        return real(*a, **k)
    monkeypatch.setattr(plan, "_retry_prompt", spy)
    monkeypatch.setattr(plan, "redact", lambda s: s.replace("notes.txt", "REDACTED-NAME"))
    env.script([step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")],
               {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    retry = prompts[1]
    assert "Changes so far (" in retry and "REDACTED-NAME" in retry  # the stat went through redact()


def test_an_earlier_reflection_is_not_kept_for_a_later_attempt(env, prompts, monkeypatch):
    real = plan.agents.call

    def call(chain, prompt, opts, trace):
        res, cost, tok = real(chain, prompt, opts, trace)
        if "failed these automated checks" in prompt:
            res.text = "the retry reply has no reflection line"  # attempt 2 says nothing about its own reasoning
        return res, cost, tok
    monkeypatch.setattr(plan.agents, "call", call)
    s = step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")
    env.script([s], {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}, "reply": "REFLECTION: the first try was wrong"}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    st = __import__("json").loads((env.home / "plans" / pid / "state.json").read_text(encoding="utf-8"))["steps"]["s1"]
    assert "reflection" not in st  # the last attempt had none; the first attempt's line is in the journal, not here
