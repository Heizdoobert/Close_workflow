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


def test_status_survives_expiry_for_completed_task(fake_redis, monkeypatch):
    from flow_engine import agents, bridge
    tid = engine.enqueue("hello")
    monkeypatch.setattr(bridge, "recall", lambda *_: "")
    monkeypatch.setattr(bridge, "learn", lambda *_: None)
    monkeypatch.setattr(agents, "call", lambda *_: (agents.Result(True, text="✓" * 1100), 0.1, {}))
    assert engine.execute(tid, "hello")[0]
    expected = engine.status(tid)
    fake_redis.db.clear()
    assert engine.status(tid) == expected
    assert expected["status"] == "done" and expected["attempts"] == "1"
    assert expected["result"] == "✓" * 1000
    monkeypatch.setenv("FLOW_USER", "other")
    assert engine.status(tid)["status"] == "unknown"


def test_legacy_status_is_imported_on_lookup(fake_redis):
    fake_redis.db["taskstate:42"] = {"status": "failed", "error": "missing file"}
    old = engine.status("42")
    fake_redis.db.clear()
    assert engine.status("42") == old


def test_history_import_is_idempotent_and_respects_namespace(fake_redis, tmp_path, monkeypatch, capsys):
    from flow_engine import cli
    log = tmp_path / "legacy.log"
    record = {"event": "exec", "task_id": "42", "ts": "2026-12-01T01:00:00+00:00", "status": "done"}
    log.write_text("\n".join(map(json.dumps, [record, dict(record, ts="2026-11-01", status="failed"),
                                            dict(record, task_id="43", user="private")])) + "\ninvalid\n")
    for _ in range(2):
        assert cli.main(["import-history", str(log)]) == 0
        assert json.loads(capsys.readouterr().out) == {"matched": 2, "skipped": 2}
        assert engine.status("42")["status"] == "done"
        assert "cost_usd" not in engine.status("42")
        assert engine.status("43")["status"] == "unknown"
    monkeypatch.setenv("FLOW_USER", "private")
    assert engine.status("42")["status"] == "unknown"


def test_pre_checkpoint_terminal_receipt_survives_redis_expiry(fake_redis, monkeypatch):
    tid = engine.enqueue("legacy delivery")
    record_runs(monkeypatch)
    engine._process(engine.INCOMING / f"{tid}.txt", engine.redis())
    fake_redis.db.clear()
    assert engine.status(tid) == {"status": "done", "result": ""}
