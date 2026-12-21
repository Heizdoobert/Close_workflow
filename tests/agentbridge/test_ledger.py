"""B2-T3 ledger tests (spec 6.6, P19). Run as the current user; no special uids."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from flow_engine.agentbridge.ledger import (
    EVENT_TYPES,
    Ledger,
    LedgerError,
    events,
    verify,
)

P = "c" * 64


def _lines(f: Path) -> list[str]:
    return f.read_text(encoding="utf-8").splitlines()


def test_chain_and_broken_link(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    L = Ledger(f, P)
    for i in range(3):
        L.append("job_start", job_id=f"s{i}", text="é" * 150)
    assert verify(f, P) == 3 and all(
        len(json.loads(x)["text"].encode()) <= 200 for x in _lines(f)
    )
    ls = _lines(f)
    ls[1] = ls[1].replace("é", "e", 1)
    f.write_text("\n".join(ls) + "\n", encoding="utf-8")
    with pytest.raises(LedgerError) as e:
        verify(f, P)
    assert e.value.seq == 3 and e.value.code == "LEDGER_CORRUPT"


def test_wrong_plan_sha(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    Ledger(f, P).append("decision")
    with pytest.raises(LedgerError) as e:
        verify(f, "d" * 64)
    assert e.value.seq == 1


def test_bad_type_and_forward_supersedes(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    L = Ledger(f, P)
    with pytest.raises(ValueError):
        L.append("nope")
    with pytest.raises(ValueError):
        L.append("decision", supersedes=1)  # seq would be 1: not strictly earlier
    L.append("decision")
    with pytest.raises(ValueError):
        L.append("decision", supersedes=2)
    with pytest.raises(ValueError):
        L.append("decision", ref={"path": "x"})
    assert L.append("close", supersedes=1)["supersedes"] == 1
    assert verify(f, P) == 2  # refused appends wrote nothing


def test_threads_append_100(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"

    def work(n: int) -> None:
        L = Ledger(f, P)
        for i in range(25):
            L.append("checkpoint", job_id=f"t{n}", text=str(i))

    ts = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert verify(f, P) == 100
    assert [e["seq"] for e in events(f)] == list(range(1, 101))


def test_event_shape_mode_and_prev_hash(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    L = Ledger(f, P)
    ref = {"path": "jobs/a/report.md", "sha256": "e" * 64}
    e1 = L.append("job_done", job_id="a", ref=ref, text="ok", ts=12.5)
    e2 = L.append("close")
    assert e1 == {
        "seq": 1, "ts": 12.5, "type": "job_done", "job_id": "a", "ref": ref,
        "text": "ok", "prev_sha256": P,
    }  # fmt: skip
    assert "job_id" not in e2 and "ref" not in e2 and "supersedes" not in e2
    first = f.read_bytes().split(b"\n")[0]
    assert e2["prev_sha256"] == hashlib.sha256(first).hexdigest()
    assert first == json.dumps(
        e1, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    assert stat.S_IMODE(f.stat().st_mode) == 0o644
    assert set(EVENT_TYPES) == {
        "decision", "job_start", "job_done", "job_failed", "open", "close",
        "handover", "checkpoint", "quota",
    }  # fmt: skip


def test_unparsable_last_line_refuses_append(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    L = Ledger(f, P)
    L.append("open")
    with f.open("ab") as h:
        h.write(b"{not json\n")
    with pytest.raises(LedgerError) as e:
        L.append("close")
    assert e.value.seq == 2
    f.write_bytes(f.read_bytes().rstrip(b"\n").rsplit(b"\n", 1)[0] + b"\n{\"seq\":2")
    with pytest.raises(LedgerError):  # truncated write (no newline)
        L.append("close")


def test_verify_rejects_seq_gap_and_events_reads_lines(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    L = Ledger(f, P)
    for _ in range(3):
        L.append("open")
    ls = _lines(f)
    del ls[1]
    f.write_text("\n".join(ls) + "\n", encoding="utf-8")
    with pytest.raises(LedgerError):
        verify(f, P)
    assert [e["seq"] for e in events(f)] == [1, 3]
    assert events(tmp_path / "missing.jsonl") == []


def test_text_cut_mid_character_and_umask(tmp_path: Path) -> None:
    f = tmp_path / "l.jsonl"
    old = os.umask(0o077)
    try:
        ev = Ledger(f, P).append("open", text="a" + "é" * 150)
    finally:
        os.umask(old)
    assert len(ev["text"].encode()) == 199 and stat.S_IMODE(f.stat().st_mode) == 0o644


def test_symlink_ledger_refused_and_verify_checks_schema(tmp_path: Path) -> None:
    (tmp_path / "x").write_text("")
    f = tmp_path / "l.jsonl"
    f.symlink_to(tmp_path / "x")
    with pytest.raises(OSError):
        Ledger(f, P).append("open")
    assert (tmp_path / "x").read_text() == ""
    g = tmp_path / "g.jsonl"
    prev = P
    bad = {"seq": 1, "ts": 1.0, "type": "bogus", "text": "", "prev_sha256": prev}
    g.write_bytes(json.dumps(bad, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    with pytest.raises(LedgerError) as e:
        verify(g, P)  # chain is fine, the type is not
    assert e.value.seq == 1
