#!/bin/bash
# reward: SqliteQueue gained SETNX, HSETNX, LPUSH/RPUSH/LPOP/LRANGE/LLEN with correct TTL semantics
set -euo pipefail
repo="$PWD"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"
PYTHONPATH="$repo" python3 - <<'PY'
import os, time
from flow_engine.queue_store import SqliteQueue, QueueError

db = os.path.join(os.getcwd(), "q.sqlite3")
q = SqliteQueue(db)

# --- SETNX ---
assert q.call("SETNX", "k1", "v1") == "OK", "first SETNX must set"
assert q.call("SETNX", "k1", "v2") is None, "second SETNX must not overwrite"
assert q.call("GET", "k1") == "v1", "value must stay v1"
# SETNX respects expiry: an expired key can be SETNX'd again
q.call("SET", "k2", "v", "EX", 0.001)
time.sleep(0.01)
assert q.call("SETNX", "k2", "new") == "OK", "expired key must accept SETNX"
assert q.call("GET", "k2") == "new"

# --- HSETNX ---
assert q.call("HSETNX", "h1", "f1", "a") == 1, "first HSETNX sets the field"
assert q.call("HSETNX", "h1", "f1", "b") == 0, "second HSETNX must not overwrite"
assert q.call("HSETNX", "h1", "f2", "c") == 1, "a different field is new"
assert sorted(q.call("HGETALL", "h1")) == sorted(["f1", "a", "f2", "c"]), q.call("HGETALL", "h1")
# expired hash: HSETNX on an expired hash key must behave like a fresh key
q.call("HSET", "h2", "f", "v")
q.call("EXPIRE", "h2", 0.001)
time.sleep(0.01)
assert q.call("HSETNX", "h2", "f", "w") == 1, "expired hash field must be settable again"

# --- lists: LPUSH/RPUSH/LLEN/LRANGE/LPOP ---
assert q.call("LLEN", "nope") == 0, "LLEN of a missing key is 0"
assert q.call("LPUSH", "L", "b") == 1, "LPUSH b -> len 1"
assert q.call("RPUSH", "L", "c") == 2, "RPUSH c -> len 2 (Redis returns the new length)"
assert q.call("LPUSH", "L", "a") == 3, "LPUSH a -> len 3"
assert q.call("LLEN", "L") == 3
assert q.call("LRANGE", "L", 0, -1) == ["a", "b", "c"], q.call("LRANGE", "L", 0, -1)
assert q.call("LPOP", "L") == "a", "LPOP removes from the left"
assert q.call("LLEN", "L") == 2
assert q.call("LPOP", "L") == "b"
assert q.call("LPOP", "L") == "c"
assert q.call("LLEN", "L") == 0

# --- expiry on lists ---
q.call("RPUSH", "L2", "x")
q.call("EXPIRE", "L2", 0.001)
time.sleep(0.01)
assert q.call("LLEN", "L2") == 0, "expired list reads as empty"
assert q.call("LRANGE", "L2", 0, -1) == [], "expired list LRANGE is empty"

print("queue-ttl-ops: all assertions passed")
PY