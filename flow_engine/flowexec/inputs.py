"""B2-T4: hash-pinned input staging (spec 6.4, P17).

Each input is opened without following symlinks under ``reports_root``, copied to
``dest/<n>`` (0o600, O_EXCL), then the COPY is hashed and compared with the pinned sha256;
only then is it made 0o444. Any failure removes ``dest`` and raises ``InputError`` (a
pre-existing ``dest`` is never touched). Messages hold the input index, never content.
Python 3.9 compatible.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from pathlib import Path
from typing import List, Sequence, Tuple

MAX_INPUT = 64 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1024 * 1024


class InputError(Exception):
    code = "FAILED_INPUT_HASH"


def _components(path: str, root: str) -> List[str]:
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        raise OSError("path not absolute or not normal")
    if not path.startswith(root.rstrip("/") + "/"):
        raise OSError("path outside reports root")
    parts = path[len(root.rstrip("/")) + 1 :].split("/")
    if any(c in ("", ".", "..") for c in parts):
        raise OSError("bad path component")
    return parts


def _copy_one(path: str, sha: str, root: str, target: str) -> None:
    if not _SHA.fullmatch(sha):
        raise OSError("bad sha format")
    parts = _components(path, root)
    fds: List[int] = []
    try:
        cur = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fds.append(cur)
        for c in parts[:-1]:
            cur = os.open(c, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
            fds.append(cur)
        src = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur)
        fds.append(src)
        st = os.fstat(src)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_size >= MAX_INPUT:
            raise OSError("input too large")
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        fds.append(out)
        total = 0
        while True:
            chunk = os.read(src, _CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total >= MAX_INPUT:
                raise OSError("input grew past limit")
            while chunk:
                chunk = chunk[os.write(out, chunk) :]
    finally:
        for fd in reversed(fds):
            os.close(fd)
    h = hashlib.sha256()
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while True:
            chunk = os.read(fd, _CHUNK)
            if not chunk:
                break
            h.update(chunk)
    finally:
        os.close(fd)
    if h.hexdigest() != sha:
        raise OSError("sha256 mismatch")
    os.chmod(target, 0o444)


def stage_inputs(inputs: Sequence[Tuple[str, str]], reports_root: Path, dest: Path) -> List[Path]:
    try:
        os.mkdir(dest, 0o700)
    except OSError as e:
        raise InputError("cannot create dest: %s" % type(e).__name__) from e
    root = str(reports_root)
    out: List[Path] = []
    for i, (path, sha) in enumerate(inputs):
        try:
            _copy_one(path, sha, root, str(dest / str(i)))
        except Exception as e:
            shutil.rmtree(dest, ignore_errors=True)
            raise InputError("input %d rejected: %s" % (i, e)) from e
        out.append(dest / str(i))
    return out


def write_index(dest: Path, inputs: Sequence[Tuple[str, str]]) -> Path:
    p = dest / "index.json"
    data = json.dumps([{"n": i, "path": path, "sha256": s} for i, (path, s) in enumerate(inputs)]).encode()
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        while data:
            data = data[os.write(fd, data) :]
    finally:
        os.close(fd)
    os.chmod(p, 0o444)
    return p
