"""B2-T6: step budgets, 150k context cut, script handover (C3), quota detection.

Pure logic: this module returns values and sets no job state. The runner (B2-T5)
maps them to states (GAP-16): ``exceeded()`` -> FAILED_BUDGET (dependants NOT_RUN),
``resolve_handover() is None`` -> FAILED_CONTEXT, stale -> STALE, kill, resume.

Input shapes are the measured ones in S-3 (stream usage) and S-4 (quota markers).
``now`` arguments are caller-supplied clocks; nothing here reads the time.
Python 3.9 compatible.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CTX_FLAG = 150_000
CTX_KILL = 165_000
QUOTA_DEFAULT_WAIT = 900.0
STALE_AFTER = 600.0
QUOTA_MAX_WAIT = 8 * 86400.0  # a reset further out is a unit mistake: cap it
MAX_CTL_FILE = 1024 * 1024  # E-79: 1 MiB cap on files read from the worker-writable /ctl
FLAG_NAME = "handover_only"

_CTX_KEYS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def _count(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def context_tokens(u: Mapping[str, int]) -> int:
    """Context size of one message: input + cache_creation + cache_read + output (spec 6.5, S-3)."""
    return sum(_count(u.get(k)) for k in _CTX_KEYS)


def _read_ctl_file(path: Path) -> Optional[str]:
    """Text of a regular, non-empty file of at most 1 MiB, never following a symlink (E-79).

    The parent is opened with O_DIRECTORY|O_NOFOLLOW and the file relative to it with
    O_NOFOLLOW; O_NONBLOCK keeps a planted FIFO from blocking. Any OSError means missing.
    """
    dfd = fd = -1
    try:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_size > MAX_CTL_FILE:
            return None
        data = b""
        while len(data) <= MAX_CTL_FILE:
            chunk = os.read(fd, MAX_CTL_FILE + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError:
        return None
    finally:
        for f in (fd, dfd):
            if f >= 0:
                os.close(f)
    if len(data) > MAX_CTL_FILE:
        return None
    text = data.decode("utf-8", "replace")
    return text if text.strip() else None


class WorkerMonitor:
    """Reads a worker's stream-json lines; flags at ``flag_at`` and kills at ``kill_at`` (P18).

    ``on_line`` returns the state after the line: "ok", "flagged" or "kill"; the state
    never goes back. Tokens are counted once per ``message.id`` (latest snapshot wins,
    S-3: one API message is several assistant lines and stream output_tokens are partial;
    a repeat never lowers the count, so ``charged`` only grows).

    A single message that jumps from below ``flag_at`` to ``kill_at`` kills without a flag.
    A flag that already exists counts as raised: the runner must remove it before a
    continuation worker reuses the flag directory.
    """

    def __init__(
        self,
        flag_dir: Path,
        handover: Path,
        flag_at: int = CTX_FLAG,
        kill_at: int = CTX_KILL,
        grace: bool = True,
    ) -> None:
        self._flag_dir = flag_dir
        self._handover = handover
        self._flag_at = flag_at
        self._kill_at = kill_at
        self._grace = grace
        self._seen: Dict[str, int] = {}
        self._charged = 0
        self._anon = 0
        self._state = "ok"

    @property
    def charged(self) -> int:
        return self._charged

    def _ingest(self, line: str) -> Optional[int]:
        if '"usage"' not in line:
            return None
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(obj, dict) or obj.get("type") != "assistant":
            return None
        msg = obj.get("message")
        usage = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(msg, dict) or not isinstance(usage, dict):
            return None
        mid = msg.get("id")
        if isinstance(mid, str) and mid:
            key = mid
        else:  # cannot de-duplicate: count it rather than miss it
            self._anon += 1
            key = "\0anon%d" % self._anon
        # counts of one message only grow (S-3); max keeps `charged` monotonic (charge() rejects negatives)
        tokens = max(context_tokens(usage), self._seen.get(key, 0))
        self._charged += tokens - self._seen.get(key, 0)
        self._seen[key] = tokens
        return tokens

    def _raise_flag(self) -> bool:
        try:
            fd = os.open(
                self._flag_dir / FLAG_NAME,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
            )
        except FileExistsError:
            return True
        except OSError:
            return False
        os.close(fd)
        return True

    def on_line(self, line: str) -> str:
        ctx = self._ingest(line)
        if ctx is None or self._state == "kill":
            return self._state
        if ctx >= self._kill_at or (not self._grace and ctx >= self._flag_at):
            self._state = "kill"
        elif ctx >= self._flag_at and self._state == "ok":
            # fail closed: without the flag the hook cannot restrict the worker
            self._state = "flagged" if self._raise_flag() else "kill"
        return self._state

    def handover_ready(self) -> bool:
        return _read_ctl_file(self._handover) is not None


def _pos_int(name: str, v: object) -> int:
    if type(v) is not int or v <= 0:
        raise ValueError("%s must be a positive int" % name)
    return v


class StepBudget:
    """Token, wall-time (seconds, quota/pause time excluded) and child budget of one step.

    ``add_child`` is an addition to the plan interface: ``exceeded`` reports "children"
    and needs a counter. Precedence when several are exceeded: tokens, wall, children.
    """

    def __init__(self, token_budget: int, wall_time: int, max_children: int, now: float) -> None:
        self._tokens_max = _pos_int("token_budget", token_budget)
        self._wall = _pos_int("wall_time", wall_time)
        self._children_max = _pos_int("max_children", max_children)
        self._start = now
        self._paused_total = 0.0
        self._paused_at: Optional[float] = None
        self._tokens = 0
        self._children = 0

    def charge(self, n: int) -> None:
        if type(n) is not int or n < 0:
            raise ValueError("charge must be a non-negative int")
        self._tokens += n

    def add_child(self) -> None:
        self._children += 1

    def pause(self, now: float) -> None:
        if self._paused_at is None:
            self._paused_at = now

    def resume(self, now: float) -> None:
        if self._paused_at is not None:
            self._paused_total += max(0.0, now - self._paused_at)
            self._paused_at = None

    def exceeded(self, now: float) -> Optional[str]:
        if self._tokens > self._tokens_max:
            return "tokens"
        clock = now if self._paused_at is None else self._paused_at  # frozen while paused
        if clock - self._start - self._paused_total > self._wall:
            return "wall"
        if self._children > self._children_max:
            return "children"
        return None


class StaleWatch:
    """A worker silent for ``timeout`` seconds outside a quota wait is stale (D-Q10)."""

    def __init__(self, now: float, timeout: float = STALE_AFTER) -> None:
        self._last = now
        self._timeout = timeout

    def touch(self, now: float) -> None:
        self._last = now

    def stale(self, now: float, quota_wait: bool = False) -> bool:
        return not quota_wait and now - self._last >= self._timeout


def _fence(body: str) -> str:
    n = max([len(m) for m in re.findall(r"`+", body)] + [2]) + 1
    f = "`" * n
    return "%s\n%s\n%s" % (f, body.strip("\n"), f)


def resolve_handover(ctl: Path, brief: str) -> Optional[Tuple[str, bool]]:
    """Continuation brief: worker handover.md, else C3 script handover, else None (FAILED_CONTEXT).

    Returns ``(text, generated)``. When ``generated`` is False the text is the worker's
    handover.md verbatim, without the brief: the caller adds the original brief (spec 6.5).
    The script handover needs ``checkpoint.json``; the
    manifest only adds context. Files come from the worker-writable /ctl, so they are
    read without following symlinks (E-79) and included as fenced data.
    """
    text = _read_ctl_file(ctl / "handover.md")
    if text is not None:
        return text, False
    checkpoint = _read_ctl_file(ctl / "checkpoint.json")
    if checkpoint is None:
        return None
    manifest = _read_ctl_file(ctl / "manifest.json")
    parts = [
        "generated: script",
        "",
        "# Script handover (the worker wrote no handover.md; built from its last checkpoint)",
        "",
        "## Original brief",
        "",
        brief,
        "",
        "## Last checkpoint (checkpoint.json, worker-written data)",
        "",
        _fence(checkpoint),
    ]
    if manifest is not None:
        parts += ["", "## Manifest (manifest.json, worker-written data)", "", _fence(manifest)]
    return "\n".join(parts) + "\n", True


@dataclass(frozen=True)
class Quota:
    reset_at: Optional[float]  # epoch seconds, None = unknown


_RESET_KEYS = ("resets_at", "resetsAt", "weekly_resets_at")
_SOFT_STATUS = ("allowed", "allowed_warning")
_TEXT_HARD = re.compile(
    r"usage limit reached|429 too many requests|api error: 429|rate_limit_error",
    re.IGNORECASE,
)
_TEXT_RESET = re.compile(r"\|\s*(\d{9,13})\b")


def _epoch(v: object, now: float) -> Optional[float]:
    """Reset time as epoch seconds. The unit is unverified (S-4): accept seconds, ms, ISO, relative."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        s = v.strip()
        try:
            v = float(s)
        except ValueError:
            try:
                d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                return None
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            ts = d.timestamp()
            return ts if ts > 0 else None
    if not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    if f >= 1e11:  # epoch milliseconds
        return f / 1000.0
    if f >= 1e8:  # epoch seconds
        return f
    return now + f  # too small to be an epoch: seconds from now


def _scan(line: str, now: float) -> Tuple[bool, bool, Optional[float]]:
    """(hard, soft, reset) for one line. hard = a real limit; soft = a rate_limit_event with a missing or unknown status (counts on rc != 0).

    allowed / allowed_warning events, a bare reset field and non-429 api_error_status are not
    markers: they occur in normal traffic and must not turn a crash into a quota wait.
    Only the CLI's own top-level fields (and rate_limit_info) are read, never message
    content, so worker text or tool inputs cannot fake a quota wait. Limit: a worker running
    as the CLI's uid could still write a forged top-level line to the CLI's stdout; the runner
    must therefore cap total quota pause time per step (open risk, see B2-T6 evidence).
    """
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        m = _TEXT_RESET.search(line)
        hard = bool(_TEXT_HARD.search(line))
        return hard, False, (_epoch(m.group(1), now) if m and hard else None)
    hard = soft = False
    objs: List[Dict[str, Any]] = [obj]
    info = obj.get("rate_limit_info")
    if isinstance(info, dict):
        objs.append(info)
    if obj.get("type") == "rate_limit_event":
        status = (info if isinstance(info, dict) else obj).get("status")
        if isinstance(status, str) and status.lower() == "rejected":
            hard = True
        else:  # allowed*, unknown or missing: a routine status must not become a quota wait
            soft = not (isinstance(status, str) and status.lower() in _SOFT_STATUS)
    for o in objs:
        if o.get("at_limit") is True or o.get("api_error_status") in (429, "429"):
            hard = True
    err = obj.get("error")
    if isinstance(err, str) and "rate_limit" in err.lower():
        hard = True
    elif isinstance(err, dict) and err.get("type") == "rate_limit_error":
        hard = True
    res = obj.get("result")
    if obj.get("type") == "result" and obj.get("is_error") is True and isinstance(res, str):
        hard = hard or bool(_TEXT_HARD.search(res))
    if not (hard or soft):
        return False, False, None
    # the limit that was hit: resetsAt/resets_at; the weekly field only if it is the sole one
    prim: List[float] = []
    weekly: List[float] = []
    for o in objs:
        for k in _RESET_KEYS:
            r = _epoch(o[k], now) if o.get(k) is not None else None
            if r is not None:
                (weekly if k.startswith("weekly") else prim).append(r)
    resets = prim or weekly
    return hard, soft, max(resets) if resets else None


def detect_quota(lines: Sequence[str], rc: int, now: float) -> Optional[Quota]:
    """A Quota if the output shows a 429/quota stop, else None (S-4: no quota-specific exit code).

    A hard marker (rejected rate_limit_event, at_limit, api_error_status 429, rate_limit_error,
    "usage limit reached") is enough. A rate_limit_event with a missing or unknown status is soft and
    counts only when ``rc`` is non-zero. Allowed events and bare reset fields are ignored. The
    reset comes from the latest hard line, else the latest soft one.
    """
    hard_any = soft_any = False
    hard_reset = soft_reset = None
    for line in lines:
        hard, soft, reset = _scan(line, now)
        if hard:
            hard_any = True
            hard_reset = reset if reset is not None else hard_reset
        elif soft:
            soft_any = True
            soft_reset = reset if reset is not None else soft_reset
    if not (hard_any or (rc != 0 and soft_any)):
        return None
    return Quota(hard_reset if hard_reset is not None else soft_reset)


def quota_wait_until(q: Quota, now: float) -> float:
    """Epoch time to resume at. Unknown or already-past reset: ``now`` + 15 min (avoids a retry spin)."""
    if q.reset_at is None or q.reset_at <= now:
        return now + QUOTA_DEFAULT_WAIT
    return min(q.reset_at, now + QUOTA_MAX_WAIT)
