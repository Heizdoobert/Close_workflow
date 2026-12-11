"""SRS v3.0 backup: every N terminal tasks, snapshot the durable store to the owner's second drive.

A snapshot is one directory under the backup root holding:
  - intake.sqlite3 (SQLite Online Backup API: consistent even while the engine writes)
  - queue.sqlite3  (same)
  - manifest.json  (schema version, timestamp, per-file sha256, sizes)
Older snapshots are pruned once they exceed the retention window (default 30 days).
"""

import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

_engine_root = None


def backup_root():
    """Where snapshots live: FLOW_BACKUP_DIR, else /mnt/second_drive/storage."""
    return Path(os.environ.get("FLOW_BACKUP_DIR") or "/mnt/second_drive/storage")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _online_backup(src, dst):
    """SQLite Online Backup API: a consistent copy while the source may be written."""
    with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dst)) as dest:
        source.backup(dest)


def snapshot(root=None, keep_files=("intake.sqlite3", "queue.sqlite3")):
    """Take one snapshot. Returns the snapshot dir, or None when there is nothing durable to copy."""
    root = Path(root) if root else backup_root()
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    snap = root / f"snapshot_{stamp}"
    try:
        snap.mkdir()
    except FileExistsError:  # F11: two snapshots in the same wall-clock second — suffix until free
        for i in range(1, 1000):
            snap = root / f"snapshot_{stamp}-{i}"
            try:
                snap.mkdir()
                break
            except FileExistsError:
                continue
    copied, missing = [], []
    for name in keep_files:
        src = Path(engine_root()) / name
        if src.is_file():
            dst = snap / name
            if name.endswith(".sqlite3"):
                _online_backup(src, dst)
            else:
                shutil.copy2(src, dst)
            copied.append(name)
        else:
            missing.append(name)
    manifest = {"schema": "v3", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "copied": copied, "missing": missing,
                "files": {n: {"sha256": _sha256(snap / n), "bytes": (snap / n).stat().st_size} for n in copied}}
    (snap / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return snap


def set_engine_root(fn):
    """The caller (engine) hands in the engine root, so monkeypatching engine.ROOT still works
    while this module stays engine-free (audit C3: cut the backup->engine import cycle)."""
    global _engine_root
    _engine_root = fn


def engine_root():
    if _engine_root is not None:
        return _engine_root()
    # standalone fallback (no engine import): the same expression as engine.ROOT
    return Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent)


def should_snapshot(tasks_done=0, every=10):
    """True when the count of terminal tasks crossed a multiple of `every` (owner: N=10)."""
    every = int(os.environ.get("FLOW_BACKUP_EVERY", every))
    return every > 0 and tasks_done > 0 and tasks_done % every == 0


def prune(root=None, keep_days=30):
    """Remove snapshots older than keep_days. Returns the removed paths."""
    root = Path(root) if root else backup_root()
    if not root.is_dir():
        return []
    cutoff = time.time() - keep_days * 86400
    removed = []
    for d in sorted(root.iterdir()):
        if d.is_dir() and d.name.startswith("snapshot_") and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(str(d))
    return removed


def verify(snap):
    """Re-hash every file in a snapshot against its manifest. Returns (ok, problems)."""
    snap = Path(snap)
    manifest_path = snap / "manifest.json"
    if not manifest_path.is_file():
        return False, ["no manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError:  # F11: a corrupt manifest is a failed verify, not a crash
        return False, ["manifest.json is not valid JSON"]
    problems = []
    for name, meta in manifest.get("files", {}).items():
        f = snap / name
        if not f.is_file():
            problems.append(f"{name}: missing")
        elif _sha256(f) != meta["sha256"]:
            problems.append(f"{name}: sha256 mismatch")
    return not problems, problems