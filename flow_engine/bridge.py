"""Link to the Agent_system package (`agent-system` CLI): recall before a task, learn after it. Always optional."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def agent_system():
    """Find agent-system next to this interpreter (shared venv) or on PATH."""
    exe = "agent-system.exe" if os.name == "nt" else "agent-system"
    for cand in (Path(sys.executable).parent / exe, shutil.which("agent-system")):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def run_agent(*args, cwd=None, timeout=60):
    exe = agent_system()
    if not exe:
        return subprocess.CompletedProcess(args, 127, "", "agent-system not installed")
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


ABS_PATH = re.compile(r"(?<![\w.])/(?:mnt|home|Users|opt|srv|var)/[^\s,;:)\]]+")


def local(item, root):
    """False when an insight cites an absolute path outside the repo being worked on: an agent given a foreign path reads and writes there (Light-Story audit, 2026-11-11)."""
    root = os.path.realpath(root or os.environ.get("FLOW_WORKDIR") or os.getcwd())
    return all(os.path.realpath(p) == root or os.path.realpath(p).startswith(root + os.sep) for p in ABS_PATH.findall(item))


# ---------------------------------------------------------------------------
# MCP Streamable HTTP client (stdlib-only, optional).
# Every path fails soft to the CLI fallback above; a misconfigured gateway can
# never crash the caller.
# ---------------------------------------------------------------------------

_MCP_DEFAULT_URL = "http://127.0.0.1:8001/agent-system/mcp"
_MCP_PROTOCOL = "2025-03-26"
_MCP_LOCK = threading.Lock()
_MCP_SESSION = {"id": None, "nonce": 0, "ready": False, "url": ""}


def _mcp_url() -> str:
    """Env read per call (dynamic config, test override). Empty string means MCP off."""
    val = os.environ.get("FLOW_MCP_URL")
    return _MCP_DEFAULT_URL if val is None else (val or "")


def _mcp_key() -> str:
    return os.environ.get("FLOW_MCP_API_KEY") or os.environ.get("SUPERGATEWAY_API_KEY") or ""


def _mcp_headers(with_session: bool) -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    key = _mcp_key()
    if key:
        headers["Authorization"] = "Bearer " + key
    if with_session and _MCP_SESSION.get("id"):
        headers["Mcp-Session-Id"] = _MCP_SESSION["id"]
    return headers


def _loads(text: str) -> Any:
    """json.loads for untrusted reply text: deep nesting raises RecursionError, which the callers' contract says is a ValueError."""
    try:
        return json.loads(text)
    except RecursionError as e:
        raise ValueError(f"JSON nested too deep: {e}")


def _mcp_post(payload: dict, with_session: bool, timeout: float):
    """POST one JSON-RPC message. Returns (status, headers-dict, body-bytes); raises on transport errors."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(_mcp_url(), data=data, headers=_mcp_headers(with_session), method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, dict(resp.headers), resp.read()


def _mcp_parse(headers: dict, body: bytes, req_id: int):
    """Read the JSON-RPC response correlated to this request."""
    ctype = ""
    for k, v in (headers or {}).items():
        if k.lower() == "content-type":
            ctype = (v or "").lower()
    text = body.decode("utf-8")
    stripped = text.lstrip()
    if "text/event-stream" in ctype or stripped.startswith(("event:", "data:")):
        for event in text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
            chunk = "\n".join(line[5:] for line in event.split("\n") if line.startswith("data:"))
            try:
                reply = _loads(chunk)
            except ValueError:
                continue
            if isinstance(reply, dict) and "method" not in reply and type(reply.get("id")) is int and reply["id"] == req_id:
                break
        else:
            raise ValueError("SSE stream missing matching response")
    else:
        reply = _loads(text)
    if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or "method" in reply
            or type(reply.get("id")) is not int or reply["id"] != req_id
            or ("result" in reply) == ("error" in reply)):
        raise ValueError("Invalid MCP response")
    return reply


def _mcp_handshake() -> None:
    """Negotiate a tools session before notifying the server. Caller holds _MCP_LOCK."""
    _MCP_SESSION["nonce"] += 1
    req_id = _MCP_SESSION["nonce"]
    _status, headers, body = _mcp_post(
        {"jsonrpc": "2.0", "id": req_id, "method": "initialize",
         "params": {"protocolVersion": _MCP_PROTOCOL,
                    "clientInfo": {"name": "flow-engine-bridge", "version": "0.5.0"},
                    "capabilities": {}}},
        with_session=False, timeout=30)
    reply = _mcp_parse(headers, body, req_id)
    result = reply.get("result")
    if not isinstance(result, dict) or result.get("protocolVersion") != _MCP_PROTOCOL:
        raise ValueError("MCP protocol version not negotiated")
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
        raise ValueError("MCP server did not advertise tools")
    for k, v in (headers or {}).items():
        if k.lower() == "mcp-session-id":
            _MCP_SESSION["id"] = v
    _status, _headers, _body = _mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                                         with_session=True, timeout=30)
    _MCP_SESSION["url"] = _mcp_url()
    _MCP_SESSION["ready"] = True


_UNCONFIRMED = "MCP tool outcome unconfirmed"


def _mcp_call(tool: str, arguments: dict, timeout: float = 60):
    """Call a tool after handshake. Retry expired sessions once. Return (ok, result, reason)."""
    url = _mcp_url()
    if not url:
        return False, "", "MCP off: FLOW_MCP_URL empty"
    if not _mcp_key():
        return False, "", "MCP off: no FLOW_MCP_API_KEY / SUPERGATEWAY_API_KEY"
    dispatched = False
    try:
        with _MCP_LOCK:
            if not _MCP_SESSION["ready"] or _MCP_SESSION["url"] != url:
                _MCP_SESSION["id"], _MCP_SESSION["ready"] = None, False
                _mcp_handshake()
            _MCP_SESSION["nonce"] += 1
            req_id = _MCP_SESSION["nonce"]
            payload = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}}
            try:
                dispatched = True
                _status, headers, body = _mcp_post(payload, with_session=True, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return False, "", "MCP authorization rejected"
                retry_read = e.code == 400 and tool in ("agent_memory_search", "agent_memory_recipe_get")
                if (e.code != 404 and not retry_read) or not _MCP_SESSION.get("id"):
                    raise
                dispatched = False
                _MCP_SESSION["id"], _MCP_SESSION["ready"] = None, False
                _mcp_handshake()
                dispatched = True
                _status, headers, body = _mcp_post(payload, with_session=True, timeout=timeout)
            result = _mcp_parse(headers, body, req_id)
    except Exception:
        return False, "", _UNCONFIRMED if dispatched else "MCP handshake failed"
    inner = result.get("result")
    if (not isinstance(inner, dict) or not isinstance(inner.get("content"), list)
            or inner.get("isError", False) is not False):
        return False, "", _UNCONFIRMED
    return True, result, ""


def _mcp_text_payload(result) -> str:
    """The text payload of a tools/call result ('' when none, or the tool reported an error)."""
    if not isinstance(result, dict):
        return ""
    r = result.get("result", result)
    if isinstance(r, dict):
        if r.get("isError"):
            return ""
        content = r.get("content")
    else:
        content = r
    parts = []
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
            elif isinstance(c, str):
                parts.append(c)
    elif isinstance(content, str):
        parts.append(content)
    return "\n".join(parts).strip()


def _mcp_items(result):
    """Insight texts out of a search-style result ([] when the tool found nothing)."""
    text = _mcp_text_payload(result)
    if not text:
        return []
    try:
        data = _loads(text)
    except ValueError:
        return [text]
    if isinstance(data, list):
        out = []
        for r in data:
            if isinstance(r, dict) and isinstance(r.get("content"), str):
                out.append(r["content"])
            elif isinstance(r, str):
                out.append(r)
        return out
    if isinstance(data, dict) and isinstance(data.get("content"), str):
        return [data["content"]]
    return [text]


def _mcp_recipe(result) -> str:
    text = _mcp_text_payload(result)
    if not text:
        return ""
    try:
        data = _loads(text)
    except ValueError:
        return text
    if isinstance(data, dict) and isinstance(data.get("recipe"), str):
        return data["recipe"]
    return text


LEARN_MESSAGE_CHARS, LEARN_RESULT_CHARS = 150, 300
ITEM_CHARS = len("task:  -> ") + LEARN_MESSAGE_CHARS + LEARN_RESULT_CHARS  # longest text learn writes: recall must not cut its lesson off


def recall(message, max_bytes=1500, root=None):
    """Prior insights relevant to the task, as a short prompt prefix ('' when nothing useful). MCP-first, CLI fallback. Insights naming paths outside `root` (default FLOW_WORKDIR or cwd) are dropped."""
    if os.environ.get("FLOW_RECALL", "1") != "1":
        return ""
    items = None
    ok, result, _reason = _mcp_call("agent_memory_search", {"query": message[:300], "top_k": 3}, timeout=30)
    if ok:
        items = _mcp_items(result)
    if items is None:
        p = run_agent("memory", "search", "--query", message[:300], "--top-k", "3", timeout=30)
        try:
            items = [r["content"][:ITEM_CHARS] for r in json.loads(p.stdout)]
        except Exception:
            return ""
    items = [i[:ITEM_CHARS] for i in items if local(i, root)]
    text = "Known from earlier tasks (use only if relevant):"
    for n, item in enumerate(items):
        longer = f"{text}\n- {item}"
        if n and len(longer.encode()) > max_bytes:  # drop whole items from the end; the top hit always stays
            break
        text = longer
    return text.encode()[:max_bytes].decode(errors="ignore") + "\n\n" if items else ""


def learn(task_id, message, result):
    """Index a finished task so the next recall can find it. MCP-first, CLI fallback."""
    if os.environ.get("FLOW_LEARN", "1") != "1" or not result:
        return
    text = f"task: {message[:LEARN_MESSAGE_CHARS]} -> {result[:LEARN_RESULT_CHARS]}"
    ok, _r, _reason = _mcp_call("agent_memory_index", {"task_id": f"flow-{task_id}", "text": text}, timeout=60)
    if not ok and _reason != _UNCONFIRMED:
        run_agent("memory", "index", "--id", f"flow-{task_id}", "--category", "core_knowledge", "--content", text, timeout=60)


def record_recipe(names, text):
    ok, _r, _reason = _mcp_call("agent_memory_recipe_record", {"key": f"flow-gate:{names}", "recipe": text}, timeout=60)
    if not ok and _reason != _UNCONFIRMED:
        run_agent("memory", "recipe-record", "--key", f"flow-gate:{names}", "--recipe", text, timeout=60)


def get_recipe(names):
    """Stored fix for an earlier failure with the same gate names ('' when none). MCP-first, CLI fallback."""
    key = f"flow-gate:{names}"
    ok, result, _reason = _mcp_call("agent_memory_recipe_get", {"key": key}, timeout=30)
    if ok:
        return _mcp_recipe(result)[:500]
    p = run_agent("memory", "recipe-get", "--key", key, timeout=30)
    try:
        return _loads(p.stdout)["recipe"][:500] if p.returncode == 0 else ""
    except (ValueError, KeyError, TypeError):  # "No recipe found ..." is plain text
        return ""
