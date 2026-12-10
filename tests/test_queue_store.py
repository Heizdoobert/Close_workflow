"""SRS v3.0: the SQLite queue store is the default broker — it must behave like the Redis one."""

import json
import time

import pytest

from flow_engine import engine, queue_store


@pytest.fixture
def q(tmp_path):
    return queue_store.SqliteQueue(tmp_path / "queue.sqlite3")


def test_engine_defaults_to_sqlite_queue(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOW_QUEUE", "")  # empty = default path
    client = engine.redis()
    assert isinstance(client, queue_store.SqliteQueue)


def test_set_get_exists_delete(q):
    assert q.call("SET", "task:1", "payload") == "OK"
    assert q.call("GET", "task:1") == "payload"
    assert q.call("EXISTS", "task:1") == 1
    assert q.call("DEL", "task:1") == 1
    assert q.call("GET", "task:1") is None
    assert q.call("EXISTS", "task:1") == 0


def test_hash_commands(q):
    assert q.call("HSET", "taskstate:77", "status", "running", "cost", "0.5") == 2
    got = q.call("HGETALL", "taskstate:77")
    assert dict(zip(got[::2], got[1::2])) == {"status": "running", "cost": "0.5"}


def test_ttl_expires_keys(q):
    q.call("SET", "k", "v", "EX", 1)
    assert q.call("GET", "k") == "v"
    time.sleep(1.1)
    assert q.call("GET", "k") is None


def test_ttl_expires_hash_keys(q):
    """EVAL #2: an expired hash key must read as empty, like Redis — the companion TTL drives it."""
    q.call("HSET", "taskstate:9", "status", "running")
    q.call("EXPIRE", "taskstate:9", 1)
    assert q.call("HGETALL", "taskstate:9")  # alive now
    time.sleep(1.1)
    assert q.call("HGETALL", "taskstate:9") == []  # expired: empty, not stale data


def test_incr_counts_and_tracks(q):
    assert q.call("INCR", "rl:me") == 1
    assert q.call("INCR", "rl:me") == 2
    q.call("EXPIRE", "rl:me", 60)
    assert q.call("TTL", "rl:me") >= 59


def test_ping(q):
    assert q.call("PING") == "PONG"


def test_unknown_command_raises(q):
    with pytest.raises(queue_store.QueueError):
        q.call("NOSUCHCMD", "k", "v")


def test_unicode_values_survive(q):
    q.call("SET", "k", "tiếng Việt ✓\nline2")
    assert q.call("GET", "k") == "tiếng Việt ✓\nline2"


def test_submit_status_roundtrip_through_the_engine(monkeypatch, capsys, tmp_path):
    """engine.submit/enqueue/status work end-to-end on the SQLite broker (no Redis anywhere)."""
    monkeypatch.setenv("FLOW_QUEUE", "sqlite")
    monkeypatch.delenv("FLOW_EXEC", raising=False)
    from flow_engine import cli
    assert cli.main(["enqueue", "a task for the sqlite queue", "--confirm"]) == 0
    tid = capsys.readouterr().out.strip()
    assert tid and tid.isdecimal()
    assert json.loads(engine.redis().call("GET", f"task:{tid}"))["status"] == "queued"
    assert engine.status(tid)["status"] == "queued"

def test_del_clears_the_ttl_companion_row(q):
    """F4: DEL must also drop the reserved __flowttl__ companion row, otherwise a re-created
    key inherits the old (possibly still-future) expiry schedule."""
    q.call("SET", "k", "v", "EX", 60)
    assert q.call("TTL", "k") >= 59
    q.call("DEL", "k")
    q.call("SET", "k", "v2")  # no TTL this time
    assert q.call("GET", "k") == "v2"
    assert q.call("TTL", "k") == -1  # no stale expiry inherited from the deleted key
