"""BR-4 (SRS v3.0): the per-task budget pool lives in SQLite and is raised only with a reason."""

import json
import os
import sys

import pytest

from flow_engine import agents, engine, intake


@pytest.fixture
def flow_env(fake_redis, monkeypatch):
    """An isolated FLOW_HOME with a fake backend that charges a fixed cost per call."""
    monkeypatch.setenv("FLOW_BACKENDS", "claude:fake")
    monkeypatch.setenv("FLOW_GATE", "0")
    monkeypatch.setenv("FLOW_RETRIES", "2")
    return fake_redis


def _fake_call_result(monkeypatch, cost):
    """Make agents.call charge `cost` USD per attempt and succeed, so the retry loop is the only spender."""
    def call(chain, prompt, o, trace=None, sleep=None):
        trace = trace if trace is not None else []
        trace.append({"backend": "fake", "action": "call"})
        return agents.Result(True, "ok", backend="claude:fake"), cost, {}
    monkeypatch.setattr(agents, "call", call)


def test_default_cap_is_five_usd(fake_redis):
    with intake.transaction(engine.ROOT) as db:
        assert intake.task_budget(db, "", "123") == 5.0


def test_record_cost_settles_once_per_call_id(fake_redis):
    with intake.transaction(engine.ROOT) as db:
        intake.record_cost(db, "", "123", "123:1", "claude:fake", 1.5)
        intake.record_cost(db, "", "123", "123:1", "claude:fake", 1.5)  # duplicate: ignored
        intake.record_cost(db, "", "123", "123:2", "claude:fake", 2.0)
        assert intake.settled_spend(db, "", "123") == pytest.approx(3.5)


def test_execute_stops_at_waiting_approve_when_pool_is_spent(flow_env, monkeypatch):
    """The cap gates the retry loop: a gated task that keeps failing must stop once the pool is spent."""
    monkeypatch.setenv("FLOW_GATE", "1")
    monkeypatch.setattr(engine.gate, "run_gates", lambda workdir: {"ok": False, "gates": {"fake": {"ok": False}}})
    _fake_call_result(monkeypatch, cost=2.0)  # 2.0 + 2.0 + 2.0 = 6.0 > 5.0 cap
    tid = "900001"
    with intake.transaction(engine.ROOT) as db:
        intake.store(db, "", {"task_id": tid, "message": "m", "status": "queued", "timestamp": engine.now()})
    ok, rec = engine.execute(tid, "m")
    assert rec["status"] == "waiting_approve"
    assert rec["budget_usd"] == 5.0
    assert "budget pool spent" in rec["error"]
    with intake.transaction(engine.ROOT) as db:
        assert intake.settled_spend(db, "", tid) == pytest.approx(6.0)  # the in-flight attempt still counts
        assert rec["attempts"] == 3  # stopped the moment the pool was spent, not after all retries


def test_budget_pool_survives_a_resume(flow_env, monkeypatch):
    """EVAL #2: a resumed task continues the SAME pool — spent is seeded from the durable ledger,
    not reset to zero, so the $5 cap holds across resumes."""
    monkeypatch.setenv("FLOW_GATE", "0")
    _fake_call_result(monkeypatch, cost=2.0)
    tid = "900002"
    with intake.transaction(engine.ROOT) as db:
        intake.store(db, "", {"task_id": tid, "message": "m", "status": "queued", "timestamp": engine.now()})
    # first run: one attempt costs 2.0, pool now 2.0/5.0
    engine.execute(tid, "m")
    with intake.transaction(engine.ROOT) as db:
        assert intake.settled_spend(db, "", tid) == pytest.approx(2.0)
    # a resume must NOT start from zero: seed spent=2.0, so one more 2.0 attempt => 4.0, still under cap
    engine.execute(tid, "m")
    with intake.transaction(engine.ROOT) as db:
        assert intake.settled_spend(db, "", tid) == pytest.approx(4.0)


def test_budget_raise_needs_a_reason(fake_redis, capsys):
    code = engine_cli(["budget", "42", "--raise", "10"])
    assert code == 1
    out = capsys.readouterr().err
    assert "reason" in out.lower()


def test_budget_raise_with_reason_updates_the_pool(flow_env, capsys):
    assert engine_cli(["budget", "42", "--raise", "10", "--reason", "long task needs it"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["budget_usd"] == 10.0
    with intake.transaction(engine.ROOT) as db:
        assert intake.task_budget(db, "", "42") == 10.0
        assert intake.budget_raises(db, "", "42") == 1


def test_budget_query_reports_pool_and_spend(flow_env, capsys):
    with intake.transaction(engine.ROOT) as db:
        intake.record_cost(db, "", "77", "77:1", "claude:fake", 1.25)
    assert engine_cli(["budget", "77"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["budget_usd"] == 5.0 and out["spent_usd"] == pytest.approx(1.25)


def engine_cli(argv):
    from flow_engine import cli
    return cli.main(argv)
