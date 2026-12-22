"""agent-bridge CLI: approve, status, ledger verify (spec 5.2, D-7, R2).

Runs as the human (uid 1000). Every plan-derived or file-derived string it prints
goes through ``safe`` first, so a plan cannot inject terminal control sequences or
forge a top-level line. Stdlib and flow_engine.agentbridge only (GAP-5).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

from flow_engine.agentbridge import APPROVER_UID, BRIDGE
from flow_engine.agentbridge import ledger as ledger_mod
from flow_engine.agentbridge.grants import TTL, GrantError, check_grant, write_grant
from flow_engine.agentbridge.planschema import (
    ID_RE,
    MAX_PLAN_BYTES,
    SHA_RE,
    Plan,
    PlanError,
    Policy,
    sha256_hex,
    validate_plan,
)
from flow_engine.agentbridge.tty import _read_tty, human_tty

if sys.platform == "win32":
    from flow_engine.agentbridge import _win32

SENSITIVE_DIRS = {".claude", ".githooks", "hooks"}
SENSITIVE_FILES = {"claude.md", ".mcp.json"}


def safe(s: str, multiline: bool = False) -> str:
    """Escape control, format, surrogate, private-use and unassigned chars (R2)."""
    out: List[str] = []
    for c in s:
        cat = unicodedata.category(c)
        if (c == "\n" and multiline) or not (cat[0] == "C" or cat in ("Zl", "Zp")):
            out.append(c)
            continue
        n = ord(c)
        out.append(f"\\x{n:02x}" if n <= 0xFF else f"\\u{n:04x}" if n <= 0xFFFF else f"\\U{n:08x}")
    return "".join(out)


def render_summary(plan: Plan) -> str:
    L = ["SECRETS"]
    for s in plan.steps:
        L.append(f"  {safe(s.id)}: {', '.join(map(safe, s.secrets))}" if s.secrets else "  (none)")
    L += [
        f"plan_id: {safe(plan.plan_id)}",
        f"title: {safe(plan.title)}",
        f"repo: {safe(plan.repo)}",
        f"base_commit: {safe(plan.base_commit)}",
        f"sha256: {plan.sha256}",
        f"token_cap: {sum(s.token_budget for s in plan.steps)}",
    ]
    for s in plan.steps:
        L += [
            f"STEP {safe(s.id)}",
            f"  model: {safe(s.model)}",
            f"  token_budget: {s.token_budget}",
            f"  wall_time: {s.wall_time}",
            f"  max_children: {s.max_children}",
            f"  depends_on: {', '.join(map(safe, s.depends_on)) or '(none)'}",
            f"  target_branch: {safe(s.target_branch)}",
        ]
        L += [f"  input: {safe(p)} {safe(h)}" for p, h in s.inputs]
    L.append("BRIEFS")
    for s in plan.steps:
        L.append(f"BRIEF {safe(s.id)}")
        L += [f"  | {safe(x)}" for x in s.brief.split("\n")]
    return "\n".join(L)


def _read_plan(bridge: Path, sha: str) -> bytes:
    """Read plans/<sha> without following links or blocking; OSError on any problem."""
    if sys.platform == "win32":
        with _win32.pinned_dir(bridge / "plans") as real:
            return _win32.read_file(bridge / "plans" / sha, MAX_PLAN_BYTES + 1, real)
    dfd = os.open(bridge / "plans", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return os.read(fd, MAX_PLAN_BYTES + 1)
    finally:
        os.close(fd)


def approve(
    sha: str,
    *,
    bridge: Path,
    now: float,
    confirm: Callable[[str], str] = _read_tty,
    show: Callable[[str], None],
    policy: Policy = Policy(),
    tty_ok: Callable[[], bool] = human_tty,
) -> int:
    if sys.platform == "win32":
        show("UNSUPPORTED_ON_WINDOWS: approve is unsupported on Windows; run it on Linux")
        return 2
    if not tty_ok():
        show("NOT_HUMAN: approve needs a human terminal")
        return 2
    if not SHA_RE.fullmatch(sha):
        show("BAD_SHA")
        return 1
    try:
        raw = _read_plan(bridge, sha)
    except OSError:
        show("PLAN_UNREADABLE")
        return 1
    if sha256_hex(raw) != sha:
        show("REFUSED_HASH_MISMATCH")
        return 1
    try:
        plan = validate_plan(raw, policy)
    except PlanError as e:
        show(safe(f"{e.code}: {e.detail}"))
        return 1
    show(render_summary(plan))
    answer = confirm(f"Type the first 12 hex of the sha to grant {sha}: ")
    if answer.strip() != sha[:12]:
        show("NOT_CONFIRMED")
        return 1
    try:
        write_grant(sha, bridge / "grants", now, tty_ok=tty_ok)
    except GrantError as e:
        show(e.code)
        return 1
    except OSError as e:
        show(safe(f"GRANT_WRITE_FAILED: {type(e).__name__}"))
        return 1
    show(f"GRANTED {sha} expires_at {now + TTL}")
    return 0


def _plan_names(plans: Path) -> List[str]:
    if sys.platform == "win32":
        with _win32.pinned_dir(plans):
            return sorted(os.listdir(plans))
    dfd = os.open(plans, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return sorted(os.listdir(dfd))
    finally:
        os.close(dfd)


def status(
    bridge: Path, now: float, policy: Policy = Policy(), expect_uid: int = APPROVER_UID
) -> str:
    try:
        names = _plan_names(bridge / "plans")
    except OSError:
        return "NO_PLANS_DIR"
    L: List[str] = []
    for name in names:
        if not SHA_RE.fullmatch(name):
            L.append(f"IGNORED {safe(name)}")
            continue
        try:
            raw = _read_plan(bridge, name)
        except OSError:
            L.append(f"{name} PLAN_UNREADABLE")
            continue
        if sha256_hex(raw) != name:
            L.append(f"{name} REFUSED_HASH_MISMATCH")
            continue
        try:
            plan = validate_plan(raw, policy)
        except PlanError as e:
            L.append(safe(f"{name} {e.code}"))
            continue
        try:
            g = check_grant(name, bridge / "grants", now, expect_uid)
            state = f"GRANTED until {g.expires_at}"
        except GrantError as e:
            state = e.code
        L.append(f"{name} {state} {safe(plan.plan_id)} {safe(plan.title)}")
    L += _refusals(bridge)
    return "\n".join(L)


REFUSALS_TAIL = 20
REFUSALS_CAP = 256 * 1024


def _refusal_row(line: bytes) -> str:
    try:
        o = json.loads(line.decode("utf-8"))
        ts, sha, code = o["ts"], o["sha"], o["code"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return "BAD_LINE"
    if (
        type(ts) not in (int, float)
        or not math.isfinite(ts)
        or not isinstance(sha, str)
        or not isinstance(code, str)
    ):
        return "BAD_LINE"
    return safe(f"{ts} {sha} {code}")


def _refusals_tail(path: Path) -> Tuple[int, bytes]:
    if sys.platform == "win32":
        with _win32.pinned_dir(path.parent) as real:
            return _win32.read_tail(path, REFUSALS_CAP, real)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        off = max(0, st.st_size - REFUSALS_CAP)
        return off, os.pread(fd, REFUSALS_CAP, off)
    finally:
        os.close(fd)


def _refusals(bridge: Path) -> List[str]:
    """Header plus the last 20 lines of reports/refusals.jsonl (flowexec-written); [] if none."""
    try:
        off, data = _refusals_tail(bridge / "reports" / "refusals.jsonl")
    except OSError:
        return []
    lines = data.split(b"\n")
    if off:
        lines = lines[1:]  # the first line of a tail read is cut
    rows = [_refusal_row(x) for x in lines if x][-REFUSALS_TAIL:]
    return ["REFUSALS", *rows] if rows else []


def sensitive_paths(paths: Iterable[str]) -> List[str]:
    """Paths a reviewer must look at: hook, CLAUDE.md and MCP config files (D-7)."""
    out = []
    for p in paths:
        parts = [x.casefold() for x in p.split("/")]
        if any(x in SENSITIVE_DIRS or x in SENSITIVE_FILES for x in parts):
            out.append(p)
    return out


def _ledger_verify(bridge: Path, plan_id: str) -> int:
    if not ID_RE.fullmatch(plan_id):
        print("BAD_ID")
        return 1
    if sys.platform == "win32":
        print(
            "WARNING: file permissions are not enforced on Windows (ACLs unchecked)",
            file=sys.stderr,
        )
    path = bridge / "reports" / plan_id / "ledger.jsonl"
    try:
        first = path.read_bytes().split(b"\n", 1)[0]
        anchor = json.loads(first.decode("utf-8")).get("prev_sha256")
        if not isinstance(anchor, str) or not SHA_RE.fullmatch(anchor):
            raise ValueError
    except OSError:
        print("LEDGER_MISSING")
        return 1
    except (ValueError, AttributeError):
        print("LEDGER_CORRUPT: no valid anchor on line 1")
        return 1
    try:
        n = ledger_mod.verify(path, anchor)
    except ledger_mod.LedgerError as e:
        print(safe(str(e)))
        return 1
    except OSError:
        print("LEDGER_MISSING")
        return 1
    print(f"OK {n}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="agent-bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("approve").add_argument("sha")
    sub.add_parser("status")
    lv = sub.add_parser("ledger").add_subparsers(dest="sub", required=True)
    lv.add_parser("verify").add_argument("plan_id")
    a = ap.parse_args(argv)
    if a.cmd == "approve":
        return approve(a.sha, bridge=BRIDGE, now=time.time(), show=print)
    if a.cmd == "status":
        print(status(BRIDGE, time.time()))
        return 0
    return _ledger_verify(BRIDGE, a.plan_id)


if __name__ == "__main__":
    raise SystemExit(main())
