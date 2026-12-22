"""Hash-chained, append-only plan ledger (spec 6.6, P19).

One JSON object per line. ``prev_sha256`` is the sha256 of the previous line's
bytes without its newline (line 1: the plan sha256). A correction is a new event
with ``supersedes``; lines are never edited. ``flock`` serialises appenders.

Known limit: a chain proves internal consistency, not completeness. Dropping the
tail lines (or the whole file), or editing the content of the LAST line (no later
line commits to it), is not detected here; the file permissions (only ``flowexec``
may write) are the control for that, or callers can anchor the head hash.
On Windows see ``_win32``: sidecar lock, and that permission control is NOT enforced.
``verify`` raises OSError (not LedgerError) for a missing file; the CLI must map it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

EVENT_TYPES = (
    "decision",
    "job_start",
    "job_done",
    "job_failed",
    "open",
    "close",
    "handover",
    "checkpoint",
    "quota",
)
TEXT_MAX = 200


class LedgerError(Exception):
    """The chain does not verify (or cannot be extended). ``seq`` = offending line."""

    code = "LEDGER_CORRUPT"

    def __init__(self, message: str, seq: int = 0) -> None:
        super().__init__(f"{self.code}: {message} (seq {seq})")
        self.seq = seq


def _dump(ev: Dict[str, Any]) -> bytes:
    # ensure_ascii=False: the line is UTF-8 on disk, and a human can read it.
    return json.dumps(
        ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _parse(line: bytes, seq: int) -> Dict[str, Any]:
    try:
        ev = json.loads(line.decode("utf-8"))
    except ValueError as e:  # UnicodeDecodeError is a ValueError
        raise LedgerError("unparsable line", seq) from e
    if not isinstance(ev, dict):
        raise LedgerError("line is not an object", seq)
    return ev


def _check_event(ev: Dict[str, Any], seq: int) -> None:
    """Schema check: B3 rebuilds job state from these lines."""
    sup = ev.get("supersedes")
    if (
        type(ev.get("seq")) is not int
        or ev["seq"] != seq
        or ev.get("type") not in EVENT_TYPES
        or not isinstance(ev.get("text"), str)
        or len(ev["text"].encode("utf-8")) > TEXT_MAX
        or (sup is not None and (type(sup) is not int or not 1 <= sup < seq))
    ):
        raise LedgerError("bad event fields", seq)


def _split(data: bytes) -> List[bytes]:
    """Lines without newlines; a final line lacking its newline is corruption."""
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise LedgerError("truncated last line", data.count(b"\n") + 1)
    return data[:-1].split(b"\n")


def verify(path: Path, plan_sha: str) -> int:
    """Return the event count, or raise LedgerError. A missing file is OSError."""
    prev = plan_sha
    lines = _split(path.read_bytes())
    for i, line in enumerate(lines, 1):
        ev = _parse(line, i)
        _check_event(ev, i)
        if ev.get("prev_sha256") != prev:
            raise LedgerError("prev_sha256 mismatch", i)
        prev = _sha(line)
    return len(lines)


def events(path: Path) -> List[Dict[str, Any]]:
    """Parsed events (no chain check; use verify). A missing file has none."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    return [_parse(x, i) for i, x in enumerate(_split(data), 1)]


if sys.platform == "win32":
    from flow_engine.agentbridge._win32 import locked_ledger
else:
    import fcntl

    @contextlib.contextmanager
    def locked_ledger(path: Path) -> Iterator[Tuple[int, bytes]]:
        """Yield (append fd, current bytes) while holding an exclusive flock."""
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            os.fchmod(fd, 0o644)  # not umask-dependent: the agent uid must read it
            fcntl.flock(fd, fcntl.LOCK_EX)  # released on close
            yield fd, os.pread(fd, os.fstat(fd).st_size, 0)
        finally:
            os.close(fd)


class Ledger:
    def __init__(self, path: Path, plan_sha: str) -> None:
        self.path = path
        self.plan_sha = plan_sha

    def append(
        self,
        type: str,
        *,
        job_id: Optional[str] = None,
        ref: Optional[Dict[str, str]] = None,
        text: str = "",
        supersedes: Optional[int] = None,
        ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        if type not in EVENT_TYPES:
            raise ValueError(f"bad ledger event type: {type!r}")
        if ref is not None and not all(isinstance(v, str) for v in ref.values()):
            raise ValueError("ref values must be strings")
        if ts is not None and not math.isfinite(ts):
            raise ValueError("ts must be finite")
        if ref is not None and set(ref) != {"path", "sha256"}:
            raise ValueError("ref needs exactly path and sha256")
        # ponytail: reads the whole file per append (ledgers are small); seek to the last line if that stops holding.
        with locked_ledger(self.path) as (fd, data):
            lines = _split(data)
            prev = self.plan_sha
            seq = 1
            if lines:
                last = _parse(lines[-1], len(lines))
                _check_event(last, len(lines))
                prev, seq = _sha(lines[-1]), len(lines) + 1
            if supersedes is not None and not 1 <= supersedes < seq:
                raise ValueError(f"supersedes {supersedes} is not an earlier seq")
            ev: Dict[str, Any] = {
                "seq": seq,
                "ts": time.time() if ts is None else ts,
                "type": type,
                "text": text.encode("utf-8")[:TEXT_MAX].decode("utf-8", "ignore"),
                "prev_sha256": prev,
            }
            if job_id is not None:
                ev["job_id"] = job_id
            if ref is not None:
                ev["ref"] = dict(ref)
            if supersedes is not None:
                ev["supersedes"] = supersedes
            buf = _dump(ev) + b"\n"
            if os.write(fd, buf) != len(buf):
                raise OSError("short ledger write")
            os.fsync(fd)
            return ev
