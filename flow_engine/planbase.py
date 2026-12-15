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
        return subprocess.run(["git", "-C", path or ".", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    except OSError:
        return ""


def repo() -> str:
    """The project a plan targets: $FLOW_WORKDIR, else the git repo of the caller's cwd (never silently FLOW_SKILL itself)."""
    if os.environ.get("FLOW_WORKDIR"):
        return os.environ["FLOW_WORKDIR"]
    top = toplevel()
    if not top:
        raise PlanError("run inside the project's git repo (or set FLOW_WORKDIR)")
    return top
