"""Host-side git for the flowexec runner (B2-T7; H-1, E-71, G14, M-4).

Staging repos and worker workspaces are untrusted input: every git call goes
through ``_git`` (hooks off, fsmonitor off, submodules ignored, one exact
``safe.directory`` per repo touched, scrubbed environment). Stdlib only.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from flow_engine.agentbridge import REPOS_LIST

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


def _git(
    args: Sequence[str],
    repos: Sequence[Path],
    cwd: Optional[Path] = None,
    check: bool = True,
) -> "subprocess.CompletedProcess[str]":
    """The only subprocess call. ``repos``: every repo this call reads or writes."""
    safe: List[str] = []
    for r in repos:
        safe += ["-c", "safe.directory=" + os.path.realpath(r)]
    return subprocess.run(
        [*HOST_GIT, *safe, *args],
        cwd=None if cwd is None else str(cwd),
        env=_env(),
        check=check,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _clone(staging: Path, dest: Path) -> None:
    _git(
        ["clone", "--no-checkout", "--no-hardlinks", "--template=", "--",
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


def push_branch(
    workspace: Path, staging: Path, plan_id: str, step_id: str, message: str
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
    _git(
        ["push", "--no-verify",
         "--receive-pack=git -c core.hooksPath=/dev/null receive-pack",
         str(staging), "HEAD:refs/heads/agent/%s/%s" % (plan_id, step_id)],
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
        ["fetch", "-q", "--no-tags", str(staging), "refs/heads/main"],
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
