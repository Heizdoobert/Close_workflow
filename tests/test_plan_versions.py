import json
import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import cli, engine, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="test_plan fake executables require POSIX")


def test_task_follows_head_and_approval_requires_reviewed_version(env, fake_redis, monkeypatch, capsys):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add a note", workdir=str(env.repo))
    started = []
    monkeypatch.setattr(plan, "spawn", started.append)

    def draft(goal):
        assert cli.main(["plan", goal, "--task", tid]) == 0
        capsys.readouterr()
        assert cli.main(["status", tid]) == 0
        return json.loads(capsys.readouterr().out)

    first = draft("add note")
    assert cli.main(["exec", tid, "bypass plan approval", "--confirm"]) == 1
    assert engine.status(tid)["status"] == "awaiting_approval"
    second = draft("add note")
    assert second["review_hash"] != first["review_hash"]
    pid = second["head_plan_id"]
    assert first["head_plan_id"] != pid
    assert second["status"] == "awaiting_approval"
    assert plan.status(first["head_plan_id"])["status"] == "superseded"
    for old_id, digest in [(first["head_plan_id"], first["review_hash"]), (pid, first["review_hash"]), (pid, "")]:
        assert cli.main(["approve", old_id, "--hash", digest, "--confirm"]) == 1
    assert not started
    assert cli.main(["approve", pid, "--hash", second["review_hash"], "--confirm"]) == 0
    assert started == [pid]
    assert engine.status(tid)["status"] == "approved"
    with pytest.raises(plan.PlanError):
        plan.create("change again", task_id=tid)


def test_edited_version_cannot_be_approved(env, fake_redis):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add note", workdir=str(env.repo))
    pid = plan.create("add note", task_id=tid)
    d, proposal, _ = plan.load(pid)
    digest = engine.status(tid)["review_hash"]
    proposal["goal"] = "changed"
    (d / "plan.json").write_text(json.dumps(proposal))
    with pytest.raises(plan.PlanError, match="hash"):
        plan.approve(pid, review_hash=digest)


def test_concurrent_replacements_publish_one_head(env, fake_redis, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add note", workdir=str(env.repo))
    original = plan.create("first", task_id=tid)
    publish = plan._publish_version
    ready = Barrier(2)

    def together(*args):
        ready.wait(timeout=10)
        return publish(*args)

    monkeypatch.setattr(plan, "_publish_version", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(plan.create, goal, task_id=tid) for goal in ("second", "other")]
    winners = [f.result() for f in futures if f.exception() is None]
    assert winners == [engine.status(tid)["head_plan_id"]]
    assert any(isinstance(f.exception(), plan.PlanError) for f in futures)
    assert plan.status(original)["status"] == "superseded"
    with pytest.raises(plan.PlanError):
        plan.run(original)


def test_approval_lock_prevents_replacement(env, fake_redis):
    env.script([step("s", files=["note.md"])], {})
    tid = engine.submit("add note", workdir=str(env.repo))
    pid = plan.create("first", task_id=tid)
    with engine.try_lock(plan.plans_dir() / pid / "run.lock"):
        with pytest.raises(plan.PlanError, match="approved or run"):
            plan.create("second", task_id=tid)
    assert engine.status(tid)["head_plan_id"] == pid


def test_linked_plan_runs_only_after_hash_approval_and_survives_restart(env, fake_redis):
    from test_plan import sh

    env.script([step("s", files=["note.md"])], {"s": {"files": {"note.md": "reviewed\n"}}})
    tid = engine.submit("write a note", workdir=str(env.repo))
    pid = plan.create("write a note", task_id=tid)
    with pytest.raises(plan.PlanError):
        plan.run(pid)
    digest = plan.status(pid)["review_hash"]
    assert plan.approve(pid, wait_for=True, review_hash=digest) == "done"
    fake_redis.db.clear()
    assert engine.status(tid)["status"] == "done"
    assert sh(env.repo, "git", "show", f"flow/{pid}:note.md") == "reviewed"
