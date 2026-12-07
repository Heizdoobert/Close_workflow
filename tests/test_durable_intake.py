import json

import pytest

from flow_engine import engine, intake
from flow_engine.resp import RedisError


def record_runs(monkeypatch):
    runs = []

    def execute(tid, message):
        runs.append((tid, message))
        return True, {"attempts": 1, "cost_usd": 0}

    monkeypatch.setattr(engine, "execute", execute)
    return runs


def test_restart_after_commit_before_file_publish(fake_redis, monkeypatch):
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise KeyboardInterrupt
        patch.setattr(intake, "publish", interrupt)
        with pytest.raises(KeyboardInterrupt):
            engine.enqueue("a queued task", "caller-model", "/original")
    tid, = [key.split(":")[1] for key in fake_redis.db if key.startswith("task:")]
    fake_redis.db.clear()
    runs = record_runs(monkeypatch)
    intake.publish(engine.ROOT, engine.INCOMING, engine.user())
    engine._process(engine.INCOMING / f"{tid}.txt", engine.redis())
    intake.publish(engine.ROOT, engine.INCOMING, engine.user())

    assert runs == [(tid, "a queued task")]
    assert not list(engine.INCOMING.glob("*.txt"))
    payload = json.loads(fake_redis.db[f"task:{tid}"])
    assert (payload["parent_model"], payload["workdir"]) == ("caller-model", "/original")


def test_script_drop_retains_identity_across_cache_and_archive_failure(fake_redis, monkeypatch):
    runs = record_runs(monkeypatch)
    engine.INCOMING.mkdir()
    path = engine.INCOMING / "from-script.txt"
    path.write_text("the message", encoding="utf-8")
    with monkeypatch.context() as patch:
        def offline(*args):
            raise RedisError("offline")
        patch.setattr(engine, "_cache_task", offline)
        engine._process(path, engine.redis())
    with intake.transaction(engine.ROOT) as db:
        tid, = db.execute("SELECT id FROM task").fetchone()
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise KeyboardInterrupt
        patch.setattr(engine.shutil, "move", interrupt)
        with pytest.raises(KeyboardInterrupt):
            engine._process(path, engine.redis())
    engine._process(path, engine.redis())
    assert runs == [(tid, "the message")]
    assert len(list((engine.INCOMING / "processed").glob("*from-script.txt"))) == 1


def test_plain_submit_is_never_dispatched_by_recovery(fake_redis):
    engine.submit("store only")
    intake.publish(engine.ROOT, engine.INCOMING, engine.user())
    assert not list(engine.INCOMING.glob("*.txt"))


def test_crashed_worker_is_not_executed_twice(fake_redis, monkeypatch):
    tid = engine.enqueue("once")
    path = engine.INCOMING / f"{tid}.txt"
    def crash(*args):
        raise KeyboardInterrupt
    monkeypatch.setattr(engine, "execute", crash)
    with pytest.raises(KeyboardInterrupt):
        engine._process(path, engine.redis())
    runs = record_runs(monkeypatch)
    engine._process(path, engine.redis())
    assert runs == []
    assert engine.status(tid)["status"] == "failed"
    assert len(list((engine.INCOMING / "failed").glob(f"*_{tid}.txt"))) == 1
