"""SRS v3.0: an awaiting_approval plan nobody confirms for 5 minutes is auto-revised, and the
owner then chooses between reopening the old plan (same hash) and approving the new head."""

import os
import time

import pytest
from test_plan import env, step  # noqa: F401  (fixture + helper)

from flow_engine import engine, intake, plan

pytestmark = pytest.mark.skipif(os.name == "nt", reason="test_plan fake executables require POSIX")


def _age_state(env, seconds):
    """Make the newest awaiting plan look `seconds` old."""
    pd = plan.plans_dir()
    newest = max(pd.iterdir(), key=lambda d: (d / "state.json").stat().st_mtime)
    old = time.time() - seconds
    os.utime(newest / "state.json", (old, old))


def test_auto_revise_drafts_a_new_version_after_the_timeout(env, fake_redis, monkeypatch):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    assert plan.create("add note", None, None, task_id=tid)  # first draft, awaiting approval
    _age_state(env, 301)
    revised = plan.auto_revise_awaiting(seconds=300, max_per_task=2)
    assert len(revised) == 1
    old_pid, new_pid = revised[0]
    assert old_pid != new_pid
    # the old plan is superseded, the new head is awaiting approval
    assert plan.status(old_pid)["status"] == "superseded"
    assert plan.status(new_pid)["status"] == "awaiting_approval"
    # task follows the head
    assert engine.status(tid)["head_plan_id"] == new_pid


def test_auto_revise_stops_at_max_per_task(env, fake_redis, monkeypatch):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    plan.create("add note", None, None, task_id=tid)
    _age_state(env, 301)
    assert len(plan.auto_revise_awaiting(seconds=300, max_per_task=1)) == 1
    _age_state(env, 301)
    assert plan.auto_revise_awaiting(seconds=300, max_per_task=1) == []  # limit reached: left for the owner


def test_fresh_plan_is_not_revised(env, fake_redis, monkeypatch):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    plan.create("add note", None, None, task_id=tid)
    assert plan.auto_revise_awaiting(seconds=300) == []  # just drafted: owner still has time


def test_reopen_keeps_the_old_hash(env, fake_redis, monkeypatch):
    """Owner decision: an expired/reopened plan keeps its review hash, so the approve command is unchanged."""
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    pid = plan.create("add note", None, None, task_id=tid)
    head = plan.load(pid)[2]
    _age_state(env, 301)
    plan.auto_revise_awaiting(seconds=300, max_per_task=2)
    assert plan.reopen(pid) == "awaiting_approval"  # nobody approved it: reopening must not run it
    assert plan.status(pid)["status"] == "awaiting_approval"
    assert plan.load(pid)[2]["review_hash"] == head["review_hash"]

def test_failed_auto_revision_does_not_burn_the_budget(env, fake_redis, monkeypatch):
    """F7: when create() fails (planner error), the revision count must NOT be recorded —
    otherwise the owner loses revision budget with no new draft to show for it."""
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    plan.create("add note", None, None, task_id=tid)
    _age_state(env, 301)

    def boom(*a, **k):
        raise plan.PlanError("planner failed on purpose")

    monkeypatch.setattr(plan, "create", boom)
    assert plan.auto_revise_awaiting(seconds=300, max_per_task=2) == []
    # budget untouched: the plan is still awaiting and can be revised once create() works again
    with intake.transaction(engine.ROOT) as db:
        assert plan._auto_revision_count(db, engine.user(), tid) == 0
