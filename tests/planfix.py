"""Shared plan fixtures for the agentbridge plan tests (B2-T1)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from flow_engine.agentbridge.planschema import Policy

BRIEF = "JOB: write the report\nDELIVERABLE: report.md"


def base() -> Dict[str, Any]:
    return {
        "plan_version": 1,
        "plan_id": "demo",
        "title": "Demo plan",
        "repo": "Close_workflow",
        "base_commit": "a" * 40,
        "steps": [
            {
                "id": "s1",
                "brief": BRIEF,
                "model": "sonnet",
                "token_budget": 1000,
                "wall_time": 60,
                "max_children": 1,
                "depends_on": [],
                "secrets": [],
                "inputs": [],
                "target_branch": "agent/demo/s1",
            }
        ],
    }


def _set(obj: Any, dotted: str, value: object) -> None:
    *head, last = dotted.split(".")
    for k in head:
        obj = obj[int(k)] if isinstance(obj, list) else obj[k]
    if isinstance(obj, list):
        obj[int(last)] = value
    else:
        obj[last] = value


def mkplan(patch: Optional[Dict[str, object]] = None) -> bytes:
    """Valid one-step plan as JSON bytes; ``patch`` keys may be dotted ("steps.0.id")."""
    doc = copy.deepcopy(base())
    for k, v in (patch or {}).items():
        _set(doc, k, v)
    return json.dumps(doc).encode("utf-8")


def pol(
    t: Path, listed: Sequence[str] = ("Close_workflow",), secrets: bool = False
) -> Policy:
    d = t / "pol"
    d.mkdir(exist_ok=True)
    (d / "repos.list").write_text("".join(f"{r}\n" for r in listed))
    flag = d / "secrets.enabled"
    if secrets:
        flag.write_text("1\n")
        flag.chmod(0o644)
    return Policy(repos_list=d / "repos.list", secrets_flag=flag, owner_uid=os.getuid())
