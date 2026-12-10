"""SQLite-backed queue store replacing the Redis broker (SRS v3.0: "replace Redis by SQLite").

The engine talks to this store through the same call(*args) shape as resp.Redis (SET/GET/EXISTS/
HSET/HGETALL/EXPIRE/INCR/PING), so every call site keeps working unchanged. One transaction per
command; WAL mode + busy_timeout matches the Agent_system convention. TTLs are stored as absolute
expiry epochs and pruned lazily on read (the 30-day window makes eager cleanup pointless).
"""

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager


class QueueError(Exception):
    """Raised for commands the store cannot serve (unknown verb) or a corrupt store."""


# Reserved prefix for the kv companion rows that carry a hash key's TTL (see _cmd_EXPIRE/_prune).
_TTL_PREFIX = "__flowttl__:"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'str', expires_at REAL
);
CREATE INDEX IF NOT EXISTS kv_expiry ON kv(expires_at) WHERE expires_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS hashes (
    key TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY(key, field)
);
CREATE INDEX IF NOT EXISTS hashes_key ON hashes(key);
CREATE TABLE IF NOT EXISTS lists (
    key TEXT NOT NULL, rank REAL NOT NULL, value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lists_key ON lists(key, rank);
"""


@contextmanager
def _tx(db_path):
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.execute("PRAGMA busy_timeout=10000")
        # Schema DDL must run OUTSIDE the explicit transaction: sqlite3.executescript issues an
        # implicit COMMIT before running its script, which would silently end BEGIN IMMEDIATE
        # (same pitfall as EVAL #3, fixed here too). DDL is idempotent (IF NOT EXISTS).
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        yield db


class SqliteQueue:
    """Drop-in stand-in for resp.Redis over SQLite. Thread-safe through SQLite locking."""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)

    # -- internals ---------------------------------------------------------

    def _prune(self, db, key=None):
        # A key is expired when its kv companion row is past expires_at. Hash storage has no TTL of
        # its own: _cmd_EXPIRE records it under a reserved "__flowttl__<key>" row. Cleanup must
        # collect the expired hash keys BEFORE deleting the ttl rows that mark them (EVAL #2).
        # (ASCII prefix on purpose: SQLite treats a leading NUL byte as end-of-string for TEXT.)
        if key is not None:
            expired = db.execute("SELECT 1 FROM kv WHERE key=? AND expires_at IS NOT NULL AND expires_at < ?",
                                (_TTL_PREFIX + key, time.time())).fetchone()
            db.execute("DELETE FROM kv WHERE key=? AND expires_at IS NOT NULL AND expires_at < ?",
                       (key, time.time()))
            if expired:
                db.execute("DELETE FROM hashes WHERE key=?", (key,))
                db.execute("DELETE FROM lists WHERE key=?", (key,))
                db.execute("DELETE FROM kv WHERE key=?", (_TTL_PREFIX + key,))
        else:
            dead = [r[0] for r in db.execute(
                "SELECT substr(key, ?) FROM kv WHERE kind='ttl' AND expires_at IS NOT NULL AND expires_at < ?",
                (len(_TTL_PREFIX) + 1, time.time()))]
            db.execute("DELETE FROM kv WHERE expires_at IS NOT NULL AND expires_at < ?", (time.time(),))
            if dead:
                db.execute(f"DELETE FROM hashes WHERE key IN ({','.join('?' * len(dead))})", dead)
                db.execute(f"DELETE FROM lists WHERE key IN ({','.join('?' * len(dead))})", dead)

    def _ttl(self, db, key, ttl):
        db.execute("UPDATE kv SET expires_at=? WHERE key=? AND (expires_at IS NULL OR expires_at < ?)",
                   (time.time() + float(ttl), key, time.time()))

    def _live(self, db, key):
        """True when a kv row exists and has not expired."""
        row = db.execute("SELECT 1 FROM kv WHERE key=? AND (expires_at IS NULL OR expires_at >= ?)",
                         (key, time.time())).fetchone()
        return row is not None

    # -- RESP-compatible commands -------------------------------------------

    def call(self, *args):
        if not args:
            raise QueueError("empty command")
        cmd = str(args[0]).upper()
        handler = getattr(self, f"_cmd_{cmd}", None)
        if handler is None:
            raise QueueError(f"unsupported command: {cmd}")
        return handler(*args[1:])

    def _cmd_PING(self):
        return "PONG"

    def _cmd_SET(self, key, value, *rest):
        ttl = None
        for i, a in enumerate(rest):
            if str(a).upper() == "EX" and i + 1 < len(rest):
                ttl = float(rest[i + 1])
        with _tx(self.db_path) as db:
            self._prune(db, key)
            db.execute("INSERT OR REPLACE INTO kv(key, value, kind, expires_at) VALUES (?, ?, 'str', ?)",
                       (key, value if isinstance(value, str) else str(value),
                        time.time() + ttl if ttl else None))
            db.execute("DELETE FROM hashes WHERE key=?", (key,))
        return "OK"

    def _cmd_GET(self, key):
        with _tx(self.db_path) as db:
            self._prune(db, key)
            row = db.execute("SELECT value FROM kv WHERE key=? AND (expires_at IS NULL OR expires_at >= ?)",
                             (key, time.time())).fetchone()
        return row[0] if row else None

    def _cmd_EXISTS(self, key):
        with _tx(self.db_path) as db:
            return 1 if self._live(db, key) else 0

    def _cmd_HSET(self, key, *fields):
        if len(fields) % 2:
            raise QueueError("HSET needs an even number of field/value arguments")
        with _tx(self.db_path) as db:
            self._prune(db)
            for i in range(0, len(fields), 2):
                db.execute("INSERT OR REPLACE INTO hashes(key, field, value) VALUES (?, ?, ?)",
                           (key, str(fields[i]), str(fields[i + 1])))
        return len(fields) // 2

    def _cmd_HGETALL(self, key):
        with _tx(self.db_path) as db:
            self._prune(db)  # an expired hash key must read as empty, like Redis (EVAL #2)
            rows = db.execute("SELECT field, value FROM hashes WHERE key=? ORDER BY rowid", (key,)).fetchall()
        out = []
        for field, value in rows:
            out.extend((field, value))
        return out

    def _cmd_EXPIRE(self, key, ttl):
        with _tx(self.db_path) as db:
            self._prune(db)
            db.execute("UPDATE kv SET expires_at=? WHERE key=?", (time.time() + float(ttl), key))
            # hashes have no TTL row of their own: record expiry in a companion kv entry under a
            # reserved keyspace so _prune can find it without colliding with a same-named str key
            db.execute("""INSERT INTO kv(key, value, kind, expires_at) VALUES (?, '', 'ttl', ?)
                          ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at""",
                       (_TTL_PREFIX + key, time.time() + float(ttl)))
        return 1

    def _cmd_INCR(self, key):
        with _tx(self.db_path) as db:
            self._prune(db)
            row = db.execute("SELECT value FROM kv WHERE key=? AND (expires_at IS NULL OR expires_at >= ?)",
                             (key, time.time())).fetchone()
            n = int(row[0]) + 1 if row else 1
            db.execute("INSERT OR REPLACE INTO kv(key, value, kind, expires_at) VALUES (?, ?, 'str', "
                       "CASE WHEN EXISTS(SELECT 1 FROM kv WHERE key=?) THEN "
                       "(SELECT expires_at FROM kv WHERE key=?) ELSE NULL END)",
                       (key, str(n), key, key))
        return n

    def _cmd_TTL(self, key):
        with _tx(self.db_path) as db:
            row = db.execute("SELECT expires_at FROM kv WHERE key=? AND (expires_at IS NULL OR expires_at >= ?)",
                             (key, time.time())).fetchone()
            if row is None:
                return -2  # like Redis: no such key
            return -1 if row[0] is None else max(0, int(row[0] - time.time()))

    def _cmd_DEL(self, *keys):
        removed = 0
        with _tx(self.db_path) as db:
            for key in keys:
                cur = db.execute("DELETE FROM kv WHERE key=?", (key,))
                removed += cur.rowcount
                db.execute("DELETE FROM hashes WHERE key=?", (key,))
                # also drop the TTL companion row (F4): otherwise a re-created key inherits a stale expiry
                db.execute("DELETE FROM kv WHERE key=?", (_TTL_PREFIX + key,))
        return removed

    # -- bench: queue-ttl-ops ------------------------------------------------

    def _cmd_SETNX(self, key, value, *rest):
        ttl = None
        for i, a in enumerate(rest):
            if str(a).upper() == "EX" and i + 1 < len(rest):
                ttl = float(rest[i + 1])
        with _tx(self.db_path) as db:
            self._prune(db, key)
            if self._live(db, key):
                return None  # a live key is never overwritten by SETNX
            db.execute("INSERT OR REPLACE INTO kv(key, value, kind, expires_at) VALUES (?, ?, 'str', ?)",
                       (key, value if isinstance(value, str) else str(value),
                        time.time() + ttl if ttl else None))
        return "OK"

    def _cmd_HSETNX(self, key, field, value):
        with _tx(self.db_path) as db:
            self._prune(db)
            cur = db.execute("INSERT OR IGNORE INTO hashes(key, field, value) VALUES (?, ?, ?)",
                             (key, str(field), str(value)))
            return cur.rowcount  # 1 = field was new, 0 = it already existed

    def _list_items(self, db, key):
        """List members head-first: LPUSH prepends (lower rank), RPUSH appends (higher rank).
        ORDER BY rank ASC = head-first, matching Redis LRANGE 0 -1."""
        rows = db.execute("SELECT value FROM lists WHERE key=? ORDER BY rank ASC", (key,)).fetchall()
        return [r[0] for r in rows]

    def _cmd_LPUSH(self, key, *values):
        # LPUSH pushes each value to the HEAD one at a time (Redis: LPUSH k a b -> [b, a]).
        # 'rank' is a float ordering key: head insert = min_rank - 1, tail insert = max_rank + 1.
        # Reading ORDER BY rank ASC gives head-first order, matching Redis LRANGE 0 -1.
        with _tx(self.db_path) as db:
            self._prune(db, key)
            cur = db.execute("SELECT MIN(rank), MAX(rank) FROM lists WHERE key=?", (key,)).fetchone()
            head = (cur[0] if cur[0] is not None else 0.0)
            for v in values:
                head -= 1.0
                db.execute("INSERT INTO lists(key, rank, value) VALUES (?, ?, ?)", (key, head, str(v)))
        return self._cmd_LLEN(key)

    def _cmd_RPUSH(self, key, *values):
        # RPUSH appends each value to the TAIL (highest rank).
        with _tx(self.db_path) as db:
            self._prune(db, key)
            cur = db.execute("SELECT MIN(rank), MAX(rank) FROM lists WHERE key=?", (key,)).fetchone()
            tail = (cur[1] if cur[1] is not None else 0.0)
            for v in values:
                tail += 1.0
                db.execute("INSERT INTO lists(key, rank, value) VALUES (?, ?, ?)", (key, tail, str(v)))
        return self._cmd_LLEN(key)

    def _cmd_LLEN(self, key):
        with _tx(self.db_path) as db:
            self._prune(db, key)
            return db.execute("SELECT COUNT(*) FROM lists WHERE key=?", (key,)).fetchone()[0]

    def _cmd_LPOP(self, key):
        with _tx(self.db_path) as db:
            self._prune(db, key)
            row = db.execute("SELECT rank, value FROM lists WHERE key=? ORDER BY rank ASC LIMIT 1", (key,)).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM lists WHERE key=? AND rank=?", (key, row[0]))
        return row[1]

    def _cmd_LRANGE(self, key, start=0, stop=-1):
        with _tx(self.db_path) as db:
            self._prune(db, key)
            items = self._list_items(db, key)
        if stop == -1:
            stop = len(items) - 1
        return items[start:stop + 1]

    def close(self):
        pass  # connections are per-command; nothing to release