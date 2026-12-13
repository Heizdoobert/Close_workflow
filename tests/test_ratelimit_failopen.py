import json

import pytest

from flow_engine import auditlog, engine


@pytest.fixture
def log_sink(tmp_path, monkeypatch):
    log_file = tmp_path / "flow_engine.log"
    monkeypatch.setattr(engine, "LOGS", tmp_path)
    monkeypatch.setattr(engine, "LOG", log_file)
    monkeypatch.setattr(auditlog, "_warned_fail_open", False)
    monkeypatch.setenv("FLOW_RATE_LIMIT", "1")

    def lines():
        return [json.loads(x) for x in log_file.read_text(encoding="utf-8").splitlines()] if log_file.exists() else []
    return lines


def test_rate_limit_fails_open_and_logs_once_per_process(log_sink, monkeypatch):
    def dead_redis():
        raise OSError("connection refused")
    monkeypatch.setattr(engine, "redis", dead_redis)

    assert auditlog.rate_limit("alice") is True
    got = log_sink()
    assert len(got) == 1 and got[0]["event"] == "ratelimit_fail_open"
    assert got[0]["user"] == "alice" and got[0]["error"] == "OSError"

    assert auditlog.rate_limit("alice") is True
    assert len(log_sink()) == 1  # second failure: still open, no new line


def test_rate_limit_fail_open_survives_an_unwritable_log(tmp_path, monkeypatch):
    """Redis down and the log unwritable: the limiter still fails open instead of raising."""
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(engine, "LOGS", blocker)
    monkeypatch.setattr(engine, "LOG", blocker / "flow_engine.log")
    monkeypatch.setattr(auditlog, "_warned_fail_open", False)
    monkeypatch.setenv("FLOW_RATE_LIMIT", "1")

    def dead_redis():
        raise OSError("connection refused")
    monkeypatch.setattr(engine, "redis", dead_redis)

    assert auditlog.rate_limit("alice") is True
