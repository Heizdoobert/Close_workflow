"""The Windows branch of the repo git lock polls LK_NBLCK until a deadline, instead of LK_LOCK giving up after ~10 s.

Runs on Linux with a fake msvcrt, a fake clock and a fake sleep, so no Windows host is needed. Real Windows behaviour
is not verified here.
"""

import os
import sys
from unittest import mock

import pytest

from flow_engine import plangit
from flow_engine.planbase import PlanError


class FakeMsvcrt:
    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self, fails):
        self.fails = fails  # how many LK_NBLCK calls fail before one succeeds (float("inf") = never)
        self.nb_calls = 0
        self.fds = []

    def locking(self, fd, mode, n):
        self.fds.append(fd)
        if mode == self.LK_NBLCK:
            self.nb_calls += 1
            if self.fails > 0:
                self.fails -= 1
                raise OSError(13, "The process cannot access the file because it is being used by another process")


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def test_nt_lock_acquires_after_transient_failures(tmp_path):
    fh = open(tmp_path / "lock", "a+")
    try:
        mc = FakeMsvcrt(fails=3)
        fc = FakeClock()
        plangit._lock_nt(fh, 60, msvcrt=mc, clock=fc.clock, sleep=fc.sleep)
        assert mc.nb_calls == 4
        assert len(fc.sleeps) == 3
    finally:
        fh.close()


def test_nt_lock_times_out_with_plan_error_at_deadline(tmp_path):
    fh = open(tmp_path / "lock", "a+")
    try:
        mc = FakeMsvcrt(fails=float("inf"))
        fc = FakeClock()
        with pytest.raises(PlanError) as ei:
            plangit._lock_nt(fh, 5, msvcrt=mc, clock=fc.clock, sleep=fc.sleep)
        assert fc.now >= 5
        assert str(tmp_path / "lock") in str(ei.value)
    finally:
        fh.close()


def test_timeout_closes_handle_and_releases_thread_lock(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    mc = FakeMsvcrt(fails=float("inf"))
    fc = FakeClock()
    # __enter__ reads time.monotonic / time.sleep when it is called, so patch the time module for this test only
    monkeypatch.setattr(plangit.time, "monotonic", fc.clock)
    monkeypatch.setattr(plangit.time, "sleep", fc.sleep)
    monkeypatch.setattr(plangit, "LOCK_WAIT", 5)
    monkeypatch.setitem(sys.modules, "msvcrt", mc)
    lk = plangit._RepoGitLock(repo)  # built before os.name changes: pathlib picks its flavour from os.name
    # os.name is "nt" only around __enter__ and restored before any assert: a failing assert made while it is patched
    # makes pytest build WindowsPath objects and abort the session with INTERNALERROR instead of a clean FAILED.
    err = None
    with mock.patch.object(plangit.os, "name", "nt"):
        try:
            lk.__enter__()
        except PlanError as e:
            err = e
    assert isinstance(err, PlanError), "__enter__ did not time out with PlanError"
    assert lk.fh is None
    assert mc.fds, "the nt branch never reached msvcrt.locking"
    with pytest.raises(OSError):
        os.fstat(mc.fds[0])  # the handle was closed
    assert lk.tlock.acquire(blocking=False), "thread lock was not released"
    lk.tlock.release()
