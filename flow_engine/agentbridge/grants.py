"""Approval grants (spec 5.2, E-22, E-24).

``grants/`` is ``alexheiz:flowexec`` mode 750: flowexec reads it through the group,
``agent`` is not in it. ``check_grant`` trusts a file owned by uid 1000
(``APPROVER_UID``) that nobody else can write. ``write_grant`` checks the tty
itself (E-24), so no caller can skip it.

R-B2W (residual, part2): until H-17 (run at B3 entry) any uid-1000 model session can
write ``grants/<sha>`` itself; this check and ``human_tty()`` do not stop that.

Stdlib and flow_engine.agentbridge only (GAP-5).
"""

from __future__ import annotations

import json
import math
import os
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from flow_engine.agentbridge import APPROVER_UID
from flow_engine.agentbridge.planschema import SHA_RE, _pairs
from flow_engine.agentbridge.tty import human_tty

TTL = 86400
MAX_GRANT_BYTES = 4096
KEYS = {"sha256", "approver_uid", "issued_at", "expires_at"}


@dataclass(frozen=True)
class Grant:
    sha256: str
    approver_uid: int
    issued_at: float
    expires_at: float


class GrantError(Exception):
    def __init__(self, code: str, reason: str = "") -> None:
        super().__init__(code, reason)
        self.code = code
        self.reason = reason


def _need_posix() -> None:
    """Grants rest on uid and mode checks that Windows cannot express: fail closed."""
    if sys.platform == "win32":
        raise GrantError("UNSUPPORTED_ON_WINDOWS", "human-approval grants need Linux")


def _need_sha(sha: str) -> None:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ValueError("bad sha")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def write_grant(
    sha: str,
    grants_dir: Path,
    now: float,
    uid: Optional[int] = None,
    *,
    tty_ok: Callable[[], bool] = human_tty,
) -> Path:
    _need_posix()
    if not tty_ok():
        raise GrantError("NOT_HUMAN")
    _need_sha(sha)
    body = json.dumps(
        {
            "sha256": sha,
            "approver_uid": os.getuid() if uid is None else uid,
            "issued_at": now,
            "expires_at": now + TTL,
        },
        allow_nan=False,
    ).encode("utf-8")
    tmp = f".tmp-{sha}-{secrets.token_hex(8)}"
    dfd = os.open(grants_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o444,
            dir_fd=dfd,
        )
        try:
            os.fchmod(fd, 0o444)  # the umask must not change the mode
            _write_all(fd, body)
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            os.unlink(tmp, dir_fd=dfd)
            raise
        os.close(fd)
        try:
            os.rename(tmp, sha, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)
    return grants_dir / sha


def _num(x: Any) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _load(sha: str, grants_dir: Path, expect_uid: int) -> Grant:
    dfd = os.open(grants_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(dfd)
        if st.st_uid != expect_uid or st.st_mode & 0o027:
            raise GrantError("PENDING_APPROVAL", "grants dir owner or mode")
        fd = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != expect_uid or st.st_mode & 0o022:
            raise GrantError("PENDING_APPROVAL", "grant file type, owner or mode")
        raw = os.read(fd, MAX_GRANT_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_GRANT_BYTES:
        raise GrantError("PENDING_APPROVAL", "grant too large")
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    if (
        not isinstance(doc, dict)
        or set(doc) != KEYS
        or doc["sha256"] != sha
        or type(doc["approver_uid"]) is not int
        or doc["approver_uid"] != expect_uid
        or not _num(doc["issued_at"])
        or not _num(doc["expires_at"])
    ):
        raise GrantError("PENDING_APPROVAL", "grant content")
    return Grant(sha, doc["approver_uid"], doc["issued_at"], doc["expires_at"])


def check_grant(
    sha: str, grants_dir: Path, now: float, expect_uid: int = APPROVER_UID
) -> Grant:
    _need_posix()
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise GrantError("PENDING_APPROVAL", "bad sha")
    try:
        g = _load(sha, grants_dir, expect_uid)
    except GrantError:
        raise
    except (OSError, ValueError, RecursionError) as e:  # missing, symlink, FIFO, bad JSON
        raise GrantError("PENDING_APPROVAL", type(e).__name__) from None
    if now >= g.expires_at:
        raise GrantError("EXPIRED")
    return g


def consume(sha: str, state_dir: Path, now: float) -> None:
    _need_posix()
    _need_sha(sha)
    (state_dir / "consumed").mkdir(mode=0o700, exist_ok=True)
    dfd = os.open(state_dir / "consumed", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(
                sha, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444, dir_fd=dfd
            )
        except FileExistsError:
            raise GrantError("REFUSED_GRANT_CONSUMED") from None
        try:
            _write_all(fd, json.dumps({"consumed_at": now}).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
