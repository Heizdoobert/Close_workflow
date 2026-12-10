"""SRS v3.0 Part 3 Q6: resume/diagnose finds the blocked reason itself."""

import json

import pytest

from flow_engine import engine, intake, plan


def _save(tid, **fields):
    with intake.transaction(engine.ROOT) as db:
        intake.save_status(db, "", tid, fields, "worker")


def test_diagnose_budget_block(fake_redis):
    _save("1", status="waiting_approve", error="budget pool spent: $5.00 >= cap")
    out = "\n".join(plan.diagnose("1"))
    assert "budget" in out.lower()
    assert "flow-task budget 1 --raise" in out


def test_diagnose_failed_with_error(fake_redis):
    _save("2", status="failed", error="ValueError: bad input")
    out = "\n".join(plan.diagnose("2"))
    assert "bad input" in out


def test_diagnose_done_is_quiet(fake_redis):
    _save("3", status="done")
    out = "\n".join(plan.diagnose("3"))
    assert "nothing" in out.lower()


def test_diagnose_unknown_task(fake_redis):
    out = "\n".join(plan.diagnose("999999"))
    assert "status=unknown" in out or "unknown" in out.lower()


def test_diagnose_redacts_secrets_in_error(fake_redis):
    """EVAL #5: an error string that echoes a credential must be masked before it is shown."""
    _save("5", status="failed", error="auth failed: api key sk-ant-abcdef1234567890 rejected")
    out = "\n".join(plan.diagnose("5"))
    assert "sk-ant-abcdef1234567890" not in out
    assert "REDACTED" in out