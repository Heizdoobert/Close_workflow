"""B2-T4: scan worker report files for secret values before they leave /ctl (F-14, E-09, E-11).

Known limit: the match is a fixed-string bytes search only. Encoded (base64, hex, URL),
split or otherwise transformed values are NOT caught. An ``OSError`` (symlink, FIFO, over
1 MiB, read failure) is never turned into ``SecretHit`` and never skipped; T5 maps it to
FAILED_WORKER. A missing file is the only skip. Values live in memory only and never appear
in an exception or a log. Python 3.9 compatible.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set

MAX_REPORT = 1024 * 1024
SCAN_CHUNK = 1024 * 1024
_NAMES = ("report.md", "manifest.json", "checkpoint.json", "handover.md")


class SecretHit(Exception):
    code = "FAILED_SECRET"

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        super().__init__("FAILED_SECRET: " + ", ".join(self.names))


def scan_stream(read: Callable[[int], bytes], secrets: Mapping[str, bytes]) -> Set[str]:
    """NAMES of the secrets found in a byte stream read as ``read(SCAN_CHUNK)`` until ``b""``.

    A tail of ``max(len) - 1`` bytes is kept between chunks, so a value split across a chunk
    boundary is found. Empty values are ignored. Never returns or raises a value.
    """
    vals = {k: v for k, v in secrets.items() if v}
    keep = max((len(v) for v in vals.values()), default=1) - 1
    hits: Set[str] = set()
    tail = b""
    while True:
        chunk = read(SCAN_CHUNK)
        if not chunk:
            return hits
        buf = tail + chunk
        hits.update(k for k, v in vals.items() if v in buf)
        tail = buf[-keep:] if keep else b""


def _read(dfd: int, name: str) -> Optional[bytes]:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file: %s" % name)
        if st.st_size > MAX_REPORT:
            raise OSError("file too large: %s" % name)
        data = b""
        while len(data) <= MAX_REPORT:
            chunk = os.read(fd, MAX_REPORT + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > MAX_REPORT:
            raise OSError("file too large: %s" % name)
        return data
    finally:
        os.close(fd)


def copy_report_files(
    ctl: Path,
    dest: Path,
    secrets: Mapping[str, bytes],
    names: Sequence[str] = _NAMES,
) -> List[str]:
    """Copy the named files from ``ctl`` to ``dest`` unless any contains a secret value.

    Reads every file first; on any hit raises ``SecretHit`` (names only) and writes nothing.
    Fixed-string match only (see module docstring); OSError propagates unchanged.
    """
    files: Dict[str, bytes] = {}
    dfd = os.open(ctl, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for n in names:
            data = _read(dfd, n)
            if data is not None:
                files[n] = data
    finally:
        os.close(dfd)
    hits = sorted({k for k, v in secrets.items() if v and any(v in d for d in files.values())})
    if hits:
        raise SecretHit(hits)
    dest.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    for n in names:
        if n not in files:
            continue
        fd = os.open(dest / n, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            data = files[n]
            while data:
                data = data[os.write(fd, data) :]
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        copied.append(n)
    return copied
