"""H0: the test-code environment drops every secret name, and wrap(claude=False) hides claude's config."""

import os
import sys

import pytest

from flow_engine import sandbox, secrets


@pytest.fixture(autouse=True)
def pin_bwrap_backend(monkeypatch):
    """wrap() is fail-closed: pin the bwrap backend so these flag-construction tests run
    on every host, even where user namespaces are blocked and the real probe would fail."""
    real_probe = sandbox._probe
    real_probe.cache_clear()
    monkeypatch.setenv("FLOW_SANDBOX", "bwrap")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(sandbox, "_probe", lambda want, os_name, exe_path, image=None: "bwrap")
    yield
    real_probe.cache_clear()


def test_no_secret_env_drops_secret_names_and_keeps_path(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("PATH", os.environ.get("PATH", "/usr/bin"))

    env = secrets.no_secret_env()

    assert "REDIS_PASSWORD" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "PATH" in env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: bwrap sandbox is Linux-only")
def test_wrap_claude_false_hides_claude_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text("{}")
    wd = tmp_path / "wd"
    wd.mkdir()

    cmd = sandbox.wrap(["x"], wd, claude=False)

    assert not any(a == "--bind" and i + 1 < len(cmd) and cmd[i + 1] in (str(claude_dir), str(claude_json))
                   for i, a in enumerate(cmd))
    assert any(a == "--tmpfs" and i + 1 < len(cmd) and cmd[i + 1] == str(claude_dir) for i, a in enumerate(cmd))
    assert any(a == "/dev/null" and i + 1 < len(cmd) and cmd[i + 1] == str(claude_json) for i, a in enumerate(cmd))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: bwrap sandbox is Linux-only")
def test_wrap_default_still_binds_claude_config(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    wd = tmp_path / "wd"
    wd.mkdir()

    cmd = sandbox.wrap(["x"], wd)

    assert any(a == "--bind" and i + 1 < len(cmd) and cmd[i + 1] == str(claude_dir) for i, a in enumerate(cmd))
