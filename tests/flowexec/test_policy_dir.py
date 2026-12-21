"""B2-T8 part A: worker policy dir is the B1-installed /etc/flowexec/worker-claude-code."""

from __future__ import annotations

import inspect
import json
import shlex
from pathlib import Path
from typing import Any, Dict

import pytest

from flow_engine.flowexec import worker_sandbox
from flow_engine.flowexec.runner import Config
from flow_engine.flowexec.worker_sandbox import SandboxError, WorkerSpec, build_argv

ROOT = Path(__file__).resolve().parents[2]
HOST = Path("/etc/flowexec/worker-claude-code")


def setup(t: Path, monkeypatch: Any) -> Dict[str, Any]:
    f = t / "F"
    for n in ("wcc", "wcc/sub", "other", "ctl", "tr", "fl", "cl", "ws/.git"):
        (f / n if n in ("wcc", "wcc/sub", "other") else t / n).mkdir(parents=True)
    (t / "brief.md").write_text("JOB")
    monkeypatch.setattr(worker_sandbox, "_FORBIDDEN_SRC", (str(f),))
    monkeypatch.setattr(worker_sandbox, "_POLICY_OK", (str(f / "wcc"),))
    return {
        "workspace": t / "ws", "ctl": t / "ctl", "brief": t / "brief.md", "flag_dir": t / "fl",
        "transcript_dir": t / "tr", "policy_dir": f / "wcc", "claude_dir": t / "cl", "inputs": (),
        "inputs_index": None, "argv": ("/bin/true",),
    }


def test_default_policy_dir() -> None:
    c = Config(Path("/b"), Path("/s"), 1, {}, lambda: 0.0, lambda s: None, None)  # type: ignore[arg-type]
    assert c.policy_dir == Path("/etc/flowexec/worker-claude-code")


def test_constants() -> None:
    assert "/etc/flowexec" in worker_sandbox._FORBIDDEN_SRC
    assert worker_sandbox._POLICY_OK == ("/etc/flowexec/worker-claude-code",)


def test_policy_allowed_exact(tmp_path: Path, monkeypatch: Any) -> None:
    kw = setup(tmp_path, monkeypatch)
    a = build_argv(WorkerSpec(**kw))
    pol = str(kw["policy_dir"])
    assert any(a[i : i + 3] == ["--ro-bind", pol, "/etc/claude-code"] for i in range(len(a) - 2))


@pytest.mark.parametrize("sub", ["", "other", "wcc/sub"])
def test_policy_not_exact_refused(tmp_path: Path, monkeypatch: Any, sub: str) -> None:
    kw = setup(tmp_path, monkeypatch)
    kw["policy_dir"] = tmp_path / "F" / sub if sub else tmp_path / "F"
    with pytest.raises(SandboxError):
        build_argv(WorkerSpec(**kw))


@pytest.mark.parametrize("field", ["workspace", "ctl", "transcript_dir"])
def test_allow_is_per_field(tmp_path: Path, monkeypatch: Any, field: str) -> None:
    kw = setup(tmp_path, monkeypatch)
    kw[field] = tmp_path / "F" / "wcc"
    if field == "workspace":
        (tmp_path / "F" / "wcc" / ".git").mkdir()
    with pytest.raises(SandboxError):
        build_argv(WorkerSpec(**kw))


def test_policy_symlink_refused(tmp_path: Path, monkeypatch: Any) -> None:
    kw = setup(tmp_path, monkeypatch)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "F" / "wcc")
    kw["policy_dir"] = link
    with pytest.raises(SandboxError):
        build_argv(WorkerSpec(**kw))


def test_no_worker_policy_string() -> None:
    needle = "worker-" + "policy"
    me = Path(__file__).resolve()
    for d in ("flow_engine", "deploy", "tests"):
        for p in (ROOT / d).rglob("*"):
            if p.is_file() and p.resolve() != me and "__pycache__" not in p.parts and p.suffix != ".pyc":
                assert needle not in p.read_text(errors="ignore"), str(p)


@pytest.mark.skipif(not HOST.exists(), reason="B1 policy dir not installed")
def test_host_policy_consistent() -> None:
    s = json.loads((HOST / "managed-settings.json").read_text())
    n = 0
    for e in s["hooks"]["PreToolUse"]:
        for h in e["hooks"]:
            for arg in shlex.split(h["command"]):
                if arg.startswith("/") and arg.endswith(".py"):
                    assert arg.startswith("/etc/claude-code/"), arg
                    assert (HOST / arg[len("/etc/claude-code/"):]).is_file()
                    n += 1
    assert n >= 1
    assert "/run/flowexec/handover_only" in (HOST / "hooks/handover_only.py").read_text()
    assert "Agent" in s["permissions"]["deny"]
    assert json.loads((HOST / "managed-mcp.json").read_text())["mcpServers"] == {}


def test_check_source_default_allow_is_empty() -> None:
    # a default is bound at def time, so the monkeypatched tests above cannot see it change
    assert inspect.signature(worker_sandbox._check_source).parameters["allow"].default == ()


@pytest.mark.skipif(not HOST.exists(), reason="B1 policy dir not installed")
@pytest.mark.parametrize("field", ["workspace", "ctl", "policy_dir"])
def test_real_policy_dir_only_allowed_as_policy_dir(tmp_path: Path, monkeypatch: Any, field: str) -> None:
    kw = setup(tmp_path, monkeypatch)
    monkeypatch.undo()  # the real _FORBIDDEN_SRC and _POLICY_OK
    with pytest.raises(SandboxError):
        worker_sandbox._check_source(Path(worker_sandbox.POLICY_DIR))
    kw["policy_dir"] = HOST
    if field == "policy_dir":
        build_argv(WorkerSpec(**kw))
        return
    kw[field] = HOST
    with pytest.raises(SandboxError):
        build_argv(WorkerSpec(**kw))
