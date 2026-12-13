"""B1: a retry prompt is lean: the failure, the worktree's diff stat, the recipe and the journal once; not the first attempt's brief again."""

import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import plan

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


def test_retry_prompt_carries_failure_diff_recipe_and_journal_once(env, prompts, monkeypatch):
    monkeypatch.setattr(plan.bridge, "get_recipe", lambda names: "RECIPE-XYZ fix it by writing GOOD" if names else "")
    env.script([step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")],
               {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    first, retry = prompts[0], prompts[1]
    assert len(retry) < len(first)
    assert "Instructions:" in first and "Instructions:" not in retry  # the full step brief is not sent again
    assert "Your previous attempt failed these automated checks" in retry and "rc=1" in retry  # the failure
    assert "notes.txt" in retry  # the worktree's changes so far
    assert "RECIPE-XYZ" in retry  # the stored recipe
    assert retry.count("attempt 1 acceptance-failed") == 1  # the journal summary, once
    assert retry.count(plan.EARLIER) <= 1
    assert "already holds that attempt" in retry
    assert "CLAIM:" in retry and "REFLECTION:" in retry
