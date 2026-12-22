"""B2-T5: child worker requests (spec 6.3, P20).

A top-level worker asks for a leaf child by writing ``/ctl/requests/<n>.json`` =
``{"brief": str, "tier": str}``. /ctl is worker-writable, so every read is
``O_NOFOLLOW``, size-capped and never trusted: an unusable request file comes back as an
empty request that ``accept_child`` refuses (so the runner removes it). Children have no
request channel (``ctl_dirs(1) == []``), so they cannot spawn. Python 3.9 compatible.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import List, Sequence

from flow_engine.agentbridge.planschema import Step, _brief_ok

TIERS = ("haiku", "sonnet")
_RANK = {"haiku": 0, "sonnet": 1, "opus": 2}
MAX_REQUEST = 64 * 1024
MAX_SCAN = 64  # ponytail: a spam dir costs at most this many opens per tick; lowest numbers first


class ChildRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ChildRequest:
    n: int
    brief: str
    tier: str


def ctl_dirs(depth: int) -> List[str]:
    return ["children", "requests"] if depth == 0 else []


def _load(dfd: int, n: int) -> ChildRequest:
    bad = ChildRequest(n, "", "")
    try:
        fd = os.open("%d.json" % n, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return bad
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return bad
        raw = os.read(fd, MAX_REQUEST + 1)
    except OSError:
        return bad
    finally:
        os.close(fd)
    if len(raw) > MAX_REQUEST:
        return bad
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return bad
    if (
        not isinstance(doc, dict)
        or set(doc) != {"brief", "tier"}
        or not isinstance(doc["brief"], str)
        or not isinstance(doc["tier"], str)
    ):
        return bad
    return ChildRequest(n, doc["brief"], doc["tier"])


def scan_requests(ctl: Path, depth: int) -> List[ChildRequest]:
    if depth > 0:
        return []
    try:
        dfd = os.open(ctl / "requests", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        nums = []
        for name in os.listdir(dfd):
            stem = name[:-5]
            # canonical numbers only: "01.json" would never be removed again
            if (
                name.endswith(".json")
                and stem.isascii()
                and stem.isdigit()
                and len(stem) < 10
                and str(int(stem)) == stem
            ):
                nums.append(int(stem))
        return [_load(dfd, n) for n in sorted(nums)[:MAX_SCAN]]
    finally:
        os.close(dfd)


def accept_child(req: ChildRequest, step: Step, used: int, remaining_tokens: int) -> None:
    if req.tier not in TIERS:
        raise ChildRefused("BAD_TIER")
    if _RANK[req.tier] > _RANK.get(step.model, -1):
        raise ChildRefused("TIER_ABOVE_STEP")
    if used >= step.max_children:
        raise ChildRefused("MAX_CHILDREN")
    if remaining_tokens <= 0:
        raise ChildRefused("NO_TOKENS")
    if not _brief_ok(req.brief):
        raise ChildRefused("BAD_BRIEF")


def remove_request(ctl: Path, n: int) -> None:
    try:
        dfd = os.open(ctl / "requests", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        os.unlink("%d.json" % n, dir_fd=dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def deliver_report(parent_ctl: Path, n: int, src: Path, names: Sequence[str]) -> None:
    """Copy the (already secret-scanned) report files of child ``n`` to ``parent_ctl/children/<n>/``.

    The parent is a worker that can plant links in its /ctl, so every step is relative to a
    directory fd opened with O_NOFOLLOW and the target dir is created here (never reused).
    """
    cfd = os.open(parent_ctl, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        kfd = os.open("children", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cfd)
        try:
            os.mkdir(str(n), 0o700, dir_fd=kfd)
            ofd = os.open(str(n), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=kfd)
            try:
                for name in names:
                    data = (src / name).read_bytes()
                    fd = os.open(
                        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=ofd
                    )
                    try:
                        while data:
                            data = data[os.write(fd, data) :]
                    finally:
                        os.close(fd)
            finally:
                os.close(ofd)
        finally:
            os.close(kfd)
    finally:
        os.close(cfd)
