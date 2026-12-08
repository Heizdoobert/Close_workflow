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
        db.execute("""CREATE TABLE IF NOT EXISTS task_status (
            namespace TEXT NOT NULL, id TEXT NOT NULL, fields TEXT NOT NULL,
            source TEXT NOT NULL, PRIMARY KEY(namespace, id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS plan_version (
            namespace TEXT NOT NULL, task_id TEXT NOT NULL, revision INTEGER NOT NULL,
            plan_id TEXT NOT NULL UNIQUE, review_hash TEXT NOT NULL,
            PRIMARY KEY(namespace, task_id, revision))""")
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


def save_status(db, namespace, tid, fields, source):
    """Prefer worker checkpoints over Redis snapshots and snapshots over log imports."""
    key = (namespace, tid)
    existing = db.execute("SELECT fields, source FROM task_status WHERE namespace=? AND id=?", key).fetchone()
    values = {}
    if existing:
        values = json.loads(existing[0])
        if existing[1] == "worker" and source != "worker":
            return values
        if source == "log" and (existing[1] != "log" or values.get("history_timestamp", "") >= fields["history_timestamp"]):
            return values
        if existing[1] == "log":
            values.clear()
    if source == "worker" and fields.get("status") == "running":
        values.clear()
    values.update({k: str(v) for k, v in fields.items()})
    db.execute("INSERT OR REPLACE INTO task_status VALUES (?, ?, ?, ?)", (*key, json.dumps(values), source))
    return values


def import_log(root, namespace, path):
    """Import terminal records from an operator-selected execution log in timestamp order."""
    seen = skipped = 0
    with path.open(encoding="utf-8") as lines, transaction(root) as db:
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(record, dict) or record.get("event") != "exec":
                skipped += 1
                continue
            tid, stamp = record.get("task_id"), record.get("ts")
            if (not isinstance(tid, str) or not tid or not isinstance(stamp, str) or not stamp
                    or record.get("status") not in ("done", "failed") or record.get("user", "") != namespace):
                skipped += 1
                continue
            fields = {k: record[k] for k in ("status", "model", "backend", "attempts", "duration_ms",
                      "cost_usd", "error", "result", "result_file", "workdir", "input_tokens", "output_tokens",
                      "cache_read", "cache_create", "thinking", "gate_ok") if k in record}
            fields.update(history_source=path.name, history_timestamp=stamp)
            save_status(db, namespace, tid, fields, "log")
            seen += 1
    return seen, skipped

def plan_head(db, namespace, tid):
    return db.execute("SELECT plan_id, revision, review_hash FROM plan_version "
                      "WHERE namespace=? AND task_id=? ORDER BY revision DESC LIMIT 1",
                      (namespace, tid)).fetchone()
