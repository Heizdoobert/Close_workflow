"""B2-T4 secret scan tests (spec 6.4, F-14, E-09, E-11). All values are obvious fakes."""

from __future__ import annotations

import io
import os
import stat
from pathlib import Path
from typing import Dict, List, Set

import pytest

from flow_engine.flowexec import secretscan
from flow_engine.flowexec.secretscan import (
    MAX_REPORT,
    SecretHit,
    copy_report_files,
    scan_stream,
)

TOK = b"FAKE-TOKEN-0001"
STEP = b"FAKE-STEP-SECRET-0002"
NAMES = ("report.md", "manifest.json", "checkpoint.json", "handover.md")


def setup(tmp_path: Path, **files: bytes) -> Path:
    ctl = tmp_path / "ctl"
    ctl.mkdir()
    for n, d in files.items():
        (ctl / n).write_bytes(d)
    return ctl


def test_token_in_report_blocks_copy(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": b"hello " + TOK + b" bye", "handover.md": b"clean"})
    dest = tmp_path / "dest"
    with pytest.raises(SecretHit) as ei:
        copy_report_files(ctl, dest, {"claude_token": TOK})
    e = ei.value
    assert e.names == ("claude_token",) and e.code == "FAILED_SECRET"
    assert not dest.exists()
    for s in (str(e), repr(e), repr(e.args)):
        assert TOK.decode() not in s
    assert "claude_token" in str(e)


def test_step_secret_in_handover(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": b"clean", "handover.md": b"x" + STEP})
    dest = tmp_path / "dest"
    with pytest.raises(SecretHit) as ei:
        copy_report_files(ctl, dest, {"claude_token": TOK, "STEP_KEY": STEP})
    assert ei.value.names == ("STEP_KEY",)
    assert not dest.exists()


def test_two_hits_sorted(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": TOK, "manifest.json": STEP})
    with pytest.raises(SecretHit) as ei:
        copy_report_files(ctl, tmp_path / "dest", {"claude_token": TOK, "STEP_KEY": STEP})
    assert ei.value.names == ("STEP_KEY", "claude_token")


def test_hit_leaves_existing_dest_untouched(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": TOK})
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(SecretHit):
        copy_report_files(ctl, dest, {"claude_token": TOK})
    assert list(dest.iterdir()) == []


def test_clean_files_copied_0644_in_names_order(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"handover.md": b"h", "report.md": b"r"})
    dest = tmp_path / "out" / "dest"
    got = copy_report_files(ctl, dest, {"claude_token": TOK})
    assert got == ["report.md", "handover.md"]
    assert (dest / "report.md").read_bytes() == b"r" and (dest / "handover.md").read_bytes() == b"h"
    assert stat.S_IMODE((dest / "report.md").stat().st_mode) == 0o644
    assert sorted(p.name for p in dest.iterdir()) == ["handover.md", "report.md"]


def test_absent_files_skipped(tmp_path: Path) -> None:
    ctl = setup(tmp_path)
    dest = tmp_path / "dest"
    assert copy_report_files(ctl, dest, {}) == []


def test_symlinked_file_is_oserror_not_secrethit(tmp_path: Path) -> None:
    ctl = setup(tmp_path)
    (tmp_path / "real").write_bytes(TOK)
    (ctl / "report.md").symlink_to(tmp_path / "real")
    dest = tmp_path / "dest"
    with pytest.raises(OSError) as ei:
        copy_report_files(ctl, dest, {"claude_token": TOK})
    assert not isinstance(ei.value, SecretHit)
    assert not dest.exists()


def test_over_1mib_is_oserror(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": b"a" * (MAX_REPORT + 1)})
    with pytest.raises(OSError):
        copy_report_files(ctl, tmp_path / "dest", {})


def test_exactly_1mib_ok(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": b"a" * MAX_REPORT})
    assert copy_report_files(ctl, tmp_path / "dest", {}) == ["report.md"]


def test_fifo_is_oserror_without_hanging(tmp_path: Path) -> None:
    ctl = setup(tmp_path)
    os.mkfifo(ctl / "report.md")
    with pytest.raises(OSError):
        copy_report_files(ctl, tmp_path / "dest", {})


def test_empty_secret_value_ignored(tmp_path: Path) -> None:
    ctl = setup(tmp_path, **{"report.md": b"anything"})
    secrets: Dict[str, bytes] = {"claude_token": b"", "STEP_KEY": b""}
    assert copy_report_files(ctl, tmp_path / "dest", secrets) == ["report.md"]


def test_secrethit_holds_names_only() -> None:
    e = SecretHit(["B", "A"])
    assert e.names == ("B", "A") and str(e) == "FAILED_SECRET: B, A"


def test_growth_past_cap_while_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctl = setup(tmp_path, **{"report.md": b"a" * (MAX_REPORT + 1)})
    real = os.fstat

    def fake(fd: int) -> os.stat_result:
        lst = list(real(fd))
        lst[6] = 0  # st_size
        return os.stat_result(tuple(lst))

    monkeypatch.setattr(os, "fstat", fake)
    dest = tmp_path / "dest"
    with pytest.raises(OSError) as ei:
        copy_report_files(ctl, dest, {"claude_token": TOK})
    assert not isinstance(ei.value, SecretHit)
    assert not dest.exists()


# ---- B2-T5 S1: stream scanner -------------------------------------------------------


def _scan(data: bytes, secrets: Dict[str, bytes]) -> Set[str]:
    return scan_stream(io.BytesIO(data).read, secrets)


def test_scan_stream_finds_names_only() -> None:
    assert _scan(b"xx" + TOK + b"yy", {"claude_token": TOK, "STEP_KEY": STEP}) == {"claude_token"}
    assert _scan(b"nothing", {"claude_token": TOK}) == set()
    assert _scan(b"", {"claude_token": TOK}) == set()


def test_scan_stream_ignores_empty_values() -> None:
    assert _scan(b"anything", {"a": b"", "b": b""}) == set()
    assert _scan(b"anything" + TOK, {"a": b"", "b": TOK}) == {"b"}


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7, 14, 15, 16])
def test_scan_stream_value_split_across_every_boundary(
    chunk: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secretscan, "SCAN_CHUNK", chunk)
    for pad in range(0, 9):
        assert _scan(b"p" * pad + TOK + b"s" * pad, {"t": TOK}) == {"t"}


def test_scan_stream_tail_is_not_a_false_positive_and_keeps_memory_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(secretscan, "SCAN_CHUNK", 4)
    sizes: List[int] = []
    src = io.BytesIO(b"a" * 100)

    def read(n: int) -> bytes:
        sizes.append(n)
        return src.read(n)

    assert scan_stream(read, {"t": TOK}) == set()
    assert set(sizes) == {4}


def test_scan_stream_reads_until_empty_even_without_secrets() -> None:
    src = io.BytesIO(b"abc")
    assert scan_stream(src.read, {}) == set() and src.read() == b""
