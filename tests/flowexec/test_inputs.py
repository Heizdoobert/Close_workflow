"""B2-T4 input staging tests (spec 6.4, P17)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import List, Tuple

import pytest

from flow_engine.flowexec.inputs import MAX_INPUT, InputError, stage_inputs, write_index


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def mk(root: Path, rel: str, data: bytes) -> Tuple[str, str]:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return str(p), sha(data)


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "reports"
    r.mkdir()
    return r


def test_two_good_inputs_and_index(tmp_path: Path, root: Path) -> None:
    ins = [mk(root, "a/one.md", b"FAKE-ONE"), mk(root, "two.md", b"FAKE-TWO")]
    dest = tmp_path / "dest"
    out = stage_inputs(ins, root, dest)
    assert out == [dest / "0", dest / "1"]
    assert out[0].read_bytes() == b"FAKE-ONE" and out[1].read_bytes() == b"FAKE-TWO"
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o444 for p in out)
    idx = write_index(dest, ins)
    assert idx == dest / "index.json" and stat.S_IMODE(idx.stat().st_mode) == 0o444
    assert json.loads(idx.read_text()) == [{"n": i, "path": p, "sha256": s} for i, (p, s) in enumerate(ins)]


def test_error_code() -> None:
    assert InputError.code == "FAILED_INPUT_HASH"


def fails(tmp_path: Path, root: Path, ins: List[Tuple[str, str]]) -> None:
    dest = tmp_path / "dest"
    with pytest.raises(InputError) as ei:
        stage_inputs(ins, root, dest)
    assert not dest.exists()
    assert "FAKE" not in str(ei.value)


def test_wrong_sha(tmp_path: Path, root: Path) -> None:
    p, _ = mk(root, "a.md", b"FAKE-A")
    fails(tmp_path, root, [(p, sha(b"other"))])


def test_second_input_bad_removes_all(tmp_path: Path, root: Path) -> None:
    good = mk(root, "a.md", b"FAKE-A")
    fails(tmp_path, root, [good, (str(root / "missing"), sha(b"x"))])


def test_missing_file(tmp_path: Path, root: Path) -> None:
    fails(tmp_path, root, [(str(root / "nope.md"), sha(b"x"))])


def test_symlinked_file(tmp_path: Path, root: Path) -> None:
    p, s = mk(root, "real.md", b"FAKE-A")
    (root / "link.md").symlink_to(p)
    fails(tmp_path, root, [(str(root / "link.md"), s)])


def test_symlinked_parent_dir(tmp_path: Path, root: Path) -> None:
    p, s = mk(root, "d/a.md", b"FAKE-A")
    (root / "dl").symlink_to(root / "d")
    fails(tmp_path, root, [(str(root / "dl" / "a.md"), s)])


def test_outside_root(tmp_path: Path, root: Path) -> None:
    p, s = mk(tmp_path, "outside.md", b"FAKE-A")
    fails(tmp_path, root, [(p, s)])


def test_sibling_prefix_not_inside(tmp_path: Path, root: Path) -> None:
    p, s = mk(tmp_path, "reports2/a.md", b"FAKE-A")
    fails(tmp_path, root, [(p, s)])


def test_dotdot_path(tmp_path: Path, root: Path) -> None:
    p, s = mk(tmp_path, "outside.md", b"FAKE-A")
    fails(tmp_path, root, [(str(root) + "/../outside.md", s)])


def test_relative_path(tmp_path: Path, root: Path) -> None:
    p, s = mk(root, "a.md", b"FAKE-A")
    fails(tmp_path, root, [("a.md", s)])


@pytest.mark.parametrize("bad", ["", "abc", "A" * 64, "g" * 64, "a" * 63, "a" * 65])
def test_bad_sha_format(tmp_path: Path, root: Path, bad: str) -> None:
    p, _ = mk(root, "a.md", b"FAKE-A")
    fails(tmp_path, root, [(p, bad)])


def test_not_regular_file(tmp_path: Path, root: Path) -> None:
    os.mkfifo(root / "f")
    fails(tmp_path, root, [(str(root / "f"), sha(b""))])
    (root / "dd").mkdir()
    fails(tmp_path, root, [(str(root / "dd"), sha(b""))])


def test_oversize_rejected(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import flow_engine.flowexec.inputs as m

    monkeypatch.setattr(m, "MAX_INPUT", 8)
    p, s = mk(root, "big.md", b"FAKE-0123456789")
    fails(tmp_path, root, [(p, s)])


def test_max_input_value() -> None:
    assert MAX_INPUT == 64 * 1024 * 1024


def test_existing_dest_kept(tmp_path: Path, root: Path) -> None:
    p, s = mk(root, "a.md", b"FAKE-A")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "keep").write_text("k")
    with pytest.raises(InputError):
        stage_inputs([(p, s)], root, dest)
    assert (dest / "keep").read_text() == "k"


def _fstat_size0(monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.fstat

    def fake(fd: int) -> os.stat_result:
        lst = list(real(fd))
        lst[6] = 0  # st_size
        return os.stat_result(tuple(lst))

    monkeypatch.setattr(os, "fstat", fake)


def test_root_prefix_sibling_not_inside(tmp_path: Path, root: Path) -> None:
    p, s = mk(root, "Y/a", b"FAKE-A")
    fails(tmp_path, root, [(str(root) + "XY/a", s)])


def test_growth_past_cap_while_copying(tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import flow_engine.flowexec.inputs as m

    monkeypatch.setattr(m, "MAX_INPUT", 8)
    p, s = mk(root, "big.md", b"FAKE-0123456789-0123456789")
    _fstat_size0(monkeypatch)
    fails(tmp_path, root, [(p, s)])
