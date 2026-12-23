"""Durable task payloads, file-delivery receipts, and the budget/approval ledger."""

import json
import math
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

# SRS v3.0 BR-4: the per-task spend cap. Raised only through an approval with a reason.
DEFAULT_TASK_BUDGET_USD = 5.0


@contextmanager
def transaction(root):
    with closing(sqlite3.connect(root / "intake.sqlite3", timeout=10)) as db, db:
        db.execute("PRAGMA busy_timeout=10000")
        # Schema DDL must run OUTSIDE the explicit transaction: sqlite3.executescript issues an
        # implicit COMMIT before running its script, which would silently end BEGIN IMMEDIATE and
        # break atomicity (EVAL #3). DDL is idempotent (IF NOT EXISTS) and auto-commits on its own.
        db.executescript(_SCHEMA)
        _migrate(db)
        db.execute("BEGIN IMMEDIATE")
        yield db


_SCHEMA = """
CREATE TABLE IF NOT EXISTS task (
    namespace TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
    pending INTEGER NOT NULL, PRIMARY KEY(namespace, id));
CREATE INDEX IF NOT EXISTS pending_task ON task(namespace, id) WHERE pending=1;
CREATE TABLE IF NOT EXISTS delivery (
    namespace TEXT NOT NULL, source TEXT NOT NULL, task_id TEXT NOT NULL,
    outcome TEXT NOT NULL, PRIMARY KEY(namespace, source));
CREATE TABLE IF NOT EXISTS task_status (
    namespace TEXT NOT NULL, id TEXT NOT NULL, fields TEXT NOT NULL,
    source TEXT NOT NULL, PRIMARY KEY(namespace, id));
CREATE TABLE IF NOT EXISTS plan_version (
    namespace TEXT NOT NULL, task_id TEXT NOT NULL, revision INTEGER NOT NULL,
    plan_id TEXT NOT NULL UNIQUE, review_hash TEXT NOT NULL,
    head INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(namespace, task_id, revision));
CREATE TABLE IF NOT EXISTS cost_entry (
    namespace TEXT NOT NULL, call_id TEXT NOT NULL, task_id TEXT NOT NULL,
    backend TEXT NOT NULL, reserved_usd REAL NOT NULL, charged_usd REAL NOT NULL,
    state TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY(namespace, call_id));
CREATE INDEX IF NOT EXISTS cost_task ON cost_entry(namespace, task_id);
CREATE TABLE IF NOT EXISTS approval (
    namespace TEXT NOT NULL, approval_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL, task_id TEXT NOT NULL, plan_id TEXT,
    reason TEXT NOT NULL, amount_usd REAL, actor TEXT NOT NULL, ts TEXT NOT NULL,
    PRIMARY KEY(namespace, approval_id));
CREATE INDEX IF NOT EXISTS approval_task ON approval(namespace, task_id);
"""


def _migrate(db):
    """Add columns that CREATE TABLE IF NOT EXISTS cannot add to a pre-existing table."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(plan_version)")}
    if "head" not in cols:
        db.execute("ALTER TABLE plan_version ADD COLUMN head INTEGER NOT NULL DEFAULT 1")


def store(db, namespace, payload, pending=False):
    db.execute("INSERT INTO task VALUES (?, ?, ?, ?)",
               (namespace, payload["task_id"], json.dumps(payload, ensure_ascii=False), pending))


def publish(root, incoming, namespace):
    """Serialize file publication with receipt creation, including crash recovery.
    The file stays plain task text (user file-drop compatibility); the workdir travels in the
    SQLite task payload and is looked up by _task_workdir through the task table (BR-5/EVAL #4)."""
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
                      "WHERE namespace=? AND task_id=? AND head=1 ORDER BY revision DESC LIMIT 1",
                      (namespace, tid)).fetchone()


def set_head(db, namespace, tid, plan_id):
    """Make one published version the head (owner reopened an older plan): SRS v3.0."""
    row = db.execute("SELECT revision FROM plan_version WHERE namespace=? AND task_id=? AND plan_id=?",
                     (namespace, tid, plan_id)).fetchone()
    if not row:
        raise ValueError(f"plan {plan_id} is not published for task {tid}")
    db.execute("UPDATE plan_version SET head=0 WHERE namespace=? AND task_id=?", (namespace, tid))
    db.execute("UPDATE plan_version SET head=1 WHERE namespace=? AND task_id=? AND plan_id=?",
               (namespace, tid, plan_id))


# --- BR-4 budget pool (SRS v3.0 §4): per-task cap across every plan, retry and resume ---


def task_budget(db, namespace, tid):
    """The current cap for one task: the latest approved raise, else the default."""
    row = db.execute("SELECT amount_usd FROM approval WHERE namespace=? AND task_id=? AND kind='budget_raise' "
                     "ORDER BY rowid DESC LIMIT 1", (namespace, tid)).fetchone()
    return float(row[0]) if row and row[0] and math.isfinite(row[0]) else DEFAULT_TASK_BUDGET_USD  # an old row can hold inf


def settled_spend(db, namespace, tid):
    row = db.execute("SELECT COALESCE(SUM(charged_usd), 0) FROM cost_entry WHERE namespace=? AND task_id=? AND state='settled'",
                     (namespace, tid)).fetchone()
    return row[0] or 0.0


def record_cost(db, namespace, tid, call_id, backend, usd):
    """Settle one API call exactly once (DATABASE_DESIGN rule 2). Idempotent per call_id."""
    exists = db.execute("SELECT 1 FROM cost_entry WHERE namespace=? AND call_id=?", (namespace, call_id)).fetchone()
    if exists:
        return
    db.execute("INSERT INTO cost_entry VALUES (?, ?, ?, ?, ?, ?, 'settled', ?)",
               (namespace, call_id, tid, backend, 0.0, float(usd), _now()))


def record_approval(db, namespace, kind, tid="", plan_id=None, reason="", amount=None, actor=""):
    """Append one decision to the approval ledger. Callers commit it before the decision takes effect,
    so nothing approved is missing from the ledger. Returns the approval id."""
    approval_id = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    db.execute("INSERT INTO approval VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (namespace, approval_id, kind, tid or "", plan_id, reason, amount, actor, _now()))
    return approval_id


def raise_budget(db, namespace, tid, reason, amount, actor=""):
    """A budget raise is recorded as an approval; the reason is mandatory (BR-4). Repeating the latest raise
    (same amount, reason and actor) returns its id instead of adding a second row."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("budget raise needs a reason: flow-task budget <task_id> --raise USD --reason \"why\"")
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("a budget raise needs a finite positive amount of USD")
    latest = db.execute("SELECT approval_id, amount_usd, reason, actor FROM approval WHERE namespace=? AND task_id=? "
                        "AND kind='budget_raise' ORDER BY rowid DESC LIMIT 1", (namespace, tid)).fetchone()
    if latest and latest[1:] == (amount, reason, actor):
        return latest[0]
    cap = task_budget(db, namespace, tid)
    if amount < cap:
        raise ValueError(f"cannot raise the budget to ${amount:g}: the current cap is ${cap:g}")
    return record_approval(db, namespace, "budget_raise", tid, reason=reason, amount=amount, actor=actor)


def budget_raises(db, namespace, tid):
    return db.execute("SELECT COUNT(*) FROM approval WHERE namespace=? AND task_id=? AND kind='budget_raise'",
                      (namespace, tid)).fetchone()[0]


def _now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
