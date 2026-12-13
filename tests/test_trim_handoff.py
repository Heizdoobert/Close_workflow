"""A2: a dependent step is handed facts (changed files, acceptance result, the agent's REFLECTION), never the agent's narration."""

import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


@pytest.fixture
def prompts(monkeypatch):
    """Every step-agent prompt, in call order."""
    seen = []
    real = plan.agents.call

    def call(chain, prompt, opts, trace):
        res, cost, tok = real(chain, prompt, opts, trace)
        if "Your step [" in prompt:
            seen.append(prompt)
        return res, cost, tok
    monkeypatch.setattr(plan.agents, "call", call)
    return seen


def test_dependent_is_told_facts_not_the_agents_narration(env, prompts):
    env.script([step("s1", files=["a.py"], acc="test -f a.py"), step("s2", deps=["s1"], files=["b.txt"], acc="test -f b.txt")],
               {"s1": {"files": {"a.py": "x = 1\n"}, "reply": "NARRATION-XYZ I went through every line of it twice"}, "s2": {"files": {"b.txt": "y\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    dep = next(p for p in prompts if "Your step [s2]" in p)
    assert "Changed files: a.py." in dep
    assert "Acceptance `test -f a.py`: PASS." in dep
    assert "NARRATION-XYZ" not in dep


def test_citations_in_the_reflection_are_still_verified_in_the_handoff(env, prompts):
    env.script([step("s1", files=["a.py"], acc="test -f a.py"), step("s2", deps=["s1"], files=["b.txt"], acc="test -f b.txt")],
               {"s1": {"files": {"a.py": "x = 1\n"}, "reply": 'REFLECTION: a.py:1 "x = 1" holds, a.py:1 "NOT IN THE FILE" does not'},
                "s2": {"files": {"b.txt": "y\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    dep = next(p for p in prompts if "Your step [s2]" in p)
    assert 'a.py:1 "x = 1" holds' in dep and 'a.py:1 "NOT IN THE FILE" [UNVERIFIED]' in dep


def test_the_agents_own_words_are_labelled_after_the_harness_facts(env, prompts):
    env.script([step("s1", files=["a.py"], acc="test -f a.py"), step("s2", deps=["s1"], files=["b.txt"], acc="test -f b.txt")],
               {"s1": {"files": {"a.py": "x = 1\n"}, "reply": 'REFLECTION: a.py:1 "x = 1" holds'}, "s2": {"files": {"b.txt": "y\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    dep = next(p for p in prompts if "Your step [s2]" in p)
    facts, label, words = dep.index("Changed files: a.py."), dep.index("Agent's words"), dep.index("REFLECTION: a.py:1")
    assert facts < label < words
