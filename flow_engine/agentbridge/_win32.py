"""Windows file primitives for the bridge (import only when sys.platform == "win32").

Windows has no O_NOFOLLOW, flock or pread. Files are opened with
FILE_FLAG_OPEN_REPARSE_POINT and checked on the handle, so a symlink or junction
is refused without a check-then-open race. msvcrt locks are mandatory, so the
ledger lock sits on a ``<name>.lock`` sidecar and readers are never blocked.

Known limit: NTFS ACLs are inherited from the parent directory; the POSIX 0644
mode is NOT enforced here. Only the owner of a file is checked.

Stdlib only (GAP-5).
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import msvcrt
import os
import time
from ctypes import wintypes
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_READ_WRITE = 0x3  # no FILE_SHARE_DELETE: an open file or dir cannot be swapped
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_ATTR_NORMAL = 0x80
_ATTR_DIRECTORY = 0x10
_ATTR_REPARSE = 0x400
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_TOKEN_USER = 1
_TOKEN_OWNER = 4  # default owner of new files (Administrators when elevated)
_SHARING_VIOLATION = 32
_SHARING_RETRIES = 50  # x 20 ms: scanners and indexers hold files briefly
LOCK_TIMEOUT = 60.0  # seconds to wait for the ledger lock


class _Info(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("times", wintypes.FILETIME * 3),
        ("rest", wintypes.DWORD * 7),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_adv = ctypes.WinDLL("advapi32", use_last_error=True)


def _proto(fn, res, *args):
    fn.restype, fn.argtypes = res, args
    return fn


_PTR = ctypes.POINTER(ctypes.c_void_p)
_CreateFile = _proto(
    _k32.CreateFileW, wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
)  # fmt: skip
_CloseHandle = _proto(_k32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
_GetInfo = _proto(
    _k32.GetFileInformationByHandle, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_Info)
)
_CurrentProcess = _proto(_k32.GetCurrentProcess, wintypes.HANDLE)
_LocalFree = _proto(_k32.LocalFree, ctypes.c_void_p, ctypes.c_void_p)
_OpenToken = _proto(
    _adv.OpenProcessToken, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
)  # fmt: skip
_TokenInfo = _proto(
    _adv.GetTokenInformation, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
)  # fmt: skip
_SecurityInfo = _proto(
    _adv.GetSecurityInfo, wintypes.DWORD, wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
    _PTR, _PTR, _PTR, _PTR, _PTR,
)  # fmt: skip
_FinalPath = _proto(
    _k32.GetFinalPathNameByHandleW, wintypes.DWORD, wintypes.HANDLE, wintypes.LPWSTR,
    wintypes.DWORD, wintypes.DWORD,
)  # fmt: skip
_EqualSid = _proto(_adv.EqualSid, wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)


def _open_handle(path: Path, access: int, disposition: int, directory: bool) -> int:
    """Open without following a final reparse point; refuse the wrong file kind."""
    flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else _ATTR_NORMAL)
    for attempt in range(_SHARING_RETRIES + 1):
        h = _CreateFile(str(path), access, _SHARE_READ_WRITE, None, disposition, flags, None)
        if h != wintypes.HANDLE(-1).value:
            break
        if ctypes.get_last_error() != _SHARING_VIOLATION or attempt == _SHARING_RETRIES:
            break
        time.sleep(0.02)
    if h == wintypes.HANDLE(-1).value:
        e = ctypes.WinError(ctypes.get_last_error())
        e.filename = str(path)
        raise e
    info = _Info()
    if (
        not _GetInfo(h, ctypes.byref(info))
        or info.attributes & _ATTR_REPARSE
        or bool(info.attributes & _ATTR_DIRECTORY) != directory
    ):
        _CloseHandle(h)
        raise OSError(errno.ELOOP, "reparse point or wrong file type refused", str(path))
    if not directory and info.rest[3] != 1:  # nNumberOfLinks
        _CloseHandle(h)
        raise OSError(errno.EMLINK, "hard-linked file refused", str(path))
    return h


def _final_path(handle: int) -> str:
    buf = ctypes.create_unicode_buffer(32768)
    n = _FinalPath(handle, buf, len(buf), 0)
    if not 0 < n < len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return os.path.normcase(buf.value)


def _token_sids() -> List[Tuple[ctypes.Array, int]]:
    token = wintypes.HANDLE()
    if not _OpenToken(_CurrentProcess(), 0x8, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        out = []
        for kind in (_TOKEN_USER, _TOKEN_OWNER):
            buf = ctypes.create_string_buffer(1024)
            size = wintypes.DWORD()
            if not _TokenInfo(token, kind, buf, len(buf), ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            # both structures start with the PSID, which points into buf
            out.append((buf, ctypes.c_void_p.from_buffer(buf).value))
        return out
    finally:
        _CloseHandle(token)


def _check_owner(handle: int, path: Path) -> None:
    """The file must belong to this process's user; any API failure refuses."""
    owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    rc = _SecurityInfo(  # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION
        handle, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor)
    )
    if rc:
        raise ctypes.WinError(rc)
    try:
        if not owner.value or not any(_EqualSid(owner, sid) for _, sid in _token_sids()):
            raise PermissionError(errno.EPERM, "file is owned by another account", str(path))
    finally:
        _LocalFree(descriptor)


def _fd(handle: int, flags: int) -> int:
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except OSError:
        _CloseHandle(handle)
        raise


def _open_owned(path: Path, flags: int) -> int:
    """Read-write fd on a regular file we own, created if missing."""
    h = _open_handle(path, _GENERIC_READ | _GENERIC_WRITE, _OPEN_ALWAYS, False)
    try:
        _check_owner(h, path)
    except BaseException:
        _CloseHandle(h)
        raise
    return _fd(h, flags)


def _pread(fd: int, size: int, offset: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    while size > 0:
        b = os.read(fd, size)
        if not b:
            break
        chunks.append(b)
        size -= len(b)
    return b"".join(chunks)


@contextlib.contextmanager
def _lock(path: Path) -> Iterator[None]:
    fd = _open_owned(path, os.O_RDWR)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:  # LK_LOCK gives up after about 10 s; poll until the deadline
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"ledger lock not acquired: {path}") from e
                time.sleep(0.01)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


@contextlib.contextmanager
def locked_ledger(path: Path) -> Iterator[Tuple[int, bytes]]:
    """Yield (append fd, current bytes) while holding the sidecar lock."""
    path = Path(path)
    with _lock(path.with_name(path.name + ".lock")):
        fd = _open_owned(path, os.O_RDWR | os.O_APPEND)
        try:
            yield fd, _pread(fd, os.fstat(fd).st_size, 0)
        finally:
            os.close(fd)


def _open_read(path: Path, parent: Optional[str] = None) -> int:
    """Read fd; with ``parent``, refuse a file that did not resolve directly inside it."""
    h = _open_handle(path, _GENERIC_READ, _OPEN_EXISTING, False)
    try:
        if parent is not None and os.path.dirname(_final_path(h)) != parent:
            raise OSError(errno.ELOOP, "file resolved outside the pinned directory", str(path))
    except BaseException:
        _CloseHandle(h)
        raise
    return _fd(h, os.O_RDONLY)


@contextlib.contextmanager
def pinned_dir(path: Path) -> Iterator[str]:
    """Refuse a reparse-point directory; yield its final path while holding it open.

    The handle blocks rename and delete, NOT an in-place change into a junction.
    Pass the yielded path as ``parent`` to the readers to reject files reached
    through such a change. Directory listings are not covered.
    """
    h = _open_handle(path, _GENERIC_READ, _OPEN_EXISTING, True)
    try:
        yield _final_path(h)
    finally:
        _CloseHandle(h)


def read_file(path: Path, limit: int, parent: Optional[str] = None) -> bytes:
    fd = _open_read(path, parent)
    try:
        return os.read(fd, limit)
    finally:
        os.close(fd)


def read_tail(path: Path, cap: int, parent: Optional[str] = None) -> Tuple[int, bytes]:
    """(offset, last ``cap`` bytes) of a regular file."""
    fd = _open_read(path, parent)
    try:
        off = max(0, os.fstat(fd).st_size - cap)
        return off, _pread(fd, cap, off)
    finally:
        os.close(fd)
