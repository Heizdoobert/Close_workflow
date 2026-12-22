"""B2-T2 human_tty / _read_tty tests (E-23, R-B2W)."""

from __future__ import annotations

import os
import pty
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

import flow_engine.agentbridge.tty as tty

ROOT = Path(__file__).resolve().parents[2]
CODE = (
    "import sys\n"
    "from flow_engine.agentbridge.tty import human_tty\n"
    "sys.exit(0 if human_tty() else 1)\n"
)


pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning")


def _pty_rc(extra_env: Optional[Dict[str, str]] = None) -> int:
    """Run human_tty() in a child on a real pty with an explicit env."""
    env = {"PYTHONPATH": str(ROOT), **(extra_env or {})}
    pid, fd = pty.fork()
    if pid == 0:  # child: controlling tty is the slave side
        try:
            os.execve(sys.executable, [sys.executable, "-B", "-c", CODE], env)
        finally:
            os._exit(3)
    try:
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(fd)
    return os.waitstatus_to_exitcode(status)


def _all_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    monkeypatch.setattr(os, "ttyname", lambda fd: "/dev/pts/9")
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp())


def test_pipes_are_not_human() -> None:
    r = subprocess.run(
        [sys.executable, "-B", "-c", CODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={"PYTHONPATH": str(ROOT)},
        timeout=30,
    )
    assert r.returncode == 1


def test_under_pytest_default_is_false() -> None:
    assert tty.human_tty() is False


def test_claudecode_refused_on_pty() -> None:
    assert _pty_rc({"CLAUDECODE": "1"}) == 1
    assert _pty_rc({"CLAUDECODE": ""}) == 1  # present-but-empty counts as set


def test_pty_child_is_human() -> None:
    # Documents R-B2W (this is NOT a control): a uid-1000 process that allocates a
    # pty and clears CLAUDECODE passes the check.
    assert _pty_rc() == 0


def test_matrix_baseline_true(monkeypatch: pytest.MonkeyPatch) -> None:
    _all_true(monkeypatch)
    assert tty.human_tty({}) is True


@pytest.mark.parametrize("env", [{"CLAUDECODE": "1"}, {"CLAUDECODE": ""}])
def test_claudecode_in_env(monkeypatch: pytest.MonkeyPatch, env: Dict[str, str]) -> None:
    _all_true(monkeypatch)
    assert tty.human_tty(env) is False


def test_claudecode_in_os_environ_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _all_true(monkeypatch)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert tty.human_tty() is True
    monkeypatch.setenv("CLAUDECODE", "")
    assert tty.human_tty() is False


@pytest.mark.parametrize("bad", [0, 1])
def test_not_a_tty(monkeypatch: pytest.MonkeyPatch, bad: int) -> None:
    _all_true(monkeypatch)
    monkeypatch.setattr(os, "isatty", lambda fd: fd != bad)
    assert tty.human_tty({}) is False


def test_ttyname_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    _all_true(monkeypatch)
    monkeypatch.setattr(os, "ttyname", lambda fd: f"/dev/pts/{fd}")
    assert tty.human_tty({}) is False


def test_not_foreground(monkeypatch: pytest.MonkeyPatch) -> None:
    _all_true(monkeypatch)
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp() + 1)
    assert tty.human_tty({}) is False


@pytest.mark.parametrize("name", ["ttyname", "tcgetpgrp", "isatty"])
def test_oserror_is_false(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _all_true(monkeypatch)

    def boom(fd: int) -> Any:
        raise OSError("boom")

    monkeypatch.setattr(os, name, boom)
    assert tty.human_tty({}) is False


def test_read_tty_real_dev_tty_via_pty() -> None:
    """Regression: text-mode open('/dev/tty', 'r+') raised 'not seekable' on a real tty."""
    code = (
        "from flow_engine.agentbridge.tty import _read_tty\n"
        "print('GOT=' + _read_tty('p> '), flush=True)\n"
    )
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execve(sys.executable, [sys.executable, "-B", "-c", code], {"PYTHONPATH": str(ROOT)})
        finally:
            os._exit(3)
    os.write(fd, "h\u00e9llo\n".encode())
    out = b""
    try:
        while True:
            try:
                d = os.read(fd, 4096)
            except OSError:
                break
            if not d:
                break
            out += d
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(fd)
    assert os.waitstatus_to_exitcode(status) == 0, out
    assert b"p> " in out and "GOT=h\u00e9llo".encode() in out
