"""cancel never touches the user's checkout (plan["repo"]); a remote failure cannot escape cancel()."""
import json
import subprocess

import pytest

from flow_engine import auditlog, engine, plan
from flow_engine.plangit import GitTimeout


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True).stdout


def checkout_state(repo):
    """Everything cancel must leave byte-identical in the user's checkout."""
    files = {p.name: p.read_text() for p in sorted(repo.iterdir()) if p.is_file() and p.name != ".git"}
    return {
        "porcelain": sh(repo, "git", "status", "--porcelain"),
        "head": sh(repo, "git", "rev-parse", "HEAD"),
        "cached": sh(repo, "git", "diff", "--cached"),
        "log": sh(repo, "git", "log", "--oneline"),
        "files": files,
    }


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    monkeypatch.setattr(engine, "ROOT", root)
    monkeypatch.setattr(engine, "LOGS", root / "logs")
    monkeypatch.setattr(auditlog, "AUDIT", root / "logs" / "audit.log")
    monkeypatch.setattr(plan, "_mirror", lambda *a, **k: None)  # no Redis in tests
    return root


@pytest.fixture
def dirty_repo(tmp_path):
    """Base commit, one user commit after base, an unstaged edit, a staged new file, an untracked file,
    and a pre-commit hook that always fails (a commit attempt must not change anything)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "git", "init", "-q")
    cfg = ("git", "-c", "user.name=t", "-c", "user.email=t@t")
    (repo / "a.txt").write_text("base\n")
    sh(repo, *cfg, "add", "a.txt")
    sh(repo, *cfg, "commit", "-q", "-m", "base")
    base = sh(repo, "git", "rev-parse", "HEAD").strip()
    (repo / "b.txt").write_text("user commit\n")
    sh(repo, *cfg, "add", "b.txt")
    sh(repo, *cfg, "commit", "-q", "-m", "user work")
    (repo / "a.txt").write_text("unstaged edit\n")
    (repo / "c.txt").write_text("staged new file\n")
    sh(repo, "git", "add", "c.txt")
    (repo / "u.txt").write_text("untracked\n")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    return repo, base


def make_plan_dir(home, repo, base, pid="p1", status="running"):
    d = home / "plans" / pid
    d.mkdir(parents=True)
    (d / "plan.json").write_text(json.dumps({"goal": "g", "repo": str(repo), "base": base, "steps": []}))
    (d / "state.json").write_text(json.dumps({"id": pid, "status": status, "steps": {}}))
    return d


def test_cancel_leaves_user_checkout_intact(dirty_repo, home):
    repo, base = dirty_repo
    before = checkout_state(repo)
    p = {"repo": str(repo), "base": base}
    state = {"status": "cancelled", "steps": {}}
    plan._cancel_remote(p, state, "p1")
    assert checkout_state(repo) == before


def test_cancel_full_path_keeps_checkout(dirty_repo, home):
    repo, base = dirty_repo
    make_plan_dir(home, repo, base)
    before = checkout_state(repo)
    plan.cancel("p1")
    st = json.loads((home / "plans" / "p1" / "state.json").read_text())
    assert st["status"] == "cancelled"
    assert checkout_state(repo) == before


def test_gh_timeout_does_not_escape_cancel(dirty_repo, home, monkeypatch):
    repo, base = dirty_repo
    before = checkout_state(repo)
    monkeypatch.setattr(plan.shutil, "which", lambda name: "/fake/gh")

    real_run = subprocess.run

    def hang_gh_only(cmd, *a, **k):
        if cmd and cmd[0] == "/fake/gh":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(plan.subprocess, "run", hang_gh_only)
    plan._cancel_remote({"repo": str(repo), "base": base}, {"pr": 7, "status": "cancelled"}, "p1")
    assert "plan.cancel_remote_failed" in (home / "logs" / "audit.log").read_text()
    assert checkout_state(repo) == before


def test_git_timeout_does_not_escape_cancel(dirty_repo, home, monkeypatch):
    """A PlanError (GitTimeout) raised by the remote call is recorded in the audit log, never raised out of cancel."""
    repo, base = dirty_repo
    before = checkout_state(repo)
    monkeypatch.setattr(plan.shutil, "which", lambda name: "/fake/gh")

    real_run = subprocess.run

    def timeout_gh_only(cmd, *a, **k):
        if cmd and cmd[0] == "/fake/gh":
            raise GitTimeout("git timed out")
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(plan.subprocess, "run", timeout_gh_only)
    plan._cancel_remote({"repo": str(repo), "base": base}, {"pr": 7, "status": "cancelled"}, "p1")
    log = (home / "logs" / "audit.log").read_text()
    assert "plan.cancel_remote_failed" in log and "git timed out" in log
    assert checkout_state(repo) == before
