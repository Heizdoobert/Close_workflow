"""B2-T2 grant tests (spec 5.2, E-22, E-24, R-B2W)."""
# ruff: noqa: E701, E702  (test_owner_dirmode_symlink_shafield is the part2 text verbatim)

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from flow_engine.agentbridge.grants import (
    MAX_GRANT_BYTES,
    Grant,
    GrantError,
    check_grant,
    consume,
    write_grant,
)

SHA = "a" * 64


def mk(t: Path) -> Path:
    g = t / "grants"
    g.mkdir()
    g.chmod(0o750)
    return g


def _yes() -> bool:
    return True


def _put(g: Path, doc: object, mode: int = 0o444) -> Path:
    f = g / SHA
    f.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    f.chmod(mode)
    return f


def _good(**kw: object) -> dict:  # type: ignore[type-arg]
    d = {"sha256": SHA, "approver_uid": os.getuid(), "issued_at": 1, "expires_at": 9e9}
    d.update(kw)
    return d


def _rejects(g: Path, code: str = "PENDING_APPROVAL", now: float = 1001.0) -> None:
    with pytest.raises(GrantError) as e:
        check_grant(SHA, g, now, os.getuid())
    assert e.value.code == code


def test_owner_dirmode_symlink_shafield(tmp_path):
    g = mk(tmp_path); u = os.getuid(); write_grant(SHA, g, 1000.0, tty_ok=lambda: True); f = g / SHA
    def bad(uid=u):
        with pytest.raises(GrantError): check_grant(SHA, g, 1001.0, uid)
    bad(u + 1)
    for m in (0o770, 0o755): g.chmod(m); bad()
    g.chmod(0o750); f.unlink(); f.symlink_to(tmp_path / "x"); bad()
    f.unlink(); f.write_text(json.dumps({"sha256": "b" * 64, "approver_uid": u, "issued_at": 1, "expires_at": 9e9})); f.chmod(0o444); bad()  # sha field != name


def test_no_file_is_pending(tmp_path: Path) -> None:
    _rejects(mk(tmp_path))


def test_fresh_ok_then_expired(tmp_path: Path) -> None:
    g = mk(tmp_path)
    write_grant(SHA, g, 1000.0, tty_ok=_yes)
    got = check_grant(SHA, g, 1001.0, os.getuid())
    assert got == Grant(SHA, os.getuid(), 1000.0, 1000.0 + 86400)
    _rejects(g, "EXPIRED", 1000.0 + 86401)


def test_expiry_boundary(tmp_path: Path) -> None:
    g = mk(tmp_path)
    write_grant(SHA, g, 1000.0, tty_ok=_yes)
    exp = 1000.0 + 86400
    assert check_grant(SHA, g, exp - 1, os.getuid()).expires_at == exp
    _rejects(g, "EXPIRED", exp)


def test_consume_twice(tmp_path: Path) -> None:
    consume(SHA, tmp_path, 5.0)
    with pytest.raises(GrantError) as e:
        consume(SHA, tmp_path, 6.0)
    assert e.value.code == "REFUSED_GRANT_CONSUMED"
    f = tmp_path / "consumed" / SHA
    assert json.loads(f.read_text()) == {"consumed_at": 5.0}
    consume("b" * 64, tmp_path, 7.0)
    assert (tmp_path / "consumed" / ("b" * 64)).exists()


def test_default_tty_ok_is_not_human(tmp_path: Path) -> None:
    g = mk(tmp_path)
    with pytest.raises(GrantError) as e:
        write_grant(SHA, g, 1.0)
    assert e.value.code == "NOT_HUMAN" and os.listdir(g) == []


def test_not_human_checked_before_sha(tmp_path: Path) -> None:
    with pytest.raises(GrantError):
        write_grant("../x", mk(tmp_path), 1.0, tty_ok=lambda: False)


def test_fifo_does_not_hang(tmp_path: Path) -> None:
    g = mk(tmp_path)
    os.mkfifo(g / SHA, 0o444)
    t0 = time.monotonic()
    _rejects(g)
    assert time.monotonic() - t0 < 5


def test_group_writable_file(tmp_path: Path) -> None:
    g = mk(tmp_path)
    _put(g, _good(), 0o664)
    _rejects(g)


def test_oversize(tmp_path: Path) -> None:
    g = mk(tmp_path)
    _put(g, json.dumps(_good()) + " " * MAX_GRANT_BYTES)
    _rejects(g)


@pytest.mark.parametrize(
    "doc",
    [
        _good(extra=1),
        _good(approver_uid=os.getuid() + 1),
        _good(approver_uid=True),
        _good(expires_at="9e9"),
        _good(expires_at=True),
        _good(issued_at=None),
        _good(expires_at=float("inf")),
        "[]",
        "not json",
        '{"sha256": "%s", "sha256": "%s", "approver_uid": 0, "issued_at": 1, "expires_at": 9e9}'
        % (SHA, SHA),
        "[" * 4000,
    ],
)
def test_bad_content(tmp_path: Path, doc: object) -> None:
    g = mk(tmp_path)
    _put(g, doc)
    _rejects(g)


def test_missing_key(tmp_path: Path) -> None:
    g = mk(tmp_path)
    d = _good()
    del d["issued_at"]
    _put(g, d)
    _rejects(g)


def test_symlinked_grants_dir(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    real.chmod(0o750)
    write_grant(SHA, real, 1000.0, tty_ok=_yes)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(GrantError):
        check_grant(SHA, link, 1001.0, os.getuid())
    with pytest.raises(OSError):
        write_grant(SHA, link, 1000.0, tty_ok=_yes)


def test_directory_not_a_file(tmp_path: Path) -> None:
    g = mk(tmp_path)
    (g / SHA).mkdir()
    _rejects(g)


def test_bad_sha(tmp_path: Path) -> None:
    g = mk(tmp_path)
    for s in ("../x", "A" * 64, "a" * 63, ""):
        with pytest.raises(GrantError) as e:
            check_grant(s, g, 1.0, os.getuid())
        assert e.value.code == "PENDING_APPROVAL"
        with pytest.raises(ValueError):
            write_grant(s, g, 1.0, tty_ok=_yes)
        with pytest.raises(ValueError):
            consume(s, tmp_path, 1.0)
    assert os.listdir(g) == [] and not (tmp_path / "consumed").exists()


def test_mode_444_under_umask_no_tmp_left(tmp_path: Path) -> None:
    g = mk(tmp_path)
    old = os.umask(0o077)
    try:
        write_grant(SHA, g, 1000.0, tty_ok=_yes)
    finally:
        os.umask(old)
    assert os.listdir(g) == [SHA]
    assert stat.S_IMODE((g / SHA).stat().st_mode) == 0o444


def test_replaces_expired_grant(tmp_path: Path) -> None:
    g = mk(tmp_path)
    write_grant(SHA, g, 1000.0, tty_ok=_yes)
    later = 1000.0 + 100000
    _rejects(g, "EXPIRED", later)
    assert write_grant(SHA, g, later, tty_ok=_yes) == g / SHA
    assert check_grant(SHA, g, later + 1, os.getuid()).issued_at == later
    assert os.listdir(g) == [SHA]


def test_uid_param_and_nan_refused(tmp_path: Path) -> None:
    g = mk(tmp_path)
    write_grant(SHA, g, 1.0, uid=4242, tty_ok=_yes)
    assert json.loads((g / SHA).read_text())["approver_uid"] == 4242
    with pytest.raises(ValueError):
        write_grant("b" * 64, g, float("nan"), tty_ok=_yes)
    assert os.listdir(g) == [SHA]


def test_write_failure_leaves_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = mk(tmp_path)

    def boom(fd: int) -> None:
        raise OSError("fsync")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        write_grant(SHA, g, 1.0, tty_ok=_yes)
    assert os.listdir(g) == []


def test_docstring_records_residual() -> None:
    import flow_engine.agentbridge.grants as m

    assert "R-B2W" in (m.__doc__ or "")


def _valid(g: Path) -> None:
    write_grant(SHA, g, 1000.0, tty_ok=_yes)


def _fake_uid(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    import flow_engine.agentbridge.grants as m

    real = os.fstat
    pick = stat.S_ISDIR if kind == "dir" else stat.S_ISREG

    def fake(fd: int) -> os.stat_result:
        st = real(fd)
        if not pick(st.st_mode):
            return st
        t = list(st)
        t[4] = os.getuid() + 1
        return os.stat_result(tuple(t))

    monkeypatch.setattr(m.os, "fstat", fake)


@pytest.mark.parametrize("kind", ["dir", "file"])
def test_owner_checked_on_dir_and_file_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    g = mk(tmp_path)
    _valid(g)
    check_grant(SHA, g, 1001.0, os.getuid())
    _fake_uid(monkeypatch, kind)
    _rejects(g)


def test_fifo_with_valid_content_rejected(tmp_path: Path) -> None:
    g = mk(tmp_path)
    os.mkfifo(g / SHA, 0o644)
    fd = os.open(g / SHA, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(fd, json.dumps(_good()).encode())
        _rejects(g)
    finally:
        os.close(fd)


def test_symlink_to_valid_grant_rejected(tmp_path: Path) -> None:
    g = mk(tmp_path)
    real = tmp_path / "real"
    real.write_text(json.dumps(_good()))
    real.chmod(0o444)
    (g / SHA).symlink_to(real)
    _rejects(g)
