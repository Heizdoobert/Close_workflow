"""Durable task payloads and file-delivery receipts for the single listener."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager


@contextmanager
def transaction(root):
    with closing(sqlite3.connect(root / "intake.sqlite3", timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS task (
            namespace TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
            pending INTEGER NOT NULL, PRIMARY KEY(namespace, id))""")
        db.execute("CREATE INDEX IF NOT EXISTS pending_task ON task(namespace, id) WHERE pending=1")
        db.execute("""CREATE TABLE IF NOT EXISTS delivery (
            namespace TEXT NOT NULL, source TEXT NOT NULL, task_id TEXT NOT NULL,
            outcome TEXT NOT NULL, PRIMARY KEY(namespace, source))""")
        yield db


def store(db, namespace, payload, pending=False):
    db.execute("INSERT INTO task VALUES (?, ?, ?, ?)",
               (namespace, payload["task_id"], json.dumps(payload, ensure_ascii=False), pending))


def publish(root, incoming, namespace):
    """Serialize file publication with receipt creation, including crash recovery."""
    with transaction(root) as db:
        for tid, payload in db.execute(
                "SELECT id, payload FROM task WHERE namespace=? AND pending=1 ORDER BY id", (namespace,)):
            incoming.mkdir(parents=True, exist_ok=True)
            path = incoming / f"{tid}.txt"
            if not path.exists():
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.loads(payload)["message"], encoding="utf-8")
                os.replace(tmp, path)
            db.execute("UPDATE task SET pending=0 WHERE namespace=? AND id=?", (namespace, tid))


def source_id(path):
    stat = path.stat()
    return f"{path.name}/{stat.st_dev}/{stat.st_ino}/{stat.st_ctime_ns}/{stat.st_size}"
