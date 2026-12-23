import json

import pytest

from flow_engine import engine, human


def _no_run(*a):
    pytest.fail("an unapproved task must not run")


def _drop(name, text):
    engine.INCOMING.mkdir(parents=True, exist_ok=True)
    path = engine.INCOMING / name
    path.write_text(text, encoding="utf-8")
    return path


def _assert_failed(path):
    assert not path.exists()
    assert len(list((engine.INCOMING / "failed").glob(f"*_{path.name}"))) == 1


def test_raw_dropped_file_is_refused(fake_redis, monkeypatch):
    monkeypatch.setattr(engine, "execute", _no_run)
    path = _drop("123.txt", "do evil")
    engine._process(path, engine.redis())
    _assert_failed(path)


def test_unapproved_stored_task_is_refused(fake_redis, monkeypatch):
    monkeypatch.setattr(engine, "execute", _no_run)
    tid = engine.submit("x")
    path = _drop(f"{tid}.txt", "x")
    engine._process(path, engine.redis())
    _assert_failed(path)


@pytest.mark.no_human
def test_enqueue_needs_a_human(fake_redis):
    with pytest.raises(human.HumanRequired):
        engine.enqueue("x")
    assert not list(engine.INCOMING.glob("*.txt"))


def test_enqueued_task_runs(fake_redis, monkeypatch):
    monkeypatch.setattr(engine, "execute", lambda tid, msg: (True, {"attempts": 1, "cost_usd": 0}))
    tid = engine.enqueue("ok")
    path = engine.INCOMING / f"{tid}.txt"
    engine._process(path, engine.redis())
    assert len(list((engine.INCOMING / "processed").glob(f"*_{tid}.txt"))) == 1


@pytest.mark.parametrize("flag, ran", [(True, 1), (None, 0)])
def test_task_queued_by_the_redis_engine_needs_the_flag_too(fake_redis, monkeypatch, flag, ran):
    runs = []
    monkeypatch.setattr(engine, "execute", lambda *a: runs.append(a) or (True, {"attempts": 1, "cost_usd": 0}))
    fake_redis.db["task:42"] = json.dumps({"task_id": "42", "message": "x", **({"approved_by_human": flag} if flag else {})})
    engine._process(_drop("42.txt", "x"), engine.redis())
    assert len(runs) == ran
