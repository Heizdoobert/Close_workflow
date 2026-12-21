"""Host-side git for the flowexec runner (B2-T7; H-1, E-71, G14, M-4).

Staging repos and worker workspaces are untrusted input: every git call goes
through ``_git`` (hooks off, fsmonitor off, submodules ignored, one exact
``safe.directory`` per repo touched, scrubbed environment). Stdlib only.
"""

from __future__ import annotations

import io
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import IO, Callable, List, Mapping, Optional, Sequence, Set, Tuple

from flow_engine.agentbridge import REPOS_LIST
from flow_engine.flowexec.secretscan import SecretHit, scan_stream

ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
REPO_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
HOST_GIT: Tuple[str, ...] = (
    "git",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "diff.ignoreSubmodules=all",
    "-c", "submodule.recurse=false",
)  # fmt: skip


def _env() -> "dict[str, str]":
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def _argv(args: Sequence[str], repos: Sequence[Path]) -> List[str]:
    """Hardened git argv. ``repos``: every repo the call reads or writes (exact safe.directory)."""
    safe: List[str] = []
    for r in repos:
        safe += ["-c", "safe.directory=" + os.path.realpath(r)]
    return [*HOST_GIT, *safe, *args]


def _git(
    args: Sequence[str],
    repos: Sequence[Path],
    cwd: Optional[Path] = None,
    check: bool = True,
) -> "subprocess.CompletedProcess[str]":
    """The git runner. ``repos``: every repo this call reads or writes."""
    return subprocess.run(
        _argv(args, repos),
        cwd=None if cwd is None else str(cwd),
        env=_env(),
        check=check,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _upload_pack(staging: Path) -> str:
    """--upload-pack value: the child is a fresh git, it needs its own safe.directory."""
    return "--upload-pack=git -c core.hooksPath=/dev/null -c safe.directory=%s upload-pack" % shlex.quote(
        os.path.realpath(staging)
    )


def _clone(staging: Path, dest: Path) -> None:
    _git(
        ["clone", "--no-checkout", "--no-hardlinks", "--template=", _upload_pack(staging), "--",
         str(staging), str(dest)],
        [staging, dest],
    )  # fmt: skip


def clone_workspace(staging: Path, base: str, dest: Path) -> None:
    if not SHA_RE.fullmatch(base):
        raise ValueError("bad_sha")
    _clone(staging, dest)  # never reads the staging HEAD: it names an absent ref
    _git(["checkout", "-q", "--detach", base], [dest], cwd=dest)


def _reject_nested_git(workspace: Path) -> None:
    for top, dirs, files in os.walk(workspace, followlinks=False):
        if Path(top) == workspace:
            if ".git" in dirs:
                dirs.remove(".git")  # the workspace's own repo
        elif ".git" in dirs or ".git" in files:
            raise ValueError("nested_git")


def _cat_file(workspace: Path) -> "subprocess.Popen[bytes]":
    return subprocess.Popen(
        _argv(["cat-file", "--batch"], [workspace]),
        cwd=str(workspace), env=_env(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )  # fmt: skip


def _bounded(f: IO[bytes], size: int) -> Callable[[int], bytes]:
    left = [size]

    def read(n: int) -> bytes:
        if left[0] <= 0:
            return b""
        data = f.read(min(n, left[0]))
        if not data:
            raise OSError("short read from cat-file")
        left[0] -= len(data)
        return data

    return read


def scan_push(workspace: Path, base: str, head: str, secrets: Mapping[str, bytes]) -> None:
    """Raise ``SecretHit`` (names only) if any object in ``base..head`` holds a secret value.

    Scans the path names and the raw content of every object in ``base..HEAD`` (blobs,
    trees, commits, so intermediate commits and commit messages too; ``head`` is the commit id to be pushed), one at a time in
    ``SCAN_CHUNK`` pieces. Any git error or short read raises OSError/CalledProcessError.
    """
    if not SHA_RE.fullmatch(base) or not SHA_RE.fullmatch(head):
        raise ValueError("bad_sha")
    listing = subprocess.run(
        _argv(["rev-list", "--objects", base + ".." + head], [workspace]),
        cwd=str(workspace), env=_env(), check=True,
        capture_output=True, stdin=subprocess.DEVNULL,
    ).stdout  # fmt: skip
    hits: Set[str] = set()
    oids: List[bytes] = []
    for row in listing.split(b"\n"):
        oid, _, path = row.partition(b" ")
        if not oid:
            continue
        if not re.fullmatch(rb"[0-9a-f]{40,64}", oid):
            raise OSError("unexpected rev-list output")
        oids.append(oid)
        hits |= scan_stream(io.BytesIO(path).read, secrets)
    proc = _cat_file(workspace)
    try:
        assert proc.stdin is not None and proc.stdout is not None
        for oid in oids:
            proc.stdin.write(oid + b"\n")
            proc.stdin.flush()
            hdr = proc.stdout.readline().split()
            if len(hdr) != 3 or hdr[0] != oid:
                raise OSError("cat-file: no such object")
            hits |= scan_stream(_bounded(proc.stdout, int(hdr[2])), secrets)
            if proc.stdout.read(1) != b"\n":
                raise OSError("cat-file: bad framing")
        proc.stdin.close()
        if proc.wait() != 0:
            raise OSError("cat-file failed")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        for f in (proc.stdin, proc.stdout):
            if f is not None:
                f.close()
    if hits:
        raise SecretHit(sorted(hits))


def push_branch(
    workspace: Path,
    staging: Path,
    plan_id: str,
    step_id: str,
    message: str,
    *,
    base: str,
    secrets: Mapping[str, bytes],
) -> Optional[str]:
    if not ID_RE.fullmatch(plan_id) or not ID_RE.fullmatch(step_id):
        raise ValueError("bad_id")
    _reject_nested_git(workspace)
    ws = [workspace]
    _git(["add", "-A"], ws, cwd=workspace)
    for row in _git(["ls-files", "-s"], ws, cwd=workspace).stdout.splitlines():
        if row.startswith("160000 "):
            raise ValueError("nested_git")
    if (
        _git(["diff", "--cached", "--quiet"], ws, cwd=workspace, check=False).returncode
        == 0
    ):
        return None
    _git(
        ["-c", "user.name=flowexec", "-c", "user.email=flowexec@localhost",
         "commit", "-q", "--no-verify", "-m", message],
        ws, cwd=workspace,
    )  # fmt: skip
    sha = _git(["rev-parse", "HEAD"], ws, cwd=workspace).stdout.strip()
    scan_push(workspace, base, sha, secrets)  # a hit or a git error raises: nothing is pushed
    # the receive-pack child is a fresh git: it needs its own safe.directory (root-owned staging)
    rp = "git -c core.hooksPath=/dev/null -c safe.directory=%s receive-pack" % shlex.quote(
        os.path.realpath(staging)
    )
    _git(
        ["push", "--no-verify", "--receive-pack=" + rp,
         str(staging), "%s:refs/heads/agent/%s/%s" % (sha, plan_id, step_id)],
        [workspace, staging], cwd=workspace,
    )  # fmt: skip
    return sha


def refresh_checkout(staging: Path, checkout: Path) -> bool:
    has_main = _git(
        ["rev-parse", "--verify", "-q", "refs/heads/main"], [staging], cwd=staging,
        check=False,
    )  # fmt: skip
    if has_main.returncode != 0:
        return False
    if not (checkout / ".git").exists():
        _clone(staging, checkout)
    both = [staging, checkout]
    _git(
        ["fetch", "-q", "--no-tags", _upload_pack(staging), str(staging), "refs/heads/main"],
        both,
        cwd=checkout,
    )
    _git(
        ["checkout", "-q", "--detach", "--force", "FETCH_HEAD"],
        [checkout],
        cwd=checkout,
    )
    return True


def refresh_all(bridge: Path, repos_list: Path = REPOS_LIST) -> List[str]:
    try:
        lines = repos_list.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    done: List[str] = []
    for raw in lines:
        name = raw.strip()
        if not name or name.startswith("#") or not REPO_RE.fullmatch(name):
            continue
        staging = bridge / "staging" / (name + ".git")
        if staging.is_dir() and refresh_checkout(staging, bridge / "checkouts" / name):
            done.append(name)
    return done
