"""B2-T1 plan_submit tests (spec 5.1, P16, GAP-5). Run as the current user."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

import pytest
from planfix import mkplan, pol

import flow_engine.agentbridge as ab
import flow_engine.agentbridge.plan_submit as ps
from flow_engine.agentbridge.plan_submit import (
    bwrap_argv,
    serve,
    server_entry,
    submit_plan,
    writable_mounts,
)
from flow_engine.agentbridge.planschema import PlanError, Policy, sha256_hex

R = "/var/lib/agent-bridge/reports/"
HOSTILE = [
    ({"steps.0.id": "../x"}, "BAD_ID"),
    ({"steps.0.target_branch": "agent/demo/../x"}, "BAD_BRANCH"),
    ({"steps.0.inputs": [{"path": "/etc/passwd", "sha256": "a" * 64}]}, "BAD_INPUT_PATH"),
    (
        {"steps.0.inputs": [{"path": R + "../plans/x", "sha256": "a" * 64}]},
        "BAD_INPUT_PATH",
    ),
    ({"steps.0.secrets": ["claude_token"]}, "BAD_SECRET_NAME"),
    ({"repo": "Other"}, "BAD_REPO"),
    ({"steps.0.secrets": ["TOK"]}, "SECRETS_DISABLED"),
    ({"steps.0.inputs": [{"from_step": "a", "file": "report.md"}]}, "PLAN_SCHEMA"),
]
ROOT = Path(__file__).resolve().parents[2]


def test_constants() -> None:
    assert ab.BRIDGE == Path("/var/lib/agent-bridge")
    assert ab.APPROVER_UID == 1000
    assert ab.SERVER_NAME == "agent-bridge"
    assert ab.INSTALL_ROOT == Path("/opt/agent-bridge")
    assert ab.REPOS_LIST == Path("/etc/flowexec/repos.list")
    assert ab.SECRETS_FLAG == Path("/etc/flowexec/secrets.enabled")


@pytest.mark.parametrize("patch,code", HOSTILE)
def test_hostile_nothing_written(tmp_path: Path, patch: Dict[str, Any], code: str) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    with pytest.raises(PlanError) as e:
        submit_plan(mkplan(patch), d, pol(tmp_path))
    assert e.value.code == code and os.listdir(d) == []


def test_submit_creates_readonly_file(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    raw = mkplan()
    sha = submit_plan(raw, d, pol(tmp_path))
    assert sha == sha256_hex(raw)
    f = d / sha
    assert stat.S_IMODE(f.stat().st_mode) == 0o444 and f.read_bytes() == raw
    assert submit_plan(raw, d, pol(tmp_path)) == sha
    assert os.listdir(d) == [sha]


def test_umask_does_not_change_mode(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    old = os.umask(0o077)
    try:
        sha = submit_plan(mkplan(), d, pol(tmp_path))
    finally:
        os.umask(old)
    assert stat.S_IMODE((d / sha).stat().st_mode) == 0o444


def test_secrets_plan_accepted_with_flag(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    raw = mkplan({"steps.0.secrets": ["TOK"]})
    assert submit_plan(raw, d, pol(tmp_path, secrets=True)) == sha256_hex(raw)


def test_planted_symlink_refused(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    raw = mkplan()
    (d / sha256_hex(raw)).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        submit_plan(raw, d, pol(tmp_path))


def test_existing_mismatch(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    raw = mkplan()
    (d / sha256_hex(raw)).write_bytes(b"other")
    with pytest.raises(PlanError) as e:
        submit_plan(raw, d, pol(tmp_path))
    assert e.value.code == "EXISTING_MISMATCH"


def test_planted_fifo_does_not_hang(tmp_path: Path) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    raw = mkplan()
    os.mkfifo(d / sha256_hex(raw))
    with pytest.raises(PlanError) as e:
        submit_plan(raw, d, pol(tmp_path))
    assert e.value.code == "EXISTING_MISMATCH"


def test_symlinked_plans_dir_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "plans"
    link.symlink_to(real)
    with pytest.raises(OSError):
        submit_plan(mkplan(), link, pol(tmp_path))
    assert os.listdir(real) == []


def test_writable_mounts() -> None:
    mi = (
        "30 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
        "31 30 8:2 /x /var/lib/agent\\040bridge/plans rw,nosuid - ext4 /dev/sda2 rw\n"
        "32 30 8:3 / /usr ro,relatime - ext4 /dev/sda3 rw\n"
    )
    assert writable_mounts(mi) == ["/var/lib/agent bridge/plans"]
    assert writable_mounts("1 0 8:1 / /a\\040b rw - ext4 d rw\n") == ["/a b"]
    assert writable_mounts("1 0 8:1 / /a\\089b rw - ext4 d rw\n") == ["/a\\089b"]
    assert writable_mounts(mi.splitlines()[0] + "\n" + mi.splitlines()[2]) == []


def test_entries() -> None:
    n = server_entry(True)
    args = cast(List[str], n["args"])
    plans = str(ab.BRIDGE / "plans")
    i = args.index("--bind")
    assert n["command"] == "bwrap" and "--unshare-all" in args
    assert args[i : i + 3] == ["--bind", plans, plans]
    assert args == bwrap_argv(ab.BRIDGE / "plans", ab.INSTALL_ROOT, "/usr/bin/python3.11")[1:]
    p = server_entry(False)
    assert "bwrap" not in json.dumps(p)
    assert p == {
        "command": "/usr/bin/python3.11",
        "args": ["-s", "-P", "-m", "flow_engine.agentbridge.plan_submit"],
        "env": {"PYTHONPATH": "/opt/agent-bridge"},
    }
    assert bwrap_argv(Path("/p"), Path("/c"), "py") == [
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--ro-bind", "/", "/", "--bind", "/p", "/p",
        "--setenv", "PYTHONPATH", "/c", "--", "py",
        "-m", "flow_engine.agentbridge.plan_submit",
    ]  # fmt: skip


def _rpc(
    mp: pytest.MonkeyPatch, plans: Path, policy: Optional[Policy], lines: List[bytes]
) -> List[Dict[str, Any]]:
    if policy is not None:
        mp.setattr(ps, "POLICY", policy)
    out = io.BytesIO()
    serve(io.BytesIO(b"".join(lines)), out, plans)
    return [json.loads(x) for x in out.getvalue().splitlines()]


def _msg(i: Optional[int], method: str, params: Optional[Dict[str, Any]] = None) -> bytes:
    m: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if i is not None:
        m["id"] = i
    if params is not None:
        m["params"] = params
    return json.dumps(m).encode() + b"\n"


def _call(i: int, args: Dict[str, Any], name: str = "plan_submit") -> bytes:
    return _msg(i, "tools/call", {"name": name, "arguments": args})


def test_serve_protocol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    r = _rpc(
        monkeypatch,
        d,
        None,
        [
            _msg(1, "initialize", {"protocolVersion": "2025-03-26"}),
            _msg(None, "notifications/initialized"),
            _msg(2, "tools/list"),
            _msg(3, "bogus"),
            _call(4, {"plan": "x"}, "other"),
            b"not json\n",
            b"[1]\n",
        ],
    )
    assert r[0]["result"]["protocolVersion"] == "2025-03-26"
    assert r[0]["result"]["serverInfo"] == {"name": "agent-bridge", "version": "1"}
    tools = r[1]["result"]["tools"]
    assert [t["name"] for t in tools] == ["plan_submit"]
    assert tools[0]["inputSchema"]["required"] == ["plan"]
    assert r[2]["error"]["code"] == -32601
    assert r[3]["error"]["code"] == -32602
    assert r[4]["error"]["code"] == -32700 and r[5]["error"]["code"] == -32600
    assert len(r) == 6 and os.listdir(d) == []


def test_serve_plan_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    p = pol(tmp_path)
    bad = mkplan({"repo": "Other"}).decode()
    good = mkplan().decode()
    r = _rpc(
        monkeypatch,
        d,
        p,
        [
            _call(1, {"plan": bad}),
            _call(2, {"plan": good}),
            _call(3, {}),
            _call(4, {"plan": good, "x": 1}),
            _call(5, {"plan": 7}),
            _call(6, {"plan": "\ud800"}),
            _msg(7, "tools/call", {"name": "plan_submit"}),
        ],
    )
    t = [x["result"]["content"][0]["text"] for x in r]
    assert r[0]["result"]["isError"] and t[0].startswith("BAD_REPO")
    assert r[1]["result"]["isError"] is False
    assert t[1] == sha256_hex(good.encode()) and os.listdir(d) == [t[1]]
    assert [x["result"]["isError"] for x in r[2:]] == [True] * 5
    assert t[2:5] == ["PLAN_SCHEMA"] * 3 and t[5] == "PLAN_UTF8" and t[6] == "PLAN_SCHEMA"


def test_serve_internal_error_leaks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _rpc(monkeypatch, tmp_path / "missing", pol(tmp_path), [_call(1, {"plan": mkplan().decode()})])
    assert r[0]["result"]["isError"] and r[0]["result"]["content"][0]["text"] == "INTERNAL"


def test_serve_oversize_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "plans"
    d.mkdir()
    r = _rpc(monkeypatch, d, None, [b"x" * (2 * 1024 * 1024 + 10) + b"\n", _msg(1, "tools/list")])
    assert r[0]["error"]["code"] == -32600
    assert r[1]["result"]["tools"][0]["name"] == "plan_submit"


def _run(*args: str) -> "subprocess.CompletedProcess[str]":
    env = {"PYTHONPATH": str(ROOT), "PATH": os.environ.get("PATH", "")}
    return subprocess.run(
        [sys.executable, "-B", "-m", "flow_engine.agentbridge.plan_submit", *args],
        capture_output=True, text=True, env=env, cwd=str(ROOT),
    )  # fmt: skip


def test_cli_print_entry_and_bad_argv() -> None:
    r = _run("--print-entry", "plain")
    assert r.returncode == 0 and json.loads(r.stdout) == server_entry(False)
    r = _run("--print-entry", "nested")
    assert json.loads(r.stdout) == server_entry(True)
    for argv in (("--plans", "/tmp/x"), ("--print-entry",), ("--print-entry", "x")):
        r = _run(*argv)
        assert r.returncode == 2 and r.stderr


def test_gap5_isolated_import(tmp_path: Path) -> None:
    pkg = tmp_path / "flow_engine" / "agentbridge"
    pkg.mkdir(parents=True)
    (tmp_path / "flow_engine" / "__init__.py").write_text("")
    for f in (ROOT / "flow_engine" / "agentbridge").glob("*.py"):
        shutil.copy(f, pkg / f.name)
    pol(tmp_path)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from flow_engine.agentbridge.plan_submit import submit_plan\n"
        "from flow_engine.agentbridge.planschema import validate_plan\n"
        "import flow_engine.agentbridge.planschema as m\n"
        "assert m.__file__.startswith(sys.argv[1])\n"
        "validate_plan(sys.stdin.buffer.read(), m.Policy(repos_list=m.Path(sys.argv[2])))\n"
    )
    r = subprocess.run(
        [sys.executable, "-I", "-c", code, str(tmp_path), str(tmp_path / "pol" / "repos.list")],
        input=mkplan(), capture_output=True,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr.decode()


def test_no_foreign_flow_engine_imports() -> None:
    pat = re.compile(r"^\s*(?:from|import)\s+flow_engine\.(\w+)", re.MULTILINE)
    for f in (ROOT / "flow_engine" / "agentbridge").glob("*.py"):
        for m in pat.finditer(f.read_text()):
            assert m.group(1) == "agentbridge", (f.name, m.group(0))
