"""Git plumbing and the repo-scoped cross-process lock (audit R2: split out of plan.py).

Leaf module: stdlib + flow_engine.planbase.PlanError. plan.py re-exports these names, so
plan.git / plan._atomic / plan.IDENT / plan.JUNK / plan.unsafe_path_reason keep resolving
exactly as before.
"""

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Literal

from flow_engine.planbase import PlanError

IDENT = ["-c", "user.name=flow-engine", "-c", "user.email=flow@localhost"]


JUNK = [":(glob)**/__pycache__/**", ":(glob)**/*.pyc", ":(glob).pytest_cache/**"]  # build junk a repo without a .gitignore would otherwise commit


WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


WIN_BAD_CHARS = re.compile(r'[<>:"|?*]')


GIT_TIMEOUT = 60  # s: a hung git must not hang a plan (same bound as planbase.toplevel)
LONG_GIT_TIMEOUT = 600  # s: worktree add / merge on a big checkout; still bounded


def git(cwd: "str | os.PathLike[str]", *a: str, check: bool = True, timeout: float = GIT_TIMEOUT) -> "subprocess.CompletedProcess[str]":
    try:
        p = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:  # PlanError for both check modes: a timeout is never a plain returncode
        raise PlanError(f"git {' '.join(a[:3])}: timed out after {timeout:g}s")
    except OSError as e:  # git missing or cwd gone: same PlanError contract as a failed command
        raise PlanError(f"git {' '.join(a[:3])}: {e}")
    if check and p.returncode:
        raise PlanError(f"git {' '.join(a[:3])}: {(p.stderr or p.stdout).strip()[:300]}")
    return p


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
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)  # LK_LOCK blocks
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
