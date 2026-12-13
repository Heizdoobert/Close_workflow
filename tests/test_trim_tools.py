"""A4 and its follow-ups: a prompt-only call gets no tools on the CLI (except the interview, which reads the repo); the prompts say what they
cannot see; a persona that answers nothing usable stays not_run and SHIP says NO-GO."""

import json
import subprocess
import sys

import pytest
from test_trim_scout import _scout_ctx

from flow_engine import agents, interview, method, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


@pytest.fixture
def fake_cli(monkeypatch):
    """Records each claude command; the reply is whatever the test puts in out['text']."""
    out = {"cmds": [], "text": json.dumps({"type": "result", "result": "{}", "usage": {}})}
    monkeypatch.setattr(agents, "claude_bin", lambda: "claude")
    monkeypatch.setattr(agents.sandbox, "available", lambda: None)
    monkeypatch.setattr(agents.sandbox, "warn_no_sandbox", lambda: None)

    def fake_run(cmd, o, stdin=None, env=None):
        out["cmds"].append(cmd)
        return subprocess.CompletedProcess(cmd, 0, out["text"], "")
    monkeypatch.setattr(agents, "_run", fake_run)
    return out


def _tools(cmd):
    return cmd[cmd.index("--tools") + 1]


def test_prompt_only_claude_call_is_started_with_no_tools(fake_cli, tmp_path):
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS))
    assert _tools(fake_cli["cmds"][0]) == "" and _tools(fake_cli["cmds"][1]) == agents.READ_TOOLS


def test_interview_keeps_its_read_tools_on_claude(fake_cli, tmp_path, monkeypatch):
    """The interview prompt says 'Read the repo for this first', so it keeps READ_TOOLS; prompt_only still routes it to api."""
    seen = []

    def capture(chain, prompt, o, trace):
        seen.append(o)
        raise RuntimeError("stop: only the options are checked")
    monkeypatch.setattr(agents, "call", capture)
    with pytest.raises(RuntimeError):
        interview.step("goal", [], ["claude:haiku"], str(tmp_path))
    assert seen[0].prompt_only is True and seen[0].read_repo is True
    agents.run_claude("haiku", "p", seen[0])
    assert _tools(fake_cli["cmds"][0]) == agents.READ_TOOLS


def test_prompts_do_not_promise_tools_that_prompt_only_calls_lack(tmp_path):
    review = method.review_prompt("g", "", ["a.py"], "diff", "")
    persona = method.persona_prompt("security-auditor", "g", "", ["a.py"], "diff", "")
    assert "current directory" not in review and "current directory" not in persona
    assert "Read the existing tests" not in method.PERSONAS["test-engineer"]
    assert "Open a file" not in method.scout_text([{"file": "a.py", "line": 1, "quote": "x", "note": "n"}])
    assert "read the rest with Read/Grep" not in method.cap_diff("a\n" * 500, 100)
    assert "judge only" in method.cap_diff("a\n" * 500, 100)


def test_a_prompt_only_persona_with_no_tools_that_answers_nothing_usable_is_not_run(fake_cli, tmp_path):
    """The tool setting does not change the fail-closed path: garbage from the CLI twice -> PlanError -> persona not_run -> SHIP NO-GO."""
    fake_cli["text"] = json.dumps({"type": "result", "result": "I would call tools now, but here is no JSON", "usage": {}})
    ctx = _scout_ctx(tmp_path, ["claude:haiku"])
    with pytest.raises(plan.PlanError):
        plan._json_call(ctx, ["claude:haiku"], "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True), "review")
    assert all(_tools(c) == "" for c in fake_cli["cmds"])
    personas = {n: {"status": "not_run", "error": "no usable answer"} for n in method.PERSONAS}
    p = {"goal": "g", "base": "b", "steps": [{"id": "s1", "deps": [], "files": ["a.py"], "acceptance": "true"}]}
    st = {"steps": {"s1": {"status": "done", "attempts": [{"gates": "security:ok"}]}}, "integration": {"ok": True}}
    assert method.decide(p, st, personas, ["a.py"], False, None, claims=None)["decision"] == "NO-GO"
