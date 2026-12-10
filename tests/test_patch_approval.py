import sys

import pytest
from test_plan import env, sh, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import cli, patch_approval, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries and symlink fixtures require POSIX")


def candidate(env, files, content="one\n"):
    sh(env.repo, "git", "checkout", "-qb", "candidate")
    for name in files:
        target = env.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    sh(env.repo, "git", "add", "-A")
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "candidate")
    oid = sh(env.repo, "git", "rev-parse", "HEAD")
    sh(env.repo, "git", "checkout", "-q", "main")
    return oid


@pytest.mark.parametrize("files,lines,eligible", [
    (["a", "b"], 24, True), (["a"], 49, True), (["a"], 50, False), (["a", "b", "c"], 1, False),
    *[([f], 1, False) for f in ("auth.py", "payments/a", ".env.dev", "config/a", "nested/redis/a",
                                 "Flow_Engine/rule", "tests/a", "a/tests/nested", "token.py")],
])
def test_candidate_diff(env, files, lines, eligible):
    commit = candidate(env, files, "line\n" * lines)
    proposal = {"repo": str(env.repo), "base": env.main_head, "steps": [step("s", files=files)]}
    assert bool(patch_approval.inspect(proposal, commit)) == eligible


def test_drafting_candidate_waits_for_separate_cli_approval(env, monkeypatch, capsys):
    commit = candidate(env, ["note.md"])
    env.script([step("s", files=["note.md"])], {})
    started = []
    monkeypatch.setattr(plan, "spawn", started.append)

    assert cli.main(["plan", "add note", "--candidate", commit, "--confirm"]) == 0
    pid, = [p.name for p in plan.plans_dir().iterdir()]
    assert started == []
    assert plan.load(pid)[2]["status"] == "awaiting_approval"
    assert commit in capsys.readouterr().out
    assert cli.main(["approve", pid, "--confirm"]) == 0
    assert started == [pid]
    assert plan.load(pid)[2]["approved_patch"]["commit"] == commit


def test_candidate_run_uses_only_frozen_commit(env):
    files = ["note.md"]
    commit = candidate(env, files)
    env.script([step("s", files=files)], {})
    pid = plan.create("add a note")
    assert plan.approve(pid, wait_for=True, candidate=commit) == "done"
    assert sh(env.repo, "git", "rev-parse", f"flow/{pid}") == commit
    assert sh(env.repo, "git", "rev-parse", "HEAD") == env.main_head
    state = plan.load(pid)[2]
    assert state["ship"]["small"] and state["integration"]["ok"]
    assert not any(e[0] == "step-start" for e in env.calls())


def test_changed_plan_or_candidate_waits_for_user(env, monkeypatch):
    commit = candidate(env, ["note.md"])
    env.script([step("s", files=["note.md"])], {})
    pid = plan.create("add note")
    monkeypatch.setattr(plan, "spawn", lambda _: None)
    assert plan.approve(pid, candidate=commit) == "started"
    path, proposal, _ = plan.load(pid)
    proposal["steps"][0]["prompt"] = "different work"
    (path / "plan.json").write_text(plan.json.dumps(proposal))
    assert plan.run(pid) == "awaiting_approval"
    assert "approved_patch" not in plan.load(pid)[2]


def test_missing_patch_and_untrusted_acceptance(env):
    commit = candidate(env, ["note.md"])
    proposal = {"repo": str(env.repo), "base": env.main_head, "steps": [step("s", files=["note.md"], acc="bash jobs.sh")]}
    assert patch_approval.inspect(proposal, commit) is None
    assert patch_approval.inspect(proposal, "") is None


def test_binary_or_rename_out_of_protected_directory(env):
    (env.repo / "tests").mkdir()
    (env.repo / "tests" / "from").write_text("original")
    sh(env.repo, "git", "add", "-A")
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "base")
    base = sh(env.repo, "git", "rev-parse", "HEAD")
    sh(env.repo, "git", "checkout", "-qb", "move")
    sh(env.repo, "git", "mv", "tests/from", "to")
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "move")
    moved = sh(env.repo, "git", "rev-parse", "HEAD")
    sh(env.repo, "git", "checkout", "-q", "main")
    proposal = {"repo": str(env.repo), "base": base, "steps": [step("s", files=["tests/from", "to"])]}
    assert patch_approval.inspect(proposal, moved) is None
    commit = candidate(env, ["data"], "a\x00b")
    proposal["steps"] = [step("s", files=["data"])]
    assert patch_approval.inspect(proposal, commit) is None


def test_moved_base_requires_manual_approval(env, monkeypatch):
    commit = candidate(env, ["note.md"])
    env.script([step("s", files=["note.md"])], {})
    pid = plan.create("add note")
    monkeypatch.setattr(plan, "spawn", lambda _: None)
    assert plan.approve(pid, candidate=commit) == "started"
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "--allow-empty", "-qm", "new base")
    assert plan.run(pid) == "awaiting_approval"
    assert not (env.home / "plans" / pid / "wt" / "_plan").exists()


def test_symlink_rejected_even_with_an_ordinary_name(env):
    files = ["note.md"]
    (env.repo / files[0]).symlink_to("tests/rules")
    sh(env.repo, "git", "checkout", "-qb", "candidate")
    sh(env.repo, "git", "add", "-A")
    sh(env.repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "link")
    commit = sh(env.repo, "git", "rev-parse", "HEAD")
    sh(env.repo, "git", "checkout", "-q", "main")
    proposal = {"repo": str(env.repo), "base": env.main_head, "steps": [step("s", files=files)]}
    assert patch_approval.inspect(proposal, commit) is None
