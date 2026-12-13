"""A4: a prompt-only call starts the claude CLI with no tools; a persona that did not answer stays not_run, so SHIP says NO-GO."""

import json
import subprocess

from flow_engine import agents, method


def test_prompt_only_claude_call_is_started_with_no_tools(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(agents, "claude_bin", lambda: "claude")
    monkeypatch.setattr(agents.sandbox, "available", lambda: None)
    monkeypatch.setattr(agents.sandbox, "warn_no_sandbox", lambda: None)

    def fake_run(cmd, o, stdin=None, env=None):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "result", "result": "{}", "usage": {}}), "")
    monkeypatch.setattr(agents, "_run", fake_run)
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS))
    assert seen[0][seen[0].index("--tools") + 1] == ""
    assert seen[1][seen[1].index("--tools") + 1] == agents.READ_TOOLS


def test_restricting_tools_does_not_turn_a_missing_persona_into_a_pass():
    """Fail closed: a persona that did not answer stays not_run, and SHIP says NO-GO, whatever the tool setting."""
    p = {"goal": "g", "base": "b", "steps": [{"id": "s1", "deps": [], "files": ["a.py"], "acceptance": "true"}]}
    st = {"steps": {"s1": {"status": "done", "attempts": [{"gates": "security:ok"}]}}, "integration": {"ok": True}}
    personas = {n: {"status": "not_run", "error": "no answer"} for n in method.PERSONAS}
    verdict = method.decide(p, st, personas, ["a.py"], False, None, claims=None)
    assert verdict["decision"] == "NO-GO"
