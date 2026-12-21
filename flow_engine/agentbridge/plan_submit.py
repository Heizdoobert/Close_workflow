"""plan_submit: the only write path an agent has into the plans directory (P16).

Newline-delimited JSON-RPC 2.0 (MCP stdio) with one tool. The plan is validated,
then stored under its own sha256 (O_EXCL, no symlink follow, mode 0o444).
Imports only the stdlib and flow_engine.agentbridge (GAP-5).
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import IO, Any, Dict, List, Optional

from flow_engine.agentbridge import BRIDGE, INSTALL_ROOT, SERVER_NAME
from flow_engine.agentbridge.planschema import (
    MAX_PLAN_BYTES,
    PlanError,
    Policy,
    validate_plan,
)

LIMIT = 2 * 1024 * 1024
POLICY = Policy()  # serve() reads this; tests replace it
PYTHON = "/usr/bin/python3.11"
MODULE = "flow_engine.agentbridge.plan_submit"
TOOL: Dict[str, Any] = {
    "name": "plan_submit",
    "description": "Submit a plan (JSON text). Returns its sha256 on success.",
    "inputSchema": {
        "type": "object",
        "properties": {"plan": {"type": "string"}},
        "required": ["plan"],
        "additionalProperties": False,
    },
}


def submit_plan(raw: bytes, plans_dir: Path, policy: Policy = Policy()) -> str:
    plan = validate_plan(raw, policy)
    name = plan.sha256
    dfd = os.open(plans_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o444,
                dir_fd=dfd,
            )
        except FileExistsError:
            # O_NONBLOCK: a planted FIFO must not hang the open
            rfd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd
            )
            with os.fdopen(rfd, "rb") as g:
                if not stat.S_ISREG(os.fstat(g.fileno()).st_mode):
                    raise PlanError("EXISTING_MISMATCH") from None
                if g.read(MAX_PLAN_BYTES + 1) != raw:
                    raise PlanError("EXISTING_MISMATCH") from None
            return name
        try:
            with os.fdopen(fd, "wb", buffering=0) as f:
                os.fchmod(f.fileno(), 0o444)  # the umask must not change the mode
                view = memoryview(raw)
                while view:
                    view = view[f.write(view) :]
                os.fsync(f.fileno())
        except BaseException:
            os.unlink(name, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)
    return name


def _reply(w: IO[bytes], msg: Dict[str, Any]) -> None:
    w.write(json.dumps(msg).encode("utf-8") + b"\n")
    w.flush()


def _error(i: Any, code: int, text: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": i, "error": {"code": code, "message": text}}


def _result(i: Any, text: str, is_error: bool) -> Dict[str, Any]:
    body = {"content": [{"type": "text", "text": text}], "isError": is_error}
    return {"jsonrpc": "2.0", "id": i, "result": body}


def _call(i: Any, params: Any, plans_dir: Path) -> Dict[str, Any]:
    if not isinstance(params, dict) or params.get("name") != "plan_submit":
        return _error(i, -32602, "unknown tool")
    args = params.get("arguments")
    if not isinstance(args, dict) or set(args) != {"plan"} or not isinstance(args["plan"], str):
        return _result(i, "PLAN_SCHEMA", True)
    try:
        raw = args["plan"].encode("utf-8")
    except UnicodeEncodeError:
        return _result(i, "PLAN_UTF8", True)
    try:
        return _result(i, submit_plan(raw, plans_dir, POLICY), False)
    except PlanError as e:
        return _result(i, e.code + (": " + e.detail if e.detail else ""), True)
    except Exception:  # no path or traceback ever reaches the agent
        return _result(i, "INTERNAL", True)


def _handle(msg: Any, plans_dir: Path) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return _error(None, -32600, "invalid request")
    if "id" not in msg:
        return None  # notification
    i, method = msg["id"], msg.get("method")
    if method == "initialize":
        p = msg.get("params")
        v = p.get("protocolVersion") if isinstance(p, dict) else None
        info = {"name": SERVER_NAME, "version": "1"}
        return {
            "jsonrpc": "2.0",
            "id": i,
            "result": {
                "protocolVersion": v if isinstance(v, str) else "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": info,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": i, "result": {"tools": [TOOL]}}
    if method == "tools/call":
        return _call(i, msg.get("params"), plans_dir)
    return _error(i, -32601, "method not found")


def serve(rfile: IO[bytes], wfile: IO[bytes], plans_dir: Path) -> None:
    while True:
        line = rfile.readline(LIMIT)
        if not line:
            return
        if len(line) >= LIMIT and not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):  # discard to the next newline
                line = rfile.readline(LIMIT)
            _reply(wfile, _error(None, -32600, "line too long"))
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            _reply(wfile, _error(None, -32700, "parse error"))
            continue
        out = _handle(msg, plans_dir)
        if out is not None:
            _reply(wfile, out)


def bwrap_argv(plans_dir: Path, code_root: Path, python: str) -> List[str]:
    return [
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/", "/", "--bind", str(plans_dir), str(plans_dir),
        "--setenv", "PYTHONPATH", str(code_root), "--", python, "-m", MODULE,
    ]  # fmt: skip


def server_entry(
    nested: bool,
    plans_dir: Path = BRIDGE / "plans",
    code_root: Path = INSTALL_ROOT,
    python: str = PYTHON,
) -> Dict[str, object]:
    if nested:
        return {
            "command": "bwrap",
            "args": bwrap_argv(plans_dir, code_root, python)[1:],
            "env": {},
        }
    # -P: no cwd on sys.path; -s: no user site (hardening beyond the plain command)
    return {
        "command": python,
        "args": ["-s", "-P", "-m", MODULE],
        "env": {"PYTHONPATH": str(code_root)},
    }


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def writable_mounts(mountinfo: str) -> List[str]:
    found = []
    for line in mountinfo.splitlines():
        f = line.split()
        if len(f) > 5 and "rw" in f[5].split(","):
            mp = _unescape(f[4])
            if mp != "/":
                found.append(mp)
    return found


def main(argv: List[str]) -> int:
    if not argv:
        serve(sys.stdin.buffer, sys.stdout.buffer, BRIDGE / "plans")
        return 0
    if len(argv) == 2 and argv[0] == "--print-entry" and argv[1] in ("nested", "plain"):
        print(json.dumps(server_entry(argv[1] == "nested")))
        return 0
    print("usage: plan_submit [--print-entry nested|plain]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
