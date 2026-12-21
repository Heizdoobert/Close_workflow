"""Three LOW findings from the independent Evaluator: a later attempt's agent error must not keep an earlier attempt's claim or acceptance
result in the handoff; a research entry must be a file, never a directory; and a research entry written as file:line is checked by its file."""

import json
import sys

import pytest
from test_plan import env, sh, step  # noqa: F401  (env is the shared fake-agent fixture)
from test_twelve_steps import GOOD, _planner_replies

from flow_engine import claims, method, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


def test_a_later_agent_error_does_not_keep_an_earlier_claim_or_acceptance_in_the_handoff(env, monkeypatch):
    real = plan.agents.call

    def call(chain, prompt, opts, trace):
        res, cost, tok = real(chain, prompt, opts, trace)
        if "Your step [" in prompt and "failed these automated checks" not in prompt:
            res.text = "CLAIM: PASS\n" + res.text  # attempt 1 claims PASS, and its acceptance fails
        if "failed these automated checks" in prompt:
            res.ok, res.error, res.text = False, "boom: agent crashed", ""  # attempt 2: agent error
        return res, cost, tok
    monkeypatch.setattr(plan.agents, "call", call)
    env.script([step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")],
               {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "failed"
    st = json.loads((env.home / "plans" / pid / "state.json").read_text(encoding="utf-8"))["steps"]["s1"]
    assert "claimed" not in st
    handoff = json.dumps(st.get("handoff", {}))
    assert "Agent claimed" not in handoff and "Acceptance: not run" in handoff
    assert "FAIL" not in handoff and "PASS" not in handoff


def test_a_directory_is_not_a_research_file(env, monkeypatch):
    (env.repo / "sub").mkdir()
    (env.repo / "sub" / "x.txt").write_text("x\n")
    sh(env.repo, "git", "add", "-A")
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "sub")
    prompts = _planner_replies(env, monkeypatch, [json.dumps({"analysis": {**GOOD, "research": [{"file": "sub", "finding": "a directory, not a file"}]},
                                                              "steps": [step("s1", files=["a.py"], acc="test -f a.py")]}),
                                                  json.dumps({"analysis": GOOD, "steps": [step("s1", files=["a.py"], acc="test -f a.py")]})])
    plan.create("g")
    assert len(prompts) == 2 and "was rejected" in prompts[1] and "sub" in prompts[1]


def test_a_research_entry_with_a_line_number_is_checked_by_its_file(env, monkeypatch):
    research = {**GOOD, "research": [{"file": "README.md:1", "finding": "the readme holds one line"}]}
    prompts = _planner_replies(env, monkeypatch, [json.dumps({"analysis": research, "steps": [step("s1", files=["a.py"], acc="test -f a.py")]})])
    pid = plan.create("g")
    assert len(prompts) == 1  # no re-ask
    stored = json.loads((env.home / "plans" / pid / "plan.json").read_text(encoding="utf-8"))["analysis"]
    assert claims.check_research(stored, env.repo) == []  # the SHIP check sees the same path the planner was checked on


def test_method_accepts_file_line_and_still_rejects_a_missing_file():
    has = {"README.md"}.__contains__
    assert method.problems({**GOOD, "research": [{"file": "README.md:12", "finding": "the readme holds one line"}]}, has) == []
    assert any("gone.md" in p for p in method.problems({**GOOD, "research": [{"file": "gone.md:12", "finding": "the file is not there"}]}, has))
