"""SRS v3.0 backup: snapshot every N terminal tasks to the owner's second drive, keep ~1 month."""

import json
import os
import time

import pytest

from flow_engine import backup, engine, intake


@pytest.fixture
def backup_env(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOW_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("FLOW_BACKUP_EVERY", "3")
    return tmp_path


def test_should_snapshot_every_n():
    assert not backup.should_snapshot(0, every=10)
    assert not backup.should_snapshot(9, every=10)
    assert backup.should_snapshot(10, every=10)
    assert backup.should_snapshot(20, every=10)


def test_snapshot_copies_databases_with_manifest(backup_env, fake_redis):
    # fake_redis pins engine.ROOT to its own tmp_path: a fresh durable store per test
    with intake.transaction(engine.ROOT) as db:
        db.execute("INSERT INTO task VALUES (?, ?, ?, ?)", ("", "t1", "{}", 0))
    snap = backup.snapshot(root=backup_env / "backups")
    assert snap.is_dir()
    assert (snap / "intake.sqlite3").is_file()
    manifest = json.loads((snap / "manifest.json").read_text())
    assert manifest["schema"] == "v3"
    assert "intake.sqlite3" in manifest["files"]
    ok, problems = backup.verify(snap)
    assert ok, problems


def test_snapshot_reports_missing_sources(backup_env, monkeypatch):
    monkeypatch.setattr(engine, "ROOT", backup_env / "nonexistent")
    snap = backup.snapshot(root=backup_env / "backups")
    manifest = json.loads((snap / "manifest.json").read_text())
    assert manifest["missing"]  # nothing durable yet: recorded, not a crash


def test_prune_removes_old_snapshots(backup_env):
    root = backup_env / "backups"
    old = root / "snapshot_20200101_000000"
    old.mkdir(parents=True)
    (old / "manifest.json").write_text("{}")
    past = time.time() - 40 * 86400
    os.utime(old, (past, past))
    removed = backup.prune(root=root, keep_days=30)
    assert str(old) in removed
    assert not old.exists()


def test_verify_detects_corruption(backup_env):
    snap = backup.snapshot(root=backup_env / "backups")
    victim = snap / "intake.sqlite3"
    if victim.is_file():
        victim.write_bytes(b"corrupted")
        ok, problems = backup.verify(snap)
        assert not ok and any("intake.sqlite3" in p for p in problems)


def test_listener_counter_counts_terminal_rows(backup_env, fake_redis, monkeypatch):
    monkeypatch.setattr(engine, "ROOT", backup_env)
    monkeypatch.setattr(engine, "INCOMING", backup_env / "incoming")
    assert engine._count_terminal() == 0
    with intake.transaction(engine.ROOT) as db:
        intake.save_status(db, "", "t1", {"status": "done"}, "worker")
    assert engine._count_terminal() == 1