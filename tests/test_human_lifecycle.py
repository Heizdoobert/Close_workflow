import pytest

import flow_engine.plan.lifecycle as lc
from flow_engine import human, plan


def _no_load(*a, **k):
    pytest.fail("state must not be loaded")


@pytest.mark.no_human
def test_approve_refused_without_grant(monkeypatch):
    monkeypatch.setattr(lc, "load", _no_load)
    with pytest.raises(human.HumanRequired):
        plan.approve("x")


@pytest.mark.no_human
def test_retry_refused_without_grant(monkeypatch):
    monkeypatch.setattr(lc, "load", _no_load)
    with pytest.raises(human.HumanRequired):
        plan.retry("x")


def test_guard_passes_under_default_grant(monkeypatch):
    def boom(*a, **k):
        raise plan.PlanError("nope")

    monkeypatch.setattr(lc, "load", boom)
    with pytest.raises(plan.PlanError):
        plan.approve("x")
