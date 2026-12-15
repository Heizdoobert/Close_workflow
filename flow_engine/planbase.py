"""Shared plan primitives: the plan exception, the agent-reply JSON parser, and target-repo discovery.

Leaf module — it imports nothing from flow_engine (audit C3: these used to live in plan.py, and
interview's need for them closed the interview<->plan cycle). plan re-exports all three, so
plan.PlanError, plan.extract_json and plan.repo are unchanged public names (audit F8).
"""

import json
import os
import re
import subprocess
from typing import Any, Optional, cast


class PlanError(Exception):
    pass


def extract_json(text: str) -> dict[str, Any]:
    t = re.sub(r"^```[\w-]*\n|\n```\s*$", "", text.strip())
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise PlanError("reply contains no JSON object")
    try:
        return cast(dict[str, Any], json.loads(t[i:j + 1], strict=False))  # strict=False: models put raw newlines/tabs inside strings
    except (ValueError, RecursionError) as e:  # RecursionError: json.loads on very deep nesting
        raise PlanError(f"invalid JSON: {e}")


def toplevel(path: Optional[str] = None) -> str:
    """The work-tree root git reports for path (default: the cwd). "" when path is not inside a work tree: no repo, a .git dir,
    or a bare repo (it has no work tree to branch worktrees from)."""
    try:
        return subprocess.run(["git", "-C", path or ".", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def no_work_tree(path: str) -> str:
    """Why path is not a git work tree, for the PlanError text. Called after toplevel(path) came back empty."""
    if not os.path.exists(path):  # exists, not isdir: a gitfile or a regular file is not a "missing" path
        return f"{path} does not exist"
    real = os.path.realpath(path)  # a symlink to a .git dir names itself by its target
    if os.path.basename(real) == ".git":
        if os.path.isfile(real):  # gitfile of a linked worktree or submodule: points at a git dir, is not a work tree
            return f"{path} is a .git file, not a work tree: pass the directory that holds it"
        return f"{path} is a .git dir, not a work tree: pass the checkout that holds it"
    if not os.path.isdir(path):
        return f"{path} is a file, not a directory"
    try:
        bare = subprocess.run(["git", "-C", path, "rev-parse", "--is-bare-repository"], capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return f"git could not be run in {path}"
    if bare == "true":
        return f"{path} is a bare repo: a bare repo has no work tree"
    return f"{path} is not inside a git work tree"


def repo() -> str:
    """The project a plan targets: $FLOW_WORKDIR, else the git repo of the caller's cwd (never silently FLOW_SKILL itself)."""
    if os.environ.get("FLOW_WORKDIR"):
        return os.environ["FLOW_WORKDIR"]
    top = toplevel()
    if not top:
        raise PlanError("run inside the project's git repo (or set FLOW_WORKDIR)")
    return top
