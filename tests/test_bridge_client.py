import json
import subprocess

from flow_engine import bridge
from flow_engine.bridge_client import BridgeClient


def _proc(code=0, stdout="", stderr="", args=()):
    return subprocess.CompletedProcess(args, code, stdout, stderr)


def _mock_run(monkeypatch, outcomes):
    """Replace bridge_client's subprocess.run; records (cmd, timeout, cwd) per call and plays back `outcomes` (CompletedProcess or exception instance)."""
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None, cwd=None):
        calls.append({"cmd": list(cmd), "timeout": timeout, "cwd": cwd, "text": text, "capture_output": capture_output})
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr("flow_engine.bridge_client.subprocess.run", fake_run)
    return calls


def test_recall_returns_structured_result_and_cli_args(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc(stdout=json.dumps([{"content": "use pytest"}]))])
    client = BridgeClient(timeout=7, agent_system_path="/fake/agent-system")
    res = client.recall("fix the bug")
    assert res.ok and "use pytest" in res.data and res.error == ""
    assert len(calls) == 1
    assert calls[0]["cmd"] == ["/fake/agent-system", "memory", "search", "--query", "fix the bug", "--top-k", "3"]
    assert calls[0]["timeout"] == 7 and calls[0]["capture_output"] and calls[0]["text"]


def test_recall_drops_insights_naming_foreign_paths(monkeypatch, tmp_path):
    payload = json.dumps([{"content": f"see {tmp_path}/a.py"}, {"content": "see /mnt/second_drive/other/b.py"}])
    _mock_run(monkeypatch, [_proc(stdout=payload)])
    client = BridgeClient(agent_system_path="/fake/agent-system")
    res = client.recall("q", root=str(tmp_path))
    assert res.ok and f"{tmp_path}/a.py" in res.data and "second_drive/other" not in res.data


def test_recall_disabled_by_env_makes_no_call(monkeypatch):
    monkeypatch.setenv("FLOW_RECALL", "0")
    calls = _mock_run(monkeypatch, [_proc(stdout="[]")])
    res = BridgeClient(agent_system_path="/fake/agent-system").recall("q")
    assert res.ok and res.data == "" and calls == []


def test_recall_retries_transient_127_then_succeeds(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc(127, stderr="missing"), _proc(stdout="[]")])
    res = BridgeClient(retries=2, agent_system_path="/fake/agent-system").recall("q")
    assert res.ok and res.data == "" and len(calls) == 2


def test_recall_timeout_is_transient_and_retried(monkeypatch):
    calls = _mock_run(monkeypatch, [subprocess.TimeoutExpired(["agent-system"], 30), _proc(stdout="[]")])
    res = BridgeClient(retries=1, agent_system_path="/fake/agent-system").recall("q")
    assert res.ok and len(calls) == 2


def test_recall_permanent_failure_is_structured_error_without_retry(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc(1, stderr="boom")])
    res = BridgeClient(retries=2, agent_system_path="/fake/agent-system").recall("q")
    assert not res.ok and res.data == "" and "boom" in res.error and len(calls) == 1


def test_recall_invalid_json_is_structured_error(monkeypatch):
    _mock_run(monkeypatch, [_proc(stdout="not json")])
    res = BridgeClient(agent_system_path="/fake/agent-system").recall("q")
    assert not res.ok and res.data == "" and "invalid" in res.error


def test_learn_indexes_finished_task(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc(stdout="indexed")])
    res = BridgeClient(agent_system_path="/fake/agent-system").learn("77", "add feature", "done")
    assert res.ok and res.data == "indexed"
    assert calls[0]["cmd"][1:] == ["memory", "index", "--id", "flow-77", "--category", "core_knowledge",
                                   "--content", "task: add feature -> done"]


def test_learn_noop_when_disabled_or_result_empty(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc()])
    client = BridgeClient(agent_system_path="/fake/agent-system")
    assert client.learn("1", "m", "").ok and calls == []
    monkeypatch.setenv("FLOW_LEARN", "0")
    assert client.learn("1", "m", "done").ok and calls == []


def test_record_recipe_uses_key_verbatim(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc()])
    res = BridgeClient(agent_system_path="/fake/agent-system").record_recipe("my-key", "the fix")
    assert res.ok
    assert calls[0]["cmd"][1:] == ["memory", "recipe-record", "--key", "my-key", "--recipe", "the fix"]


def test_get_recipe_returns_recipe_truncated_to_500(monkeypatch):
    _mock_run(monkeypatch, [_proc(stdout=json.dumps({"recipe": "x" * 900}))])
    res = BridgeClient(agent_system_path="/fake/agent-system").get_recipe("k")
    assert res.ok and len(res.data) == 500 and set(res.data) == {"x"}


def test_get_recipe_plain_text_answer_is_structured_miss(monkeypatch):
    _mock_run(monkeypatch, [_proc(stdout="No recipe found for k.")])
    res = BridgeClient(agent_system_path="/fake/agent-system").get_recipe("k")
    assert not res.ok and res.data == "" and "invalid" in res.error


def test_missing_agent_system_is_structured_error_not_exception(monkeypatch):
    calls = _mock_run(monkeypatch, [_proc()])
    client = BridgeClient(retries=2, agent_system_resolver=lambda: None)
    res = client.get_recipe("k")
    assert not res.ok and "not installed" in res.error and calls == []
    assert client.agent_system() is None


def test_explicit_agent_system_path_wins_over_discovery(monkeypatch):
    _mock_run(monkeypatch, [_proc()])
    client = BridgeClient(agent_system_path="/given/agent-system", agent_system_resolver=lambda: "/other/agent-system")
    assert client.run_agent("doctor").returncode == 0
    assert client.agent_system() == "/given/agent-system"


def _mcp_off(monkeypatch):
    """The MCP-first path is covered by test_bridge_mcp.py; these tests exercise the CLI fallback contract."""
    monkeypatch.setattr(bridge, "_mcp_call", lambda *a, **k: (False, None, "mcp disabled in test"))


def _mock_cli(monkeypatch, outs):
    """Replace bridge's subprocess.run (the CLI fallback); records each cmd and plays back stdout strings."""
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None, cwd=None):
        calls.append({"cmd": list(cmd), "timeout": timeout})
        out = outs[min(len(calls) - 1, len(outs) - 1)]
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    return calls


def test_bridge_wrappers_keep_old_interface_and_flow_gate_prefix(monkeypatch):
    _mcp_off(monkeypatch)
    calls = _mock_cli(monkeypatch, [json.dumps({"recipe": "worked"})])
    monkeypatch.setattr(bridge, "agent_system", lambda: "/fake/agent-system")
    assert bridge.get_recipe("tests") == "worked"
    assert calls[0]["cmd"][1:] == ["memory", "recipe-get", "--key", "flow-gate:tests"]


def test_bridge_record_recipe_and_recall_return_plain_values(monkeypatch, tmp_path):
    _mcp_off(monkeypatch)
    calls = _mock_cli(monkeypatch, [json.dumps([{"content": "hint"}]), json.dumps([{"content": "hint about local work"}])])
    monkeypatch.setattr(bridge, "agent_system", lambda: "/fake/agent-system")
    bridge.record_recipe("tests", "the fix")
    assert calls[0]["cmd"][1:] == ["memory", "recipe-record", "--key", "flow-gate:tests", "--recipe", "the fix"]
    text = bridge.recall("q", root=str(tmp_path))
    assert text.startswith("Known from earlier tasks") and "- hint about local work" in text


def test_patched_bridge_run_agent_seam_is_honored(monkeypatch):
    seen = []

    def fake_agent(*args, cwd=None, timeout=60):
        seen.append((args, timeout))
        out = json.dumps({"recipe": "from fake"}) if args[:2] == ("memory", "recipe-get") else "[]"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(bridge, "run_agent", fake_agent)
    assert bridge.get_recipe("tests") == "from fake"
    assert seen[0][0] == ("memory", "recipe-get", "--key", "flow-gate:tests")


def test_patched_bridge_agent_system_seam_is_honored(monkeypatch):
    _mcp_off(monkeypatch)
    calls = _mock_cli(monkeypatch, ["[]"])
    monkeypatch.setattr(bridge, "agent_system", lambda: "/patched/agent-system")
    bridge.recall("q")  # the CLI fallback resolves the binary through bridge.agent_system()
    assert calls and calls[0]["cmd"][0] == "/patched/agent-system"
