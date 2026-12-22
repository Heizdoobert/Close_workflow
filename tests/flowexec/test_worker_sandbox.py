"""B2-T4 worker sandbox tests (spec 6.2; P7, P14, P15; E-3, E-54)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, List, Tuple

import pytest

from flow_engine.flowexec import worker_sandbox
from flow_engine.flowexec.worker_sandbox import (
    SandboxError,
    WorkerSpec,
    build_argv,
    build_env,
    claude_argv,
    probe,
)

BAD = ("/var/lib/agent-bridge", "/var/lib/flowexec", "/etc/agent-claude-code", "/mnt/second_drive", "/run/user")


def spec(t: Path, argv: Tuple[str, ...] = ("/bin/true",)) -> WorkerSpec:
    for n in ("ws/.git", "ctl", "fl", "tr", "pol", "cl"):
        (t / n).mkdir(parents=True)
    (t / "brief.md").write_text("JOB: x")
    return WorkerSpec(t / "ws", t / "ctl", t / "brief.md", t / "fl", t / "tr", t / "pol", t / "cl", (), None, argv)


def binds(a: List[str]) -> List[Tuple[str, ...]]:
    return [tuple(a[i : i + 3]) for i in range(len(a) - 2) if a[i] in ("--bind", "--ro-bind", "--ro-bind-try")]


def seq(a: List[str], *items: str) -> int:
    for i in range(len(a) - len(items) + 1):
        if tuple(a[i : i + len(items)]) == items:
            return i
    return -1


def test_no_agent_bridge_bind_nonet_ignored_git_flag_ro(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FLOW_SANDBOX_NONET", "1")
    a = build_argv(spec(tmp_path))
    assert all(
        not d.startswith(BAD) and not s.startswith("/var/lib/agent-bridge") and s not in ("/", "/home")
        for _, s, d in binds(a)
    )
    assert "--share-net" in a and "--unshare-net" not in a
    assert ("--ro-bind", str(tmp_path / "ws/.git"), "/work/.git") in binds(a)
    assert ("--ro-bind", str(tmp_path / "fl"), "/run/flowexec") in binds(a)


def test_secret_by_fd(tmp_path: Path) -> None:
    a = build_argv(spec(tmp_path), {"API_X": 7})
    assert seq(a, "--ro-bind-data", "7", "/run/secrets/API_X") >= 0


def test_secrets_sorted_by_name(tmp_path: Path) -> None:
    a = build_argv(spec(tmp_path), {"B_Y": 8, "A_X": 7})
    assert seq(a, "--ro-bind-data", "7", "/run/secrets/A_X") < seq(a, "--ro-bind-data", "8", "/run/secrets/B_Y")


@pytest.mark.parametrize("name", ["../x", "claude_token", "", "A" * 65, "1A"])
def test_bad_secret_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(SandboxError):
        build_argv(spec(tmp_path), {name: 3})


@pytest.mark.parametrize("fd", [True, -1])
def test_bad_secret_fd(tmp_path: Path, fd: int) -> None:
    with pytest.raises(SandboxError):
        build_argv(spec(tmp_path), {"API_X": fd})


@pytest.mark.parametrize("var", ["FLOW_SANDBOX", "FLOW_GATE_SANDBOX", "FLOW_SANDBOX_REQUIRED"])
def test_missing_bwrap_fails_closed_despite_env(tmp_path: Path, monkeypatch: Any, var: str) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    s = spec(tmp_path)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv(var, "none")
    with pytest.raises(SandboxError):
        build_argv(s)
    with pytest.raises(SandboxError):
        probe()


def test_error_code() -> None:
    assert SandboxError.code == "FAILED_SANDBOX"


def test_symlinked_source_rejected(tmp_path: Path) -> None:
    s = spec(tmp_path)
    (tmp_path / "wslink").symlink_to(tmp_path / "ws")
    bad = WorkerSpec(tmp_path / "wslink", s.ctl, s.brief, s.flag_dir, s.transcript_dir, s.policy_dir, s.claude_dir, (), None, s.argv)
    with pytest.raises(SandboxError):
        build_argv(bad)


def test_relative_or_missing_source_rejected(tmp_path: Path) -> None:
    s = spec(tmp_path)
    for field, val in (("ctl", Path("ctl")), ("brief", tmp_path / "nope.md")):
        kw = dict(s.__dict__)
        kw[field] = val
        with pytest.raises(SandboxError):
            build_argv(WorkerSpec(**kw))


def test_forbidden_source_rejected(tmp_path: Path, monkeypatch: Any) -> None:
    s = spec(tmp_path)
    forbidden = tmp_path / "forbidden"
    (forbidden / "sub").mkdir(parents=True)
    monkeypatch.setattr(worker_sandbox, "_FORBIDDEN_SRC", (str(forbidden),))
    inner = WorkerSpec(s.workspace, s.ctl, s.brief, s.flag_dir, forbidden / "sub", s.policy_dir, s.claude_dir, (), None, s.argv)
    with pytest.raises(SandboxError):
        build_argv(inner)
    eq = WorkerSpec(s.workspace, s.ctl, s.brief, s.flag_dir, forbidden, s.policy_dir, s.claude_dir, (), None, s.argv)
    with pytest.raises(SandboxError):
        build_argv(eq)


def test_forbidden_equal_rejected(tmp_path: Path, monkeypatch: Any) -> None:
    s = spec(tmp_path)
    monkeypatch.setattr(worker_sandbox, "_FORBIDDEN_EQ", (str(s.policy_dir),))
    with pytest.raises(SandboxError):
        build_argv(s)


def test_layout_and_order(tmp_path: Path) -> None:
    inp = tmp_path / "in0"
    inp.write_text("x")
    idx = tmp_path / "index.json"
    idx.write_text("[]")
    s = spec(tmp_path, ("/bin/echo", "hi"))
    s = WorkerSpec(s.workspace, s.ctl, s.brief, s.flag_dir, s.transcript_dir, s.policy_dir, s.claude_dir, (inp,), idx, s.argv)
    a = build_argv(s)
    assert "--unshare-net" not in a
    assert all(src not in ("/", "/home") for _, src, _ in binds(a))
    assert a[1:5] == ["--unshare-all", "--share-net", "--die-with-parent", "--new-session"]
    assert seq(a, "--tmpfs", "/home/worker/.claude") < seq(a, "--bind", str(tmp_path / "tr"), "/home/worker/.claude/projects")
    assert seq(a, "--bind", str(tmp_path / "ws"), "/work") < seq(a, "--ro-bind", str(tmp_path / "ws/.git"), "/work/.git")
    assert seq(a, "--ro-bind", str(inp), "/inputs/0") >= 0
    assert seq(a, "--ro-bind", str(idx), "/inputs/index.json") >= 0
    assert seq(a, "--bind", str(tmp_path / "ctl"), "/ctl") >= 0
    assert seq(a, "--ro-bind", str(tmp_path / "brief.md"), "/brief.md") >= 0
    assert seq(a, "--ro-bind", str(tmp_path / "pol"), "/etc/claude-code") >= 0
    assert seq(a, "--ro-bind", str(tmp_path / "cl"), "/opt/claude") >= 0
    assert a[-4:] == ["/work", "--", "/bin/echo", "hi"]
    assert a[-5] == "--chdir"


def test_env_exact_and_token_not_in_argv(tmp_path: Path) -> None:
    env = build_env("tok-FAKE", "haiku")
    assert set(env) == {
        "PATH",
        "HOME",
        "LANG",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_SUBAGENT_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE",
        "FLOW_SECRETS_DIR",
    }
    assert env["PATH"] == "/usr/bin:/bin" and env["HOME"] == "/home/worker"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] == "1" and env["FLOW_SECRETS_DIR"] == "/run/secrets"
    assert not any(k.startswith("REDIS_") for k in env)
    assert not any("tok-FAKE" in x for x in build_argv(spec(tmp_path)))


@pytest.mark.parametrize("token", ["", "a\nb", "a\x00b"])
def test_env_bad_token(token: str) -> None:
    with pytest.raises(ValueError) as ei:
        build_env(token, "haiku")
    if token:
        assert token not in str(ei.value)


@pytest.mark.parametrize("model", ["", "a\nb"])
def test_env_bad_model(model: str) -> None:
    with pytest.raises(ValueError):
        build_env("tok-FAKE", model)


def test_claude_argv() -> None:
    assert claude_argv("haiku") == ("/opt/claude/claude", "-p", "--model", "haiku", "--output-format", "stream-json", "--verbose")
    for bad in ("-x", "", "a b", "a\x00b"):
        with pytest.raises(ValueError):
            claude_argv(bad)


def test_real_bwrap_isolation(tmp_path: Path) -> None:
    try:
        probe()
    except SandboxError as e:
        pytest.skip("bwrap unusable here: %s" % e)
    home = str(Path.home())
    script = (
        "[ ! -e /var/lib/agent-bridge ] && [ ! -e /etc/agent-claude-code ] && "
        "[ ! -e %s ] && [ ! -e /var/lib/flowexec ] && touch /work/x && "
        "! touch /brief.md 2>/dev/null && ! touch /work/.git/x 2>/dev/null && "
        '[ "$(cat /run/secrets/API_X)" = fake-not-a-secret ]' % home
    )
    s = spec(tmp_path, ("/bin/sh", "-c", script))
    r, w = os.pipe()
    os.write(w, b"fake-not-a-secret")
    os.close(w)
    try:
        argv = build_argv(s, {"API_X": r})
        p = subprocess.run(argv, pass_fds=(r,), env=build_env("tok-FAKE", "haiku"), capture_output=True, timeout=60)
    finally:
        os.close(r)
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "ws" / "x").exists()


@pytest.mark.parametrize("field,path", [("policy_dir", "/"), ("claude_dir", "/home")])
def test_real_forbidden_eq_rejected(tmp_path: Path, field: str, path: str) -> None:
    if not os.path.isdir(path):
        pytest.skip("%s does not exist" % path)
    kw = dict(spec(tmp_path).__dict__)
    kw[field] = Path(path)
    with pytest.raises(SandboxError):
        build_argv(WorkerSpec(**kw))
