"""Git plumbing and the repo-scoped cross-process lock (audit R2: split out of plan.py).

Leaf module: stdlib + flow_engine.planbase.PlanError. plan.py re-exports these names, so
plan.git / plan._atomic / plan.IDENT / plan.JUNK / plan.unsafe_path_reason keep resolving
exactly as before.
"""

import hashlib
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Literal

from flow_engine.planbase import PlanError

IDENT = ["-c", "user.name=flow-engine", "-c", "user.email=flow@localhost"]


JUNK = [":(glob)**/__pycache__/**", ":(glob)**/*.pyc", ":(glob).pytest_cache/**"]  # build junk a repo without a .gitignore would otherwise commit


WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


WIN_BAD_CHARS = re.compile(r'[<>:"|?*]')


GIT_TIMEOUT = 60  # s: a hung git must not hang a plan (same bound as planbase.toplevel)
LONG_GIT_TIMEOUT = 600  # s: worktree add / merge / commit (runs hooks) / add on a big checkout; still bounded


class GitTimeout(PlanError):
    """git ran past its timeout and its process group was killed (a PlanError, so every caller that catches PlanError still does)."""


def _own_group() -> dict:
    """Popen kwargs that give git its own process group, so a timeout can kill the hooks it started too."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


KILL_DRAIN = 5  # s: how long a killed git's pipes may take to reach EOF before the runner stops waiting for them


def _kill_tree(p: "subprocess.Popen[str]") -> None:
    """SIGKILL git and every process in its group (pre-commit hooks and their children), then reap it.
    Local copy on purpose: plangit is a leaf module and must not import agents.kill_group.

    Never blocks on the pipes: on Windows communicate() reads them in threads, and a file close() waits for a thread that is
    still inside read(). A grandchild that outlives the kill (taskkill /T can miss one) keeps the pipe open, so a close here
    would hang the runner until that grandchild exits. Every wait below is bounded instead, and the pipes are left to the GC."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=KILL_DRAIN * 6)
        except (OSError, subprocess.SubprocessError):
            pass  # taskkill missing or itself stuck: p.kill() below still kills git
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # session leader: its pid is the group id
        except OSError:
            pass  # group already gone
    p.kill()
    try:
        p.wait(timeout=KILL_DRAIN * 2)
    except subprocess.TimeoutExpired:
        return  # git did not die: nothing more this function can do without blocking
    try:
        p.communicate(timeout=KILL_DRAIN)  # drain what is left, bounded; reuses the reader threads of an earlier communicate()
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass  # a pipe is still held by a surviving grandchild: left open, its reader thread ends at EOF


def git(cwd: "str | os.PathLike[str]", *a: str, check: bool = True, timeout: float = GIT_TIMEOUT) -> "subprocess.CompletedProcess[str]":
    """Run git. A timeout is a PlanError in both check modes; the whole process group is killed, not only git.
    Same result as subprocess.run(capture_output=True, text=True): the group is started with start_new_session on POSIX."""
    try:
        p = subprocess.Popen(["git", *a], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **_own_group())
    except OSError as e:  # git missing or cwd gone: same PlanError contract as a failed command
        raise PlanError(f"git {' '.join(a[:3])}: {e}")
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:  # PlanError for both check modes: a timeout is never a plain returncode
        _kill_tree(p)
        raise GitTimeout(f"git {' '.join(a[:3])}: timed out after {timeout:g}s")
    except BaseException:  # Ctrl-C in the runner: the group is ours, so it must not outlive the runner's error
        _kill_tree(p)
        raise
    res = subprocess.CompletedProcess(["git", *a], p.returncode, out, err)
    if check and res.returncode:
        raise PlanError(f"git {' '.join(a[:3])}: {(res.stderr or res.stdout).strip()[:300]}")
    return res


def _atomic(path: "str | os.PathLike[str]", data: str) -> None:
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def unsafe_path_reason(f: str) -> "str | None":
    """Why a step file path is unsafe, or None. Checks escape (absolute, '..') and Windows-unsafe names, since a plan made on Linux may be merged on Windows."""
    if not f.strip():
        return "empty path"
    if Path(f).is_absolute() or f.startswith(("/", "\\")):
        return "absolute path"
    parts = [p for p in re.split(r"[\\/]+", f) if p not in ("", ".")]
    if ".." in parts:
        return "escapes the worktree"
    for p in parts:
        if WIN_BAD_CHARS.search(p):
            return f"Windows-invalid character in {p!r}"
        if p.endswith((".", " ")):
            return f"Windows-invalid name {p!r} (ends with dot or space)"
        if p.split(".", 1)[0].upper() in WIN_RESERVED:
            return f"Windows reserved device name {p!r}"
    return None


def escaping_paths(wt: "str | os.PathLike[str]", rels: Iterable[str]) -> list[str]:
    """Paths whose real location (symlinks followed) is outside the worktree wt."""
    root = os.path.realpath(wt)
    bad = []
    for r in rels:
        real = os.path.realpath(os.path.join(wt, r))
        if real != root and not real.startswith(root + os.sep):
            bad.append(r)
    return bad


# How long a Windows runner waits for the repo lock. A holder runs several bounded git calls under it
# (plan.py: rev-parse 60 s + cleanup remove 600 s + branch -D 60 s + worktree add 600 s, about 1320 s worst case),
# so a waiter must outlast two long git calls and two short ones plus margin.
LOCK_WAIT = 2 * LONG_GIT_TIMEOUT + 2 * GIT_TIMEOUT + 60


def _lock_nt(fh: IO[str], wait_s: float, *, msvcrt, clock=time.monotonic, sleep=time.sleep) -> None:
    """Take byte 0 of fh with LK_NBLCK, polling every 0.05 s until wait_s seconds have passed, then raise PlanError.

    LK_LOCK is not used: it retries only ~10 times, 1 s apart, then raises OSError, which escaped run() as a
    non-PlanError. Any OSError counts as "busy" here, so a non-lock error (EBADF, disk) is retried until the deadline too.
    """
    fh.seek(0)
    deadline = clock() + wait_s
    while True:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as e:
            last = e
        if clock() >= deadline:
            raise PlanError(f"repo git lock {fh.name} still held after {wait_s:.0f} s: {last}")
        sleep(0.05)


_REPO_LOCKS: dict[str, "_RepoGitLock"] = {}
_REPO_LOCKS_GUARD = threading.Lock()


class _RepoGitLock:
    """A repo-scoped lock that also holds across processes.

    git takes repo-level locks itself, but every plan runner is a separate process (`run` spawns
    `python -m flow_engine run <pid>`), so the per-Context `Ctx.glock` cannot keep two runners apart:
    two concurrent `git worktree add` in one repo race on `.git/worktrees/<name>/locked` and one plan
    dies with "could not open ... for writing". The file lock lives in .git, so no untracked file
    shows up in the worktree.
    """

    def __init__(self, repo: "str | os.PathLike[str]") -> None:
        g = Path(repo) / ".git"
        self.path = (g / "flow-git-mutex") if g.is_dir() else (
            Path(tempfile.gettempdir()) / f"flow-git-{hashlib.sha1(str(Path(repo)).encode()).hexdigest()[:16]}")
        self.tlock = threading.Lock()  # threads of this process as well: flock is per open file description
        self.fh: "IO[str] | None" = None

    def __enter__(self) -> "_RepoGitLock":
        self.tlock.acquire()
        try:
            self.fh = open(self.path, "a+")
            if os.name == "nt":
                import msvcrt
                _lock_nt(self.fh, LOCK_WAIT, msvcrt=msvcrt, clock=time.monotonic, sleep=time.sleep)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        except BaseException:
            if self.fh:
                self.fh.close()
                self.fh = None
            self.tlock.release()
            raise
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        try:
            if self.fh:
                if os.name == "nt":
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                self.fh.close()
                self.fh = None
        finally:
            self.tlock.release()
        return False


def _git_repo_lock(repo: "str | os.PathLike[str]") -> "_RepoGitLock":
    """The one lock object for a repo, shared by every thread of this process."""
    key = str(Path(repo).resolve())
    with _REPO_LOCKS_GUARD:
        lk = _REPO_LOCKS.get(key)
        if lk is None:
            lk = _REPO_LOCKS[key] = _RepoGitLock(key)
        return lk
