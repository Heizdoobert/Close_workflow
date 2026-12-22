"""Plan approval against the on-disk state, the SQLite ledger and the native run lock.

Only the runner process, git and the dashboards are faked, so these tests also run on Windows."""

import json
import os
import time
from types import SimpleNamespace

import pytest

from flow_engine import cli, engine, plan


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "ROOT", tmp_path)
    monkeypatch.setattr(engine, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(engine, "LOG", tmp_path / "logs" / "flow_engine.log")
    monkeypatch.setattr(plan, "_mirror", lambda *args, **kwargs: None)
    monkeypatch.setattr(plan.auditlog, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(plan, "git", lambda *args, **kwargs: SimpleNamespace(stdout="", returncode=0))
    return tmp_path


@pytest.fixture
def launches(monkeypatch):
    """Plan ids handed to the runner; no runner process is started."""
    calls = []
    monkeypatch.setattr(plan, "spawn", calls.append)
    return calls


def _draft(pid, *, task_id="task", status="awaiting_approval", frozen=False, previous=None):
    proposal = plan.validate({"goal": "g", "repo": str(engine.ROOT), "base": "a" * 40, "steps": [{
        "id": "s", "title": "Add note", "reason": "Record results",
        "prompt": "Write note", "files": ["note.md"], "acceptance": "test -f note.md",
    }]})
    if task_id:
        proposal.update(task_id=task_id, id=pid)
    digest = plan._hash(proposal)
    state = {"id": pid, "goal": "g", "status": status, "steps": {"s": {"status": "pending"}}}
    if task_id:
        state.update(task_id=task_id, review_hash=digest)
    if frozen:
        state["plan_hash"] = digest
    folder = plan.plans_dir() / pid
    folder.mkdir(parents=True)
    (folder / "plan.json").write_text(json.dumps(proposal), encoding="utf-8")
    (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
    if task_id:
        plan._publish_version(task_id, pid, digest, previous)
    return digest


def _disk(pid):
    return json.loads((plan.plans_dir() / pid / "state.json").read_text(encoding="utf-8"))


def _age_state(pid, seconds):
    old = time.time() - seconds
    os.utime(plan.plans_dir() / pid / "state.json", (old, old))


# --- no approval on record, no run ---


@pytest.mark.parametrize("task_id", ["", "task"])
def test_reopen_of_an_expired_plan_nobody_approved_waits_for_approval(ledger, launches, task_id):
    digest = _draft("p", task_id=task_id)
    _age_state("p", 2 * 86400)
    assert plan.expire_stale_awaiting(days=1) == ["p"]
    assert plan.reopen("p") == "awaiting_approval"
    assert _disk("p")["status"] == "awaiting_approval"
    assert launches == []
    with pytest.raises(plan.PlanError):
        plan.run("p")
    assert plan.approve("p", review_hash=digest) == "started"
    assert launches == ["p"]


def test_reopen_of_an_unapproved_revision_restores_the_head_and_waits(ledger, launches):
    digest = _draft("old")
    _draft("new", previous=("old", 1, digest))
    assert plan.reopen("old") == "awaiting_approval"
    assert plan.load("old")[2]["status"] == "awaiting_approval"
    assert plan.load("new")[2]["status"] == "superseded"
    assert launches == []


def test_reopen_of_an_approved_plan_starts_the_runner(ledger, launches):
    _draft("p", status="done", frozen=True)
    assert plan.reopen("p") == "approved"
    assert launches == ["p"]


def test_reopen_of_a_plan_edited_after_its_approval_waits_for_a_new_one(ledger, launches):
    _draft("p", task_id="", status="done", frozen=True)
    path = plan.plans_dir() / "p" / "plan.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "goal": "edited"}), encoding="utf-8")
    assert plan.reopen("p") == "awaiting_approval"
    assert "plan_hash" not in _disk("p")
    assert launches == []


@pytest.mark.parametrize("task_id", ["", "task"])
@pytest.mark.parametrize("status", ["approved", "running"])
def test_run_sends_a_plan_without_an_approval_hash_back_to_the_owner(ledger, launches, monkeypatch, task_id, status):
    """What the old reopen left on disk: recover() and `flow-task run` must not execute it."""
    _draft("p", task_id=task_id, status=status)
    monkeypatch.setattr(plan, "do_step", lambda *args: pytest.fail("an unapproved step ran"))
    assert plan.run("p") == "awaiting_approval"
    assert _disk("p")["status"] == "awaiting_approval"


def test_cli_reopen_prints_the_approve_command_when_approval_is_missing(ledger, launches, capsys):
    digest = _draft("p", status="expired")
    assert cli.main(["reopen", "p", "--confirm"]) == 0
    out = capsys.readouterr().out
    assert f"flow-task approve p --hash {digest}" in out
    assert "running in the background" not in out
