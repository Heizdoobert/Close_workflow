"""Plan approval against the on-disk state, the SQLite ledger and the native run lock.

Only the runner process, git and the dashboards are faked, so these tests also run on Windows."""

import io
import json
import os
import shutil
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from flow_engine import agents, cli, engine, intake, plan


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


def _draft(pid, *, task_id="task", status="awaiting_approval", frozen=False, previous=None, auto=False):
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
        plan._publish_version(task_id, pid, digest, previous, auto)
    return digest


def _disk(pid):
    return json.loads((plan.plans_dir() / pid / "state.json").read_text(encoding="utf-8"))


def _age_state(pid, seconds):
    old = time.time() - seconds
    os.utime(plan.plans_dir() / pid / "state.json", (old, old))


def _run_before_lock(monkeypatch, winner):
    """Run a competing command after the outer command's first read, just before it takes the lock."""
    lock = engine.try_lock

    def interleave(path):
        monkeypatch.setattr(engine, "try_lock", lock)
        winner()
        return lock(path)

    monkeypatch.setattr(engine, "try_lock", interleave)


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


def test_reopen_of_a_finished_plan_edited_after_its_approval_is_refused(ledger, launches):
    _draft("p", task_id="", status="done", frozen=True)
    path = plan.plans_dir() / "p" / "plan.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "goal": "edited"}), encoding="utf-8")
    before = _disk("p")
    with pytest.raises(plan.PlanError, match="does not match a recorded approval"):
        plan.reopen("p")  # approving it later would keep the old step results for the edited steps
    assert _disk("p") == before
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


# --- one status decision at a time: run.lock, then a fresh read ---


def test_expiry_does_not_overwrite_an_approval_that_landed_first(ledger, launches, monkeypatch):
    digest = _draft("p")
    _age_state("p", 2 * 86400)

    def approve():
        assert plan.approve("p", review_hash=digest) == "started"
        _age_state("p", 2 * 86400)  # an old mtime alone must not expire it

    _run_before_lock(monkeypatch, approve)
    assert plan.expire_stale_awaiting(days=1) == []
    assert _disk("p")["status"] == "approved"
    assert _disk("p")["plan_hash"] == digest


@pytest.mark.parametrize("command", [plan.reopen, plan.reject, plan.retry])
def test_a_locked_plan_is_refused_and_left_unchanged(ledger, launches, command):
    _draft("p", status={plan.reopen: "expired", plan.reject: "awaiting_approval", plan.retry: "failed"}[command])
    before = _disk("p")
    with engine.try_lock(plan.plans_dir() / "p" / "run.lock"):
        with pytest.raises(plan.PlanError, match="active runner or approval"):
            command("p")
    assert _disk("p") == before
    assert launches == []


def test_expiry_skips_a_locked_plan(ledger):
    _draft("p")
    _age_state("p", 2 * 86400)
    with engine.try_lock(plan.plans_dir() / "p" / "run.lock"):
        assert plan.expire_stale_awaiting(days=1) == []
    assert plan.expire_stale_awaiting(days=1) == ["p"]


def test_reject_does_not_overwrite_an_approval_that_landed_first(ledger, launches, monkeypatch):
    digest = _draft("p")
    _run_before_lock(monkeypatch, lambda: plan.approve("p", review_hash=digest))
    with pytest.raises(plan.PlanError, match="plan is approved"):
        plan.reject("p")
    assert _disk("p")["status"] == "approved"


def test_two_reopens_start_one_runner(ledger, launches, monkeypatch):
    _draft("p", status="done", frozen=True)
    _run_before_lock(monkeypatch, lambda: plan.reopen("p"))
    with pytest.raises(plan.PlanError, match="plan is approved"):
        plan.reopen("p")
    assert launches == ["p"]


def test_reopen_is_refused_while_the_current_version_is_approved_or_run(ledger, launches):
    digest = _draft("old")
    _draft("new", previous=("old", 1, digest))
    with engine.try_lock(plan.plans_dir() / "new" / "run.lock"):
        with pytest.raises(plan.PlanError, match="new, the current version, is being approved or run"):
            plan.reopen("old")
    assert plan.load("new")[2]["status"] == "awaiting_approval"  # still the head
    assert plan.load("old")[2]["status"] == "superseded"


def test_auto_revision_does_not_overwrite_a_concurrent_reopen(ledger, launches, monkeypatch):
    digest = _draft("old")
    _age_state("old", 301)

    def create(*args, **kwargs):
        _draft("new", previous=("old", 1, digest))
        assert plan.reopen("old") == "awaiting_approval"  # the owner picks the old plan before the sweep is done
        return "new"

    monkeypatch.setattr(plan, "create", create)
    assert plan.auto_revise_awaiting(seconds=300) == [("old", "new")]
    assert plan.load("old")[2]["status"] == "awaiting_approval"
    assert plan.approve("old", review_hash=digest) == "started"


def test_recover_does_not_revive_a_plan_cancelled_after_its_read(ledger, launches, monkeypatch):
    _draft("p", status="approved", frozen=True)
    _run_before_lock(monkeypatch, lambda: plan.cancel("p"))
    assert plan.recover() == []
    assert _disk("p")["status"] == "cancelled"
    assert launches == []


def test_a_reopened_version_is_not_auto_revised_and_can_be_replaced_by_hand(ledger, launches, monkeypatch):
    digest = _draft("old")
    _draft("new", previous=("old", 1, digest))
    plan.reopen("old")
    _age_state("old", 301)
    monkeypatch.setattr(plan, "create", lambda *args, **kwargs: pytest.fail("paid for a draft the owner did not want"))
    assert plan.auto_revise_awaiting(seconds=300) == []
    _draft("third", previous=("old", 1, digest))  # revision 2 is taken by "new"
    assert plan.load("third")[2]["revision"] == 3


@pytest.mark.parametrize("command, status", [(plan.cancel, "approved"), (plan.retry, "failed")])
def test_a_plan_that_finished_before_the_lock_keeps_its_result(ledger, launches, monkeypatch, command, status):
    _draft("p", status=status, frozen=True)

    def finish():
        path = plan.plans_dir() / "p" / "state.json"
        path.write_text(json.dumps({**_disk("p"), "status": "done"}), encoding="utf-8")

    _run_before_lock(monkeypatch, finish)
    with pytest.raises(plan.PlanError, match="plan is done"):
        command("p")
    assert _disk("p")["status"] == "done"
    assert launches == []


def test_a_runner_outlasts_a_short_lock_and_gives_up_on_a_long_one(ledger, monkeypatch):
    _draft("p")
    lock = engine.try_lock(plan.plans_dir() / "p" / "run.lock")
    monkeypatch.setattr(plan, "LOCK_WAIT_S", 0)
    assert plan.run("p") == "already running"
    monkeypatch.setattr(plan, "LOCK_WAIT_S", 5)
    monkeypatch.setattr(plan.time, "sleep", lambda _: lock.close())
    with pytest.raises(plan.PlanError):  # it got the lock and read the state: awaiting approval
        plan.run("p")


# --- the approval ledger ---


def _rows(kind, task_id="task"):
    with intake.transaction(engine.ROOT) as db:
        return db.execute("SELECT plan_id, reason, amount_usd FROM approval WHERE namespace=? AND task_id=? AND kind=? ORDER BY rowid",
                          (engine.user(), task_id, kind)).fetchall()


def _break_ledger(broken=True):
    with intake.transaction(engine.ROOT) as db:
        db.execute("CREATE TRIGGER reject BEFORE INSERT ON approval BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END"
                   if broken else "DROP TRIGGER reject")


@pytest.mark.parametrize("task_id", ["", "task"])
def test_approve_writes_one_row_before_the_runner_starts(ledger, monkeypatch, task_id):
    digest = _draft("p", task_id=task_id)
    seen = []
    monkeypatch.setattr(plan, "spawn", lambda pid: seen.append(_rows("plan_approve", task_id)))
    assert plan.approve("p", review_hash=digest) == "started"
    with pytest.raises(plan.PlanError, match="plan is approved"):
        plan.approve("p", review_hash=digest)
    assert seen == [[("p", f"plan hash: {digest}", None)]]
    assert _rows("plan_approve", task_id) == seen[0]


def test_a_refused_approval_writes_no_row(ledger, launches):
    _draft("p")
    with pytest.raises(plan.PlanError, match="review hash"):
        plan.approve("p", review_hash="wrong")
    assert _rows("plan_approve") == []


def test_no_ledger_no_approval(ledger, launches, capsys):
    digest = _draft("p")
    _break_ledger()
    assert cli.main(["approve", "p", "--hash", digest, "--confirm"]) == 1
    assert "ledger unavailable" in capsys.readouterr().err
    assert _disk("p")["status"] == "awaiting_approval"
    assert launches == []
    _break_ledger(False)
    assert cli.main(["approve", "p", "--hash", digest, "--confirm"]) == 0
    assert launches == ["p"]
    assert len(_rows("plan_approve")) == 1


def test_no_ledger_no_reopen_and_the_head_stays(ledger, launches):
    digest = _draft("old", status="awaiting_approval")
    _draft("new", previous=("old", 1, digest))
    before = _disk("old")
    _break_ledger()
    with pytest.raises(sqlite3.Error, match="ledger unavailable"):
        plan.reopen("old")
    assert _disk("old") == before  # load() derives the status from the head, so check the file itself
    assert plan.load("new")[2]["status"] == "awaiting_approval"
    assert plan.load("old")[2]["status"] == "superseded"


@pytest.mark.parametrize("frozen", [True, False])
def test_reopen_writes_one_row(ledger, launches, frozen):
    digest = _draft("p", status="expired", frozen=frozen)
    plan.reopen("p")
    assert _rows("plan_reopen") == [("p", f"plan hash: {digest}", None)]
    assert _rows("plan_approve") == []  # reopening is not an approval


def test_auto_revision_row_names_both_plans(ledger, monkeypatch):
    digest = _draft("old")
    _age_state("old", 301)
    monkeypatch.setattr(plan, "create", lambda *args, auto_revision, **kwargs: _draft("new", previous=("old", 1, digest), auto=auto_revision) and "new")
    _break_ledger()
    assert plan.auto_revise_awaiting(seconds=300) == []  # no row, no new head, and the listener survives
    assert plan.load("old")[2]["status"] == "awaiting_approval"
    _break_ledger(False)
    shutil.rmtree(plan.plans_dir() / "new")
    assert plan.auto_revise_awaiting(seconds=300) == [("old", "new")]
    assert _rows("plan_auto_revise") == [("new", "replaces old", None)]


def test_a_runner_that_cannot_start_is_a_plan_error_and_keeps_the_approval(ledger, monkeypatch, capsys):
    digest = _draft("p")

    def fail(*args, **kwargs):
        raise OSError("no more processes")

    monkeypatch.setattr(plan.subprocess, "Popen", fail)
    assert cli.main(["approve", "p", "--hash", digest, "--confirm"]) == 1
    err = capsys.readouterr().err
    assert "no more processes" in err and "flow-task run p" in err and "Redis" not in err
    assert _disk("p")["status"] == "approved"
    assert len(_rows("plan_approve")) == 1


def test_route_confirmation_is_recorded(ledger, capsys):
    assert cli.main(["route", "plan a feature", "--confirm"]) == 0
    models = sorted({d.model for d in cli.orchestrator.route_and_export("plan a feature")[0]})
    assert models and _rows("route_confirm", "") == [(None, f"approved route models: {', '.join(models)}", None)]


def test_refused_route_is_not_recorded(ledger, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["route", "plan a feature"]) == 1
    assert _rows("route_confirm", "") == []


@pytest.fixture
def confirm_model(monkeypatch):
    answers = io.StringIO("y\n")
    monkeypatch.setattr(answers, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", answers)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("FLOW_CONFIRM_MODEL", "1")


def test_model_confirmation_is_recorded_once_across_its_retries(ledger, confirm_model, monkeypatch):
    monkeypatch.setenv("FLOW_API_RETRIES", "1")
    replies = iter([agents.Result(False, transient=True), agents.Result(True, text="done")])
    monkeypatch.setitem(agents.BACKENDS, "claude", lambda *_: next(replies))
    assert agents.call(["claude:sonnet"], "task", agents.Opts(), sleep=lambda _: None)[0].ok
    assert _rows("model_confirm", "") == [(None, "approved model claude:sonnet", None)]


def test_no_ledger_no_model_call(ledger, confirm_model, monkeypatch):
    _break_ledger()
    monkeypatch.setitem(agents.BACKENDS, "claude", lambda *_: pytest.fail("dispatched"))
    result, spent, _ = agents.call(["claude:sonnet"], "task", agents.Opts())
    assert not result.ok and "ledger unavailable" in result.error and spent == 0


# --- budget raises ---


def _raise(amount, reason="why", actor="owner"):
    with intake.transaction(engine.ROOT) as db:
        return intake.raise_budget(db, engine.user(), "task", reason, amount, actor=actor)


def test_repeating_the_latest_raise_adds_no_row(ledger):
    first = _raise(12)
    assert _raise(12) == first
    assert _raise(12, "another reason") != first
    assert _raise(12, "another reason", actor="someone else") != first
    assert _raise(12) != first  # no longer the latest decision, so a new one
    assert [row[1] for row in _rows("budget_raise")] == ["why", "another reason", "another reason", "why"]


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), float("-inf"), 0, -1])
def test_a_raise_needs_a_finite_positive_amount(ledger, amount):
    with pytest.raises(ValueError, match="finite positive"):
        _raise(amount)
    assert _rows("budget_raise") == []


def test_a_raise_cannot_lower_the_cap(ledger):
    with pytest.raises(ValueError, match=r"current cap is \$5"):
        _raise(4)  # below the default cap
    _raise(20)
    with pytest.raises(ValueError, match=r"current cap is \$20"):
        _raise(12)
    with intake.transaction(engine.ROOT) as db:
        assert intake.task_budget(db, engine.user(), "task") == 20
