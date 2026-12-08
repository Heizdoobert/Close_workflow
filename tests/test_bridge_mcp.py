"""MCP Streamable HTTP client in bridge.py: handshake, SSE parsing, session recovery, fail-soft CLI fallback. urlopen is mocked — no network, no gateway needed."""
from __future__ import annotations

import json
import subprocess

import pytest

from flow_engine import bridge


SEARCH_RESULTS = [
    {"content": "insight about local work in this repo", "score": 0.91},
    {"content": "note citing /home/other/secret-file for a different machine", "score": 0.52},
]


class _Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self._body = status, headers, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def fresh_session():
    """_MCP_SESSION is module-global: no test may inherit a ready handshake from another."""
    bridge._MCP_SESSION.update({"id": None, "nonce": 0, "ready": False, "url": ""})
    yield


def _install(monkeypatch, handler):
    """Mock urllib.request.urlopen; handler(entry, calls) -> _Resp or raises. Returns the call log."""
    calls = []

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data.decode("utf-8"))
        entry = {"url": req.full_url, "headers": dict(req.headers), "payload": payload, "timeout": timeout}
        calls.append(entry)
        return handler(entry, calls)

    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    return calls


def _fake_cli(monkeypatch, stdout=""):
    """Stand-in for the CLI fallback; records what bridge asked the agent-system binary to do."""
    seen = []

    def fake_run_agent(*args, **kwargs):
        seen.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(bridge, "run_agent", fake_run_agent)
    return seen


def _enable_mcp(monkeypatch, url="http://127.0.0.1:8001/agent-system/mcp", key="test-key"):
    monkeypatch.setenv("FLOW_MCP_URL", url)
    monkeypatch.setenv("FLOW_MCP_API_KEY", key)


def _methods(calls, method):
    return [c for c in calls if c["payload"].get("method") == method]


def _session_ids(entry):
    return {k.lower(): v for k, v in entry["headers"].items()}


# -- Scenario 1: JSON happy path + session reuse + local() filter -------------------------------------------------

def test_json_happy_path_with_session_reuse_and_local_filter(monkeypatch):
    _enable_mcp(monkeypatch)
    calls = _install(monkeypatch, lambda entry, _c: _json_handler(entry))
    first = bridge.recall("how did we fix the gate flake before?")
    second = bridge.recall("and what about the redis NOAUTH issue?")

    assert first == "Known from earlier tasks (use only if relevant):\n- insight about local work in this repo\n\n"
    assert second == first
    assert "/home/other" not in first  # local() dropped the foreign-path insight
    assert len(_methods(calls, "initialize")) == 1, "handshake must run once per session"
    assert len(_methods(calls, "notifications/initialized")) == 1
    assert len(_methods(calls, "tools/call")) == 2, "both recalls ride the same session"
    assert _session_ids(calls[2])["mcp-session-id"] == "sess-1"
    assert _session_ids(calls[2])["authorization"] == "Bearer test-key"


def _json_handler(entry):
    m = entry["payload"]["method"]
    if m == "initialize":
        return _Resp(200, {"Content-Type": "application/json", "Mcp-Session-Id": "sess-1"},
                     json.dumps({"jsonrpc": "2.0", "id": entry["payload"]["id"],
                                 "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}}).encode())
    if m == "notifications/initialized":
        return _Resp(202, {"Content-Type": "application/json"}, b"")
    if m == "tools/call":
        body = {"jsonrpc": "2.0", "id": entry["payload"]["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(SEARCH_RESULTS)}]}}
        return _Resp(200, {"Content-Type": "application/json"}, json.dumps(body).encode())
    raise AssertionError(f"unexpected method {m}")


# -- Scenario 2: SSE stream parsing --------------------------------------------------------------------------------

def test_sse_stream_selects_matching_multiline_response(monkeypatch):
    _enable_mcp(monkeypatch)
    cli = _fake_cli(monkeypatch)

    def handler(entry, _c):
        m = entry["payload"]["method"]
        if m == "initialize":
            return _Resp(200, {"Content-Type": "text/event-stream"},
                         b"data: " + _json_handler(entry).read() + b"\n\n")
        if m == "notifications/initialized":
            return _json_handler(entry)
        sse = (
            "event: message\n"
            "data: \n\n"
            f'data: {{"jsonrpc":"2.0","id":{entry["payload"]["id"]},\r\n'
            f'data: "result":{{"content":[{{"type":"text","text":{json.dumps(json.dumps(SEARCH_RESULTS))}}}]}}}}\r\n\r\n'
            'data: {"jsonrpc":"2.0","id":999,"result":{"content":[]}}\n\n'
            'data: {"jsonrpc":"2.0","method":"notifications/message"}\n\n'
            "data: [DONE]\n\n"
        )
        return _Resp(200, {"Content-Type": "text/event-stream"}, sse.encode())

    _install(monkeypatch, handler)
    out = bridge.recall("sSE style gateway")
    assert cli == []
    assert "insight about local work in this repo" in out
    assert "/home/other" not in out


@pytest.mark.parametrize("body", [
    b"", b'{"jsonrpc":"2.0","id":999,"result":{"content":[]}}',
    b'{"jsonrpc":"2.0","id":2}', b'{"jsonrpc":"2.0","id":2,"result":{}}',
    b'{"jsonrpc":"2.0","id":2,"result":{"content":[],"isError":"false"}}',
    None,
])
def test_unconfirmed_write_never_replays_via_cli(monkeypatch, body):
    _enable_mcp(monkeypatch)
    cli = _fake_cli(monkeypatch)

    def handler(entry, _calls):
        if entry["payload"]["method"] != "tools/call":
            return _json_handler(entry)
        if body is None:
            raise TimeoutError()
        correlated = body.replace(b'"id":2', f'"id":{entry["payload"]["id"]}'.encode())
        return _Resp(200, {"Content-Type": "application/json"}, correlated)

    calls = _install(monkeypatch, handler)
    bridge.record_recipe("test", "recipe")
    bridge.learn("task", "message", "result")
    assert len(_methods(calls, "tools/call")) == 2
    assert cli == []

    # The same unconfirmed outcome must trigger fallback for a read.
    bridge.get_recipe("test")
    assert len(cli) == 1


# -- Scenario 3: session expiry (404) → re-handshake + retry -------------------------------------------------------

def test_expired_session_is_rehandshaked_and_retried(monkeypatch):
    _enable_mcp(monkeypatch)
    state = {"toolcalls": 0}
    import urllib.error

    def handler(entry, _c):
        m = entry["payload"]["method"]
        if m == "tools/call":
            state["toolcalls"] += 1
            if state["toolcalls"] == 1:
                raise urllib.error.HTTPError(entry["url"], 404, "session expired", None, None)
            return _Resp(200, {"Content-Type": "application/json", "Mcp-Session-Id": "sess-2"},
                         json.dumps({"jsonrpc": "2.0", "id": entry["payload"]["id"],
                                     "result": {"content": [{"type": "text", "text": json.dumps(SEARCH_RESULTS)}]}}).encode())
        if m == "initialize":
            sid = "sess-1" if state["toolcalls"] == 0 else "sess-2"
            return _Resp(200, {"Content-Type": "application/json", "Mcp-Session-Id": sid},
                         _json_handler(entry).read())
        return _Resp(202, {"Content-Type": "application/json"}, b"")

    cli = _fake_cli(monkeypatch, stdout="")
    calls = _install(monkeypatch, handler)
    out = bridge.recall("retry me please")

    assert "insight about local work in this repo" in out
    assert len(_methods(calls, "initialize")) == 2, "expired session must be re-handshaken exactly once"
    assert len(_methods(calls, "tools/call")) == 2
    assert cli == [], "the CLI fallback must not be needed after a successful retry"


# -- Scenario 4: fail-soft → CLI fallback, never raise -------------------------------------------------------------

def test_401_falls_back_to_cli_without_raising(monkeypatch):
    _enable_mcp(monkeypatch)
    import urllib.error

    def handler(entry, _c):
        raise urllib.error.HTTPError(entry["url"], 401, "unauthorized", None, None)

    cli = _fake_cli(monkeypatch, stdout=json.dumps(SEARCH_RESULTS))
    calls = _install(monkeypatch, handler)
    out = bridge.recall("who are you calling?")

    assert "insight about local work in this repo" in out  # served by the CLI fallback
    assert cli and cli[0][0][:2] == ("memory", "search")
    assert len(calls) == 1  # one attempt (the initialize) then fallback — no retry storm


@pytest.mark.parametrize("override", [
    {"error": {"code": -32602}},
    {"id": 99},
    {"id": True},
    {"result": None},
    {"result": {"protocolVersion": "unsupported", "capabilities": {"tools": {}}}},
    {"result": {"protocolVersion": "2025-03-26", "capabilities": {}}},
])
def test_invalid_initialize_falls_back_before_notification(monkeypatch, override):
    _enable_mcp(monkeypatch)

    def handler(entry, _calls):
        reply = json.loads(_json_handler(entry).read())
        if "error" in override:
            del reply["result"]
        reply.update(override)
        return _Resp(200, {"Mcp-Session-Id": "invalid-session"}, json.dumps(reply).encode())

    calls = _install(monkeypatch, handler)
    cli = _fake_cli(monkeypatch, stdout=json.dumps(SEARCH_RESULTS))
    assert "insight about local work" in bridge.recall("retry via cli")
    assert cli and [c["payload"]["method"] for c in calls] == ["initialize"]
    assert not bridge._MCP_SESSION["ready"] and bridge._MCP_SESSION["id"] is None


def test_url_error_falls_back_to_cli_without_raising(monkeypatch):
    _enable_mcp(monkeypatch)
    import urllib.error

    def handler(entry, _c):
        raise urllib.error.URLError("connection refused")

    cli = _fake_cli(monkeypatch, stdout=json.dumps(SEARCH_RESULTS))
    _install(monkeypatch, handler)
    out = bridge.recall("is the gateway down?")

    assert "insight about local work in this repo" in out
    assert cli and cli[0][0][:2] == ("memory", "search")


def test_missing_api_key_skips_http_entirely(monkeypatch):
    monkeypatch.setenv("FLOW_MCP_URL", "http://127.0.0.1:8001/agent-system/mcp")
    monkeypatch.delenv("FLOW_MCP_API_KEY", raising=False)
    monkeypatch.delenv("SUPERGATEWAY_API_KEY", raising=False)

    def handler(entry, _c):
        raise AssertionError("no HTTP call is allowed without an API key")

    cli = _fake_cli(monkeypatch, stdout=json.dumps(SEARCH_RESULTS))
    calls = _install(monkeypatch, handler)
    out = bridge.recall("no key, no gateway")

    assert "insight about local work in this repo" in out
    assert calls == []
    assert cli and cli[0][0][:2] == ("memory", "search")


def test_flow_recall_guard_still_short_circuits(monkeypatch):
    _enable_mcp(monkeypatch)
    calls = _install(monkeypatch, lambda e, c: (_ for _ in ()).throw(AssertionError("must not call HTTP")))
    cli = _fake_cli(monkeypatch)
    monkeypatch.setenv("FLOW_RECALL", "0")

    assert bridge.recall("any question at all") == ""
    assert calls == [] and cli == []


# -- Scenario 5: env vars are read per call — setenv after import must take effect ---------------------------------

def test_env_changes_after_import_are_respected(monkeypatch):
    monkeypatch.setenv("FLOW_MCP_URL", "http://127.0.0.1:9991/custom/mcp")
    monkeypatch.setenv("FLOW_MCP_API_KEY", "key-a")
    calls = _install(monkeypatch, lambda entry, _c: _json_handler(entry))
    assert bridge.recall("first call to the custom gateway")

    assert all(c["url"].startswith("http://127.0.0.1:9991/custom/mcp") for c in calls)

    monkeypatch.setenv("FLOW_MCP_URL", "http://127.0.0.1:9992/other-mcp")
    assert bridge.recall("second call after the gateway moved")

    assert calls[-1]["url"].startswith("http://127.0.0.1:9992/other-mcp")
    assert len(_methods(calls, "initialize")) == 2, "a URL change must reset the session and re-handshake"


# -- Scenario 6: all four mapped functions send schema-shaped arguments --------------------------------------------

def test_all_four_functions_send_mcp_schema_arguments(monkeypatch):
    _enable_mcp(monkeypatch)
    long_question = "q" * 500  # must be truncated to 300 chars

    def handler(entry, _c):
        m = entry["payload"]["method"]
        if m in ("initialize", "notifications/initialized"):
            return _json_handler(entry)
        if m == "tools/call":
            tool = entry["payload"]["params"]["name"]
            if tool == "agent_memory_search":
                payload = json.dumps(SEARCH_RESULTS)
            elif tool == "agent_memory_recipe_get":
                payload = json.dumps({"recipe": "use the fallback runner"})
            else:  # index / recipe-record: an empty ok result is enough
                payload = json.dumps([])
            body = {"jsonrpc": "2.0", "id": entry["payload"]["id"],
                    "result": {"content": [{"type": "text", "text": payload}]}}
            return _Resp(200, {"Content-Type": "application/json"}, json.dumps(body).encode())
        raise AssertionError(m)

    calls = _install(monkeypatch, handler)
    bridge.recall(long_question)
    bridge.learn("t-42", "message " + "m" * 400, "RESULT " + "r" * 400)
    bridge.record_recipe("secrets,tests", "the recipe body")
    assert bridge.get_recipe("secrets,tests") == "use the fallback runner"

    by_tool = {}
    for c in _methods(calls, "tools/call"):
        by_tool[c["payload"]["params"]["name"]] = c["payload"]["params"]["arguments"]

    assert by_tool["agent_memory_search"] == {"query": "q" * 300, "top_k": 3}
    assert by_tool["agent_memory_index"] == {
        "task_id": "flow-t-42",
        "text": "task: " + ("message " + "m" * 400)[:150] + " -> " + ("RESULT " + "r" * 400)[:300],
    }
    assert by_tool["agent_memory_recipe_record"] == {"key": "flow-gate:secrets,tests", "recipe": "the recipe body"}
    assert by_tool["agent_memory_recipe_get"] == {"key": "flow-gate:secrets,tests"}
