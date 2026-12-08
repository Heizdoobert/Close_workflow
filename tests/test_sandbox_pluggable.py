from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from flow_engine import sandbox


@pytest.fixture
def binaries(monkeypatch):
    sandbox._probe.cache_clear()
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/bin/" + name)
    yield run
    sandbox._probe.cache_clear()


def test_selector_matrix(monkeypatch, binaries):
    monkeypatch.setenv("FLOW_KIRI_IMAGE", "local/toolchain:test")
    for platform in ("nt", "posix"):
        monkeypatch.setattr(sandbox, "os", SimpleNamespace(name=platform, environ=os.environ))
        bwrap = "bwrap" if platform == "posix" else None
        for want, expected in {
            "auto": bwrap or "kiri", "bwrap": bwrap, "kiri": "kiri",
            "none": None, "invalid": None,
        }.items():
            monkeypatch.setenv("FLOW_SANDBOX", want)
            assert sandbox.available() == sandbox.backend_name() == expected


def test_cache_and_dynamic_env(monkeypatch, binaries):
    monkeypatch.setattr(sandbox, "os", SimpleNamespace(name="posix", environ=os.environ))
    monkeypatch.delenv("FLOW_SANDBOX", raising=False)
    assert sandbox.available() == sandbox.available() == "bwrap"
    binaries.assert_called_once()
    monkeypatch.setenv("FLOW_SANDBOX", "BWRAP")
    assert sandbox.available() == "bwrap"
    assert binaries.call_count == 2
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: "/other/bwrap")
    binaries.return_value.returncode = 1
    assert sandbox.available() is None
    assert binaries.call_count == 3
    monkeypatch.setenv("FLOW_SANDBOX", "none")
    assert sandbox.available() is None
    assert binaries.call_count == 3


def test_kiri_container_contract(tmp_path, binaries, monkeypatch):
    monkeypatch.setenv("FLOW_SANDBOX", "kiri")
    monkeypatch.delenv("FLOW_KIRI_IMAGE", raising=False)
    assert sandbox.available() is None
    image = "local/toolchain:test"
    monkeypatch.setenv("FLOW_KIRI_IMAGE", image)
    assert sandbox.available() == "kiri"
    assert binaries.call_args.args[0][-4:] == ["--entrypoint", "true", "--", image]
    config = tmp_path / ".claude"
    monkeypatch.setattr(sandbox, "_claude_homes", lambda: [config])
    work = tmp_path / "repo"
    work.mkdir()
    cmd = sandbox.wrap(["claude", "one argument", "--flag"], work)
    assert cmd[:3] == ["/bin/kiri", "run", "--rm"]
    assert "--read-only" in cmd and "--pull=never" in cmd
    assert cmd[-6:] == ["--entrypoint", "claude", "--", image, "one argument", "--flag"]
    assert f"type=bind,source={work},target=/workspace" in cmd
    assert f"type=bind,source={config},target=/flow-home/.claude" in cmd
    assert "ANTHROPIC_API_KEY" in cmd
    accept = tmp_path / "accept.sh"
    accept.touch()
    cmd = sandbox.wrap(["bash", str(accept)], work, claude=False)
    assert cmd[-5:] == ["--entrypoint", "bash", "--", image, "/flow-accept.sh"]
    assert f"type=bind,source={accept},target=/flow-accept.sh,readonly" in cmd
    assert all(".claude" not in arg for arg in cmd)
    assert "ANTHROPIC_API_KEY" not in cmd
    cmd = sandbox.wrap([sys.executable, "-m", "pytest"], work, claude=False)
    assert cmd[-6:] == ["--entrypoint", "python", "--", image, "-m", "pytest"]
    monkeypatch.setenv("FLOW_KIRI_IMAGE", "local/toolchain:missing")
    binaries.return_value.returncode = 125
    assert sandbox.available() is None


def test_claude_policy(monkeypatch, tmp_path):
    config = tmp_path / ".claude"
    config.mkdir()
    monkeypatch.setattr(sandbox, "available", lambda: "bwrap")
    monkeypatch.setattr(sandbox, "_claude_homes", lambda: [config])
    monkeypatch.setattr(sandbox, "_hidden", lambda wd: [])
    monkeypatch.setattr(sandbox, "_no_signing", lambda wd: [])
    default = sandbox.wrap(["cmd"], tmp_path)
    assert default == sandbox.wrap(["cmd"], tmp_path, claude=True)
    i = default.index(str(config))
    assert default[i-1:i+2] == ["--bind", str(config), str(config)]
    hidden = sandbox.wrap(["cmd"], tmp_path, claude=False)
    assert hidden[hidden.index(str(config))-1] == "--tmpfs"


def test_wrap_fails_closed(monkeypatch, tmp_path, binaries):
    monkeypatch.setenv("FLOW_SANDBOX", "auto")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="sandbox"):
        sandbox.wrap(["cmd"], tmp_path)
    binaries.assert_not_called()


def test_import_independent_of_engine():
    subprocess.run([sys.executable, "-c",
                    "import sys; from flow_engine import sandbox; "
                    "assert 'flow_engine.engine' not in sys.modules; from flow_engine import engine"],
                   check=True)
