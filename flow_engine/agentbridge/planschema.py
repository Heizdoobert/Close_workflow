"""Plan schema and validation (spec 5.1, P16, Q1).

Pure: validate_plan never opens, stats or builds a path from plan content; the only
filesystem reads are the two policy files (repos list, secrets flag). Imports only
the stdlib and flow_engine.agentbridge (GAP-5: the agent server ships alone).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from flow_engine.agentbridge import REPOS_LIST, SECRETS_FLAG

MAX_PLAN_BYTES = 262144
REPORTS = "/var/lib/agent-bridge/reports/"
MODELS = ("haiku", "sonnet", "opus")
TOP_KEYS = {"plan_version", "plan_id", "title", "repo", "base_commit", "steps"}
STEP_KEYS = {
    "id", "brief", "model", "token_budget", "wall_time", "max_children",
    "depends_on", "secrets", "inputs", "target_branch",
}  # fmt: skip
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
REPO_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SECRET_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SHA_RE = re.compile(r"[0-9a-f]{64}")


class PlanError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code, detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Step:
    id: str
    brief: str
    model: str
    token_budget: int
    wall_time: int
    max_children: int
    depends_on: Tuple[str, ...]
    secrets: Tuple[str, ...]
    inputs: Tuple[Tuple[str, str], ...]
    target_branch: str


@dataclass(frozen=True)
class Plan:
    plan_version: int
    plan_id: str
    title: str
    repo: str
    base_commit: str
    steps: Tuple[Step, ...]
    sha256: str


@dataclass(frozen=True)
class Policy:
    repos_list: Path = REPOS_LIST
    secrets_flag: Path = SECRETS_FLAG
    owner_uid: int = 0


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    d: Dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("duplicate key")
        d[k] = v
    return d


def _const(name: str) -> Any:
    raise ValueError(name)


def _parse(raw: bytes) -> Any:
    if len(raw) > MAX_PLAN_BYTES:
        raise PlanError("PLAN_TOO_LARGE")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PlanError("PLAN_UTF8") from None
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=_const)
    except (ValueError, RecursionError):
        raise PlanError("PLAN_JSON") from None


def _keys(o: Any, want: Set[str], what: str) -> Dict[str, Any]:
    if not isinstance(o, dict) or set(o) != want:
        raise PlanError("PLAN_SCHEMA", what)
    return o


def _str(o: Dict[str, Any], k: str) -> str:
    if not isinstance(o[k], str):
        raise PlanError("PLAN_SCHEMA", k)
    return str(o[k])


def _list(o: Dict[str, Any], k: str, unique: bool = False) -> List[Any]:
    v = o[k]
    if not isinstance(v, list):
        raise PlanError("PLAN_SCHEMA", k)
    if unique and len(set(map(str, v))) != len(v):
        raise PlanError("PLAN_SCHEMA", k)
    return v


def _strs(o: Dict[str, Any], k: str) -> Tuple[str, ...]:
    v = _list(o, k, unique=True)
    if not all(isinstance(x, str) for x in v):
        raise PlanError("PLAN_SCHEMA", k)
    return tuple(v)


def _repo_listed(repo: str, path: Path) -> bool:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return False
    return any(s == repo for s in (x.strip() for x in lines) if s and s[0] != "#")


def _brief_ok(brief: str) -> bool:
    lines = brief.splitlines()
    return (
        sum(x.startswith("JOB:") for x in lines) == 1
        and sum(x.startswith("DELIVERABLE:") for x in lines) == 1
    )


def _input(i: Any) -> Tuple[str, str]:
    o = _keys(i, {"path", "sha256"}, "input")
    p, h = _str(o, "path"), _str(o, "sha256")
    if (
        not p.startswith(REPORTS)
        or len(p) == len(REPORTS)
        or os.path.normpath(p) != p
        or any(ord(c) < 32 or ord(c) == 127 for c in p)
    ):
        raise PlanError("BAD_INPUT_PATH")
    if not SHA_RE.fullmatch(h):
        raise PlanError("BAD_SHA")
    return (p, h)


def _step(o: Any, plan_id: str) -> Step:
    o = _keys(o, STEP_KEYS, "step")
    sid, brief, model = _str(o, "id"), _str(o, "brief"), _str(o, "model")
    branch = _str(o, "target_branch")
    deps, secrets = _strs(o, "depends_on"), _strs(o, "secrets")
    raw_inputs = _list(o, "inputs")
    if not ID_RE.fullmatch(sid):
        raise PlanError("BAD_ID", "step id")
    if branch != f"agent/{plan_id}/{sid}":
        raise PlanError("BAD_BRANCH")
    if model not in MODELS:
        raise PlanError("BAD_MODEL")
    nums = [o[k] for k in ("token_budget", "wall_time", "max_children")]
    if not all(type(n) is int and n > 0 for n in nums):
        raise PlanError("BAD_BUDGET")
    if not _brief_ok(brief):
        raise PlanError("BAD_BRIEF")
    inputs = tuple(_input(i) for i in raw_inputs)
    for s in secrets:  # claude_token is refused before any other check
        if s.lower() == "claude_token" or not SECRET_RE.fullmatch(s):
            raise PlanError("BAD_SECRET_NAME")
    return Step(sid, brief, model, nums[0], nums[1], nums[2], deps, secrets, inputs, branch)


def _check_dag(steps: Tuple[Step, ...]) -> None:
    deps = {s.id: s.depends_on for s in steps}
    for k, d in deps.items():
        if k in d or any(x not in deps for x in d):
            raise PlanError("BAD_DAG")
    done: Set[str] = set()
    while len(done) < len(deps):  # Kahn: each pass settles every step whose deps are done
        ready = [k for k, d in deps.items() if k not in done and all(x in done for x in d)]
        if not ready:
            raise PlanError("BAD_DAG", "cycle")
        done.update(ready)


def _secrets_enabled(policy: Policy) -> bool:
    if sys.platform == "win32":
        return False  # st_uid is always 0 there, so the owner check would prove nothing
    try:
        st = os.lstat(policy.secrets_flag)
    except OSError:
        return False
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_uid == policy.owner_uid
        and st.st_mode & 0o022 == 0
    )


def validate_plan(raw: bytes, policy: Policy = Policy()) -> Plan:
    top = _keys(_parse(raw), TOP_KEYS, "top level")
    v = top["plan_version"]
    if type(v) is not int or v != 1:
        raise PlanError("PLAN_SCHEMA", "plan_version")
    plan_id, title = _str(top, "plan_id"), _str(top, "title")
    repo, commit = _str(top, "repo"), _str(top, "base_commit")
    raw_steps = _list(top, "steps")
    if not title or not raw_steps:
        raise PlanError("PLAN_SCHEMA", "title/steps")
    for s in raw_steps:  # shape before content, so a wrong type is PLAN_SCHEMA
        if not isinstance(_keys(s, STEP_KEYS, "step")["id"], str):
            raise PlanError("PLAN_SCHEMA", "id")
    if not ID_RE.fullmatch(plan_id) or len({s["id"] for s in raw_steps}) != len(raw_steps):
        raise PlanError("BAD_ID")
    if not REPO_RE.fullmatch(repo) or not _repo_listed(repo, policy.repos_list):
        raise PlanError("BAD_REPO")
    if not COMMIT_RE.fullmatch(commit):
        raise PlanError("BAD_SHA", "base_commit")
    steps = tuple(_step(s, plan_id) for s in raw_steps)
    _check_dag(steps)
    if any(s.secrets for s in steps) and not _secrets_enabled(policy):
        raise PlanError("SECRETS_DISABLED")
    return Plan(1, plan_id, title, repo, commit, steps, sha256_hex(raw))
