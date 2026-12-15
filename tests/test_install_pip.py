"""install.py seeds pip in a venv that has none (uv venvs), and fails with a fix when it cannot."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("flow_install", REPO / "install.py")
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


def _venv_without_pip(tmp_path):
    venv = tmp_path / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    bin_dir = venv / ("Scripts" if install.WIN else "bin")
    return venv, bin_dir


@pytest.mark.skipif(importlib.util.find_spec("ensurepip") is None, reason="this Python ships without ensurepip (Debian python3.x-venv)")
def test_venv_without_pip_gets_pip_from_ensurepip(tmp_path, monkeypatch):
    venv, bin_dir = _venv_without_pip(tmp_path)
    monkeypatch.setattr(install, "BIN", bin_dir)
    monkeypatch.setattr(install, "VENV", venv)
    py = bin_dir / ("python.exe" if install.WIN else "python")
    assert subprocess.run([py, "-m", "pip", "--version"], capture_output=True).returncode != 0
    install.ensure_pip()
    assert subprocess.run([py, "-m", "pip", "--version"], capture_output=True).returncode == 0


def test_pip_present_means_no_ensurepip_call(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(install, "run", fake_run)
    install.ensure_pip()
    assert len(calls) == 1 and calls[0][-2:] == ["pip", "--version"]


def test_ensurepip_failure_exits_with_the_fix(tmp_path, monkeypatch):
    venv, bin_dir = _venv_without_pip(tmp_path)
    monkeypatch.setattr(install, "BIN", bin_dir)
    monkeypatch.setattr(install, "VENV", venv)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        code = 1  # pip missing, ensurepip fails
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setattr(install, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        install.ensure_pip()
    assert "ensurepip failed" in str(exc.value)
    assert "uv venv --seed" in str(exc.value)
    assert any("ensurepip" in str(c) for c in calls[1])
