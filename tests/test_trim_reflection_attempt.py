"""A REFLECTION from a failed attempt must not outlive it: when a later attempt ends in an agent error, the run stops before the
per-attempt reflection is reset, so the earlier attempt's line would reach the handoff and the report as if it were the last one."""

import json
import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


def test_a_reflection_of_a_failed_attempt_does_not_survive_a_later_agent_error(env, monkeypatch):
    real = plan.agents.call

    def call(chain, prompt, opts, trace):
        res, cost, tok = real(chain, prompt, opts, trace)
        if "Your step [" in prompt and "failed these automated checks" not in prompt:
            res.text = "REFLECTION: X-MARKER the first try was wrong\n" + res.text  # attempt 1: fails the checks
        if "failed these automated checks" in prompt:
            res.ok, res.error, res.text = False, "boom: agent crashed", ""  # attempt 2: agent error, the loop breaks
        return res, cost, tok
    monkeypatch.setattr(plan.agents, "call", call)
    env.script([step("s1", files=["notes.txt"], acc="grep -q GOOD notes.txt")],
               {"s1": {"files": {"notes.txt": "BAD\n"}, "fixed_files": {"notes.txt": "GOOD\n"}}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "failed"
    st = json.loads((env.home / "plans" / pid / "state.json").read_text(encoding="utf-8"))["steps"]["s1"]
    assert st["attempts"][-1].get("agent_error") and len(st["attempts"]) == 2
    assert "X-MARKER" not in json.dumps(st.get("reflection", ""))
    assert "X-MARKER" not in json.dumps(st.get("handoff", {})) and "X-MARKER" not in st.get("summary", "")
