"""Step worktrees live outside the engine tree (claude -p loads every CLAUDE.md above its cwd), and every consumer
finds them there, or at the legacy plans/<pid>/wt of plans created before the move."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from flow_engine import engine, plan, planbase, plangit, sandbox


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def has_ref(repo, ref):
    return subprocess.run(["git", "rev-parse", "--verify", "-q", ref], cwd=repo, capture_output=True).returncode == 0


def inside(p, root):
    return p == root or root in p.parents


@pytest.fixture
def xdg(tmp_path_factory, monkeypatch):
    """Per test cache root, outside tmp_path so it never sits under an engine ROOT that a test points at tmp_path."""
    base = tmp_path_factory.mktemp("xdg")
    monkeypatch.setenv("XDG_CACHE_HOME", str(base))
    return base / "flow" / "wt"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "ROOT", tmp_path / "engine")
    (tmp_path / "engine").mkdir()
    return tmp_path / "engine"


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "git", "init", "-q")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    return r


def make_plan(home, repo, pid, status, steps=("s1", "s2"), root=None, legacy=False, finished="2020-01-01T00:00:00+00:00"):
    """root: where the worktrees really are (pinned in state.json as wt_root). legacy=True puts them in plans/<pid>/wt, as before the move."""
    d = home / "plans" / pid
    d.mkdir(parents=True)
    base = sh(repo, "git", "rev-parse", "HEAD")
    pj = {"goal": "g", "repo": str(repo), "base": base, "steps": [
        {"id": s, "title": "t", "reason": "r", "prompt": "p", "deps": [], "files": [f"{s}.py"], "acceptance": "true"} for s in steps]}
    st = {"id": pid, "status": status, "goal": "g", "steps": {s: {"status": "done"} for s in steps}, "finished": finished}
    (d / "plan.json").write_text(json.dumps(pj))
    (d / "state.json").write_text(json.dumps(st))
    if legacy:
        root = d / "wt"
    elif root is None:
        return d
    else:
        st["wt_root"] = str(root)
        (d / "state.json").write_text(json.dumps(st))
    root.mkdir(parents=True, exist_ok=True)
    for s in steps:
        sh(repo, "git", "worktree", "add", "-q", "-b", f"flowstep/{pid}/{s}", str(root / s), base)
    sh(repo, "git", "worktree", "add", "-q", "-b", f"flow/{pid}", str(root / "_plan"), base)
    return d


def test_new_root_is_outside_the_engine_tree_and_the_target_repo(home, repo, xdg):
    root = plan.wt_root(home / "plans" / "p1", {}, repo)

    assert root == xdg / plan._engine_tag() / "p1"
    assert not inside(root, home) and not inside(root, repo)
    # no ancestor of the worktree is the engine root or inside it, so no engine CLAUDE.md is in claude's ancestor chain
    assert not any(a == home or home in a.parents for a in root.parents)


def test_xdg_cache_home_is_used_only_when_absolute(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    assert plan.wt_base() == Path.home() / ".cache" / "flow" / "wt"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c"))
    assert plan.wt_base() == tmp_path / "c" / "flow" / "wt"


def test_root_inside_engine_or_repo_falls_back_outside_both(home, repo, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "cache"))
    root = plan.wt_root(home / "plans" / "p1", {}, repo)
    assert not inside(root, home) and not inside(root, repo)

    monkeypatch.setenv("XDG_CACHE_HOME", str(repo / "cache"))
    root = plan.wt_root(home / "plans" / "p1", {}, repo)
    assert not inside(root, home) and not inside(root, repo)


def test_pinned_and_legacy_roots_win_over_the_default(home, repo, xdg):
    d = home / "plans" / "p1"
    (d / "wt").mkdir(parents=True)
    assert plan.wt_root(d, {}, repo) == d / "wt"  # a legacy plan keeps where its worktrees are
    assert plan.wt_root(d, {"wt_root": str(xdg / plan._engine_tag() / "p1")}, repo) == xdg / plan._engine_tag() / "p1"  # pinned in state.json


def test_ctx_pins_the_root_once_and_keeps_legacy_plans_in_place(home, repo, xdg):
    d_new = home / "plans" / "pnew"
    d_new.mkdir(parents=True)
    st_new = {"id": "pnew", "status": "approved", "steps": {}}
    ctx = plan.Ctx("pnew", d_new, {"repo": str(repo), "steps": []}, st_new)
    assert ctx.wt == xdg / plan._engine_tag() / "pnew" and ctx.plan_wt == ctx.wt / "_plan"
    assert st_new["wt_root"] == str(ctx.wt)

    d_old = make_plan(home, repo, "pold", "approved", legacy=True)
    st_old = json.loads((d_old / "state.json").read_text())
    ctx = plan.Ctx("pold", d_old, json.loads((d_old / "plan.json").read_text()), st_old)
    assert ctx.wt == d_old / "wt" and st_old["wt_root"] == str(d_old / "wt")


def test_clean_removes_the_new_location_and_its_empty_plan_dir(home, repo, xdg):
    d = make_plan(home, repo, "pdone", "done", root=xdg / plan._engine_tag() / "pdone")
    (d / "report.md").write_text("report")

    out = plan.clean()

    assert not (xdg / plan._engine_tag() / "pdone").exists()
    assert not has_ref(repo, "refs/heads/flowstep/pdone/s1") and not has_ref(repo, "refs/heads/flowstep/pdone/s2")
    assert has_ref(repo, "refs/heads/flow/pdone")
    assert "pdone: worktree wt/s1" in out
    assert {p.name for p in d.iterdir()} >= {"plan.json", "state.json", "report.md"}


def test_clean_still_removes_legacy_worktrees(home, repo, xdg):
    d = make_plan(home, repo, "pold", "failed", legacy=True)

    plan.clean()

    assert not (d / "wt").exists() and not has_ref(repo, "refs/heads/flowstep/pold/s1")


def test_clean_never_touches_a_running_plan_at_the_new_location(home, repo, xdg):
    make_plan(home, repo, "plive", "running", root=xdg / plan._engine_tag() / "plive")

    assert plan.clean() == []
    assert (xdg / plan._engine_tag() / "plive" / "s1").is_dir() and has_ref(repo, "refs/heads/flowstep/plive/s1")


def test_recover_resumes_a_legacy_plan_and_keeps_its_location(home, repo, xdg, monkeypatch):
    spawned = []
    monkeypatch.setattr(plan, "spawn", spawned.append)
    monkeypatch.setenv("FLOW_STALE", "1")
    d = make_plan(home, repo, "pdead", "running", legacy=True)
    st = json.loads((d / "state.json").read_text())
    st["heartbeat"] = time.time() - 1000
    (d / "state.json").write_text(json.dumps(st))

    out = plan.recover()

    assert spawned == ["pdead"] and out and out[0].startswith("resumed pdead")
    assert (d / "wt" / "s1").is_dir()  # not moved: the resumed runner pins plans/<pid>/wt


def test_abuse_pin_at_a_user_repo_parent_deletes_nothing(home, repo, xdg, tmp_path):
    """Evaluator scenario: a tampered pin names <X>/<pid> where a user repo lives under <X>/<pid>/myproject."""
    victim = tmp_path / "ptrap"
    user = victim / "myproject"
    user.mkdir(parents=True)
    sh(user, "git", "init", "-q")
    sh(user, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "b")
    (user / "IMPORTANT.txt").write_text("user work")
    d = make_plan(home, repo, "ptrap", "done")
    pj = json.loads((d / "plan.json").read_text())
    pj["repo"] = str(user)
    (d / "plan.json").write_text(json.dumps(pj))
    st = json.loads((d / "state.json").read_text())
    st["wt_root"] = str(victim)
    (d / "state.json").write_text(json.dumps(st))

    plan.discard_worktrees(d)

    assert (user / "IMPORTANT.txt").read_text() == "user work" and (user / ".git").exists()


def test_user_repo_inside_an_allowed_root_survives_discard(home, repo, xdg, tmp_path):
    root = xdg / plan._engine_tag() / "pinside"
    d = make_plan(home, repo, "pinside", "done", root=root)
    user = root / "myproject"  # not a worktree of the plan's repo and not named after a step: not ours
    user.mkdir()
    sh(user, "git", "init", "-q")
    (user / "IMPORTANT.txt").write_text("user work")
    pj = json.loads((d / "plan.json").read_text())
    pj["repo"] = str(user)
    (d / "plan.json").write_text(json.dumps(pj))

    plan.discard_worktrees(d)

    assert (user / "IMPORTANT.txt").read_text() == "user work"
    # the step worktrees belong to the original repo, not to the repo now named in plan.json: their .git files name another
    # repo's worktrees dir, so they are left and logged rather than rmtree'd
    assert (root / "s1").exists() and (root / "_plan").exists()
    assert root.is_dir()  # not empty: the root stays, so the parent is kept too


def test_stray_file_in_an_allowed_root_is_left_and_logged(home, repo, xdg):
    root = xdg / plan._engine_tag() / "pstray"
    d = make_plan(home, repo, "pstray", "done", root=root)
    (root / "stray.txt").write_text("not a worktree")

    plan.discard_worktrees(d)

    assert (root / "stray.txt").read_text() == "not a worktree"
    assert "wt_leftover" in (engine.LOG.read_text() if engine.LOG.exists() else "")


def test_empty_tag_dir_is_removed_after_discard(home, repo, xdg):
    d = make_plan(home, repo, "ptag", "done", root=xdg / plan._engine_tag() / "ptag")

    plan.discard_worktrees(d)

    assert not (xdg / plan._engine_tag()).exists()


def test_discard_worktrees_removes_both_locations(home, repo, xdg):
    new = make_plan(home, repo, "pnew", "done", root=xdg / plan._engine_tag() / "pnew")
    old = make_plan(home, repo, "pold", "done", legacy=True)

    plan.discard_worktrees(new)
    plan.discard_worktrees(old)

    assert not (xdg / plan._engine_tag() / "pnew").exists() and not (old / "wt").exists()


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")
def test_sandbox_binds_a_worktree_at_the_new_location_writable(xdg):
    wt = xdg / plan._engine_tag() / "p1" / "s1"
    wt.mkdir(parents=True)
    cmd = sandbox.wrap(["true"], str(wt))
    pairs = list(zip(cmd, cmd[1:]))
    assert ("--bind", str(wt.resolve())) in pairs  # the step's own worktree is the writable path
    assert cmd[cmd.index("--ro-bind") + 1:cmd.index("--ro-bind") + 3] == ["/", "/"]


def test_report_names_the_pinned_worktree_root(home, repo, xdg):
    make_plan(home, repo, "prep", "done", root=xdg / plan._engine_tag() / "prep")

    text = (plan.report("prep")).read_text(encoding="utf-8")

    assert f"git worktree remove {xdg / plan._engine_tag() / 'prep' / '_plan'}" in text
    assert "plans/prep/wt" not in text  # the real root, not the legacy path the report used to print


def test_tampered_pinned_root_is_ignored_and_nothing_outside_is_deleted(home, repo, xdg, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    d = make_plan(home, repo, "ptamper", "done", root=xdg / plan._engine_tag() / "ptamper")
    st = json.loads((d / "state.json").read_text())
    for bad in ("/", str(victim), str(xdg / plan._engine_tag() / "other")):
        st["wt_root"] = bad
        (d / "state.json").write_text(json.dumps(st))
        assert Path(bad) not in plan.wt_dirs(d, st)  # rejected, and never handed to rmtree
        try:
            got = plan.wt_root(d, st, repo)
        except plan.PlanError:  # the default dir exists (make_plan made it): refusing is fine, using the tampered value is not
            got = None
        assert got != Path(bad)

    st["wt_root"] = str(victim)
    (d / "state.json").write_text(json.dumps(st))
    plan.discard_worktrees(d)

    assert (victim / "keep.txt").read_text() == "keep"
    events = (engine.LOG.read_text() if engine.LOG.exists() else "")
    assert "wt_root_ignored" in events


def test_resume_without_a_pin_takes_the_existing_default_dir(home, repo, xdg):
    # a crash between Ctx() and the first save left the dir but no wt_root: the plan must still resume there
    existing = xdg / plan._engine_tag() / "pshared"
    existing.mkdir(parents=True)

    assert plan.wt_root(home / "plans" / "pshared", {}, repo) == existing


def test_two_engine_trees_never_share_a_worktree_root(home, repo, xdg, tmp_path, monkeypatch):
    other = tmp_path / "other-engine"
    other.mkdir()
    a = plan.wt_root(home / "plans" / "psame", {}, repo)
    monkeypatch.setattr(engine, "ROOT", other)
    b = plan.wt_root(other / "plans" / "psame", {}, repo)

    assert a != b and a.name == b.name == "psame"


def test_pin_is_persisted_before_any_worktree_is_made(home, repo, xdg):
    d = make_plan(home, repo, "ppin", "approved")  # no worktrees yet
    st = json.loads((d / "state.json").read_text())
    ctx = plan.Ctx("ppin", d, json.loads((d / "plan.json").read_text()), st)
    ctx.save()  # what run() does right after building Ctx, before mkdir

    assert json.loads((d / "state.json").read_text())["wt_root"] == str(xdg / plan._engine_tag() / "ppin")


def test_pin_from_a_moved_cache_is_ignored_and_its_old_worktrees_are_not_deleted(home, repo, xdg, tmp_path, monkeypatch):
    d = make_plan(home, repo, "pmoved", "done", root=xdg / plan._engine_tag() / "pmoved")
    moved = tmp_path / "moved-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(moved))  # XDG changed after the run: the old pin is not an allowed place any more

    st = json.loads((d / "state.json").read_text())
    assert plan.wt_root(d, st, repo) == moved / "flow" / "wt" / plan._engine_tag() / "pmoved"
    plan.discard_worktrees(d)
    assert (xdg / plan._engine_tag() / "pmoved" / "s1").is_dir()  # left alone (orphaned, not deleted): never an unallowed rmtree


def test_moved_cache_without_worktrees_under_the_pin_is_still_ignored(home, repo, xdg, tmp_path):
    d = make_plan(home, repo, "pgone", "done")
    fake = tmp_path / "elsewhere" / "pgone"
    st = {"wt_root": str(fake)}

    assert fake not in plan.wt_dirs(d, st)


def test_nul_and_relative_pins_are_ignored_not_raised(home, repo, xdg):
    d = make_plan(home, repo, "pbad", "done", root=xdg / plan._engine_tag() / "pbad")

    for bad in ("\u0000", "rel/pbad", "a\u0000/pbad"):
        st = {"wt_root": bad}
        assert plan._pinned_root(d, st) is None
        assert Path(bad) not in plan.wt_dirs(d, st)


def test_non_dict_state_is_treated_as_empty(home, repo, xdg):
    d = make_plan(home, repo, "plist", "done", root=xdg / plan._engine_tag() / "plist")
    (d / "state.json").write_text("[1, 2]")

    assert plan.wt_root(d, [1, 2], repo) == xdg / plan._engine_tag() / "plist"
    plan.discard_worktrees(d)  # must not raise
    assert not (xdg / plan._engine_tag() / "plist").exists()


def test_discard_prunes_the_plan_repo(home, repo, xdg):
    d = make_plan(home, repo, "pprune", "done", root=xdg / plan._engine_tag() / "pprune")

    plan.discard_worktrees(d)

    assert str(xdg / plan._engine_tag() / "pprune") not in sh(repo, "git", "worktree", "list", "--porcelain")


def test_cleanup_continues_past_a_plan_whose_pin_cannot_be_used(home, repo, xdg, monkeypatch):
    from flow_engine import cleanup

    monkeypatch.setattr(engine, "LOGS", home / "logs")
    bad = make_plan(home, repo, "pbad2", "done")
    st = json.loads((bad / "state.json").read_text())
    st["wt_root"] = "\u0000"
    (bad / "state.json").write_text(json.dumps(st))
    old = time.time() - 40 * 86400
    os.utime(bad, (old, old))
    good = make_plan(home, repo, "pgood", "done", root=xdg / plan._engine_tag() / "pgood")
    os.utime(good, (old, old))

    cleanup.run(apply=True)  # must not raise

    assert not (home / "plans" / "pgood").exists() and not (xdg / plan._engine_tag() / "pgood").exists()


def test_cleanup_archive_also_discards_the_plan_worktrees(home, repo, xdg, monkeypatch):
    from flow_engine import cleanup

    monkeypatch.setattr(engine, "LOGS", home / "logs")  # never archive the real logs dir
    d = make_plan(home, repo, "pold", "done", root=xdg / plan._engine_tag() / "pold")
    old = time.time() - 40 * 86400
    os.utime(d, (old, old))

    cleanup.run(apply=True)

    assert not (xdg / plan._engine_tag() / "pold").exists()
    assert not (home / "plans" / "pold").exists() and list((home / "plans_archive").glob("plans-*.tar.gz"))


def test_pin_through_a_symlinked_root_deletes_nothing(home, repo, xdg, tmp_path):
    """R2: the allowed root is a symlink on disk to a user dir; a pin <root>/x/.. resolves into that dir. Refused, nothing deleted."""
    userdir = tmp_path / "userdir"
    (userdir / "x").mkdir(parents=True)
    (userdir / "s1").mkdir()
    (userdir / "s1" / "precious.txt").write_text("keep")
    link = xdg / plan._engine_tag() / "pL"
    link.parent.mkdir(parents=True)
    link.symlink_to(userdir)
    d = make_plan(home, repo, "pL", "done")
    st = json.loads((d / "state.json").read_text())
    st["wt_root"] = str(link / "x" / "..")
    (d / "state.json").write_text(json.dumps(st))

    assert plan._pinned_root(d, st) is None
    plan.discard_worktrees(d)

    assert (userdir / "s1" / "precious.txt").read_text() == "keep"


def test_symlinked_default_root_is_never_descended(home, repo, xdg, tmp_path):
    """A symlink where the default root should be (no pin): discard does not follow it into the user dir."""
    userdir = tmp_path / "userdir"
    (userdir / "s1").mkdir(parents=True)
    (userdir / "s1" / "precious.txt").write_text("keep")
    link = xdg / plan._engine_tag() / "pS"
    link.parent.mkdir(parents=True)
    link.symlink_to(userdir)
    d = make_plan(home, repo, "pS", "done")

    plan.discard_worktrees(d)

    assert (userdir / "s1" / "precious.txt").read_text() == "keep" and link.is_symlink()


def test_plain_dir_named_after_a_step_is_left_and_logged(home, repo, xdg):
    """R4: a real dir named s2 under the root (no .git) is not a worktree of this plan: kept, logged."""
    root = xdg / plan._engine_tag() / "pR"
    d = make_plan(home, repo, "pR", "done", root=root)
    sh(repo, "git", "worktree", "remove", "--force", str(root / "s2"))
    (root / "s2").mkdir()
    (root / "s2" / "precious.txt").write_text("user")

    plan.discard_worktrees(d)

    assert (root / "s2" / "precious.txt").read_text() == "user"
    assert "wt_leftover" in (engine.LOG.read_text() if engine.LOG.exists() else "")


def test_user_repo_at_a_step_name_is_left_alone(home, repo, xdg):
    """R5: the plan's repo is a user repo (.git dir) sitting at <root>/s1. It is never removed."""
    root = xdg / plan._engine_tag() / "pM"
    d = make_plan(home, repo, "pM", "done", root=root)
    sh(repo, "git", "worktree", "remove", "--force", str(root / "s1"))
    user = root / "s1"
    user.mkdir()
    sh(user, "git", "init", "-q")
    (user / "IMPORTANT.txt").write_text("user work")
    pj = json.loads((d / "plan.json").read_text())
    pj["repo"] = str(user)
    (d / "plan.json").write_text(json.dumps(pj))

    plan.discard_worktrees(d)

    assert (user / "IMPORTANT.txt").read_text() == "user work" and (user / ".git").is_dir()


def _forged(child, git_text):
    """A dir a user (or an attacker) put where a step worktree would be: a .git file that git never wrote, plus a file to keep."""
    child.mkdir(parents=True)
    (child / ".git").write_text(git_text)
    (child / "precious.txt").write_text("keep")


def test_forged_git_file_under_root_is_left_and_logged(home, repo, xdg, monkeypatch):
    """A1: an unlisted dir at <root>/s1 whose .git file points at nowhere is not rmtree'd; it is logged as a leftover."""
    root = xdg / plan._engine_tag() / "pF"
    d = make_plan(home, repo, "pF", "done", root=root)
    sh(repo, "git", "worktree", "remove", "--force", str(root / "s1"))
    _forged(root / "s1", "gitdir: /nowhere\n")
    logged = []
    monkeypatch.setattr(engine, "log", lambda line: logged.append(line))

    plan.discard_worktrees(d)

    assert (root / "s1" / "precious.txt").exists()
    assert any("wt_leftover" in line for line in logged)


def test_forged_git_file_under_a_symlinked_tag_dir_deletes_nothing(home, repo, xdg, tmp_path):
    """A2b, fix 3: the tag dir is a symlink to a user dir (the check is leaf-only, so the parent link is followed),
    and a step-named dir in it has a forged .git file. The forged .git must not let discard rmtree it."""
    user = tmp_path / "userdir"
    xdg.mkdir(parents=True)
    user.mkdir()
    (xdg / plan._engine_tag()).symlink_to(user)
    d = make_plan(home, repo, "pT", "done")  # no pin, no real worktrees: only the forged dir is there
    _forged(user / "pT" / "s1", "gitdir: /x\n")

    plan.discard_worktrees(d)

    assert (user / "pT" / "s1" / "precious.txt").exists()


def test_symlinked_default_root_is_skipped_and_the_next_candidate_wins(home, repo, xdg, tmp_path, monkeypatch):
    """A4, fix 2: a symlink at the default root is not chosen; wt_root falls to the temp dir candidate."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    target = tmp_path / "tgt"
    target.mkdir()
    link = xdg / plan._engine_tag() / "pK"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    root = plan.wt_root(home / "plans" / "pK", {}, repo)

    assert root == tmp_path / "tmp" / "flow-wt" / plan._engine_tag() / "pK"
    assert not root.is_symlink()


def test_every_default_root_a_symlink_is_a_plan_error(home, repo, xdg, tmp_path, monkeypatch):
    """fix 2 decision: when every candidate is a symlink, wt_root raises a PlanError instead of returning one."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    target = tmp_path / "tgt"
    target.mkdir()
    for base in (xdg, tmp_path / "tmp" / "flow-wt"):
        (base / plan._engine_tag()).mkdir(parents=True)
        (base / plan._engine_tag() / "pK").symlink_to(target)

    with pytest.raises(plan.PlanError):
        plan.wt_root(home / "plans" / "pK", {}, repo)


def test_orphan_linked_worktree_with_pruned_metadata_is_left_alone(home, repo, xdg):
    """Fix 1: a linked worktree git no longer lists (its .git/worktrees entry is gone, so no back-pointer) is left, not rmtree'd.
    Its .git file alone cannot prove it is ours, and a leftover is safer than deleting on a forged or stale pointer."""
    root = xdg / plan._engine_tag() / "pO"
    d = make_plan(home, repo, "pO", "done", root=root)
    shutil.rmtree(repo / ".git" / "worktrees" / "s1")

    plan.discard_worktrees(d)

    assert (root / "s1" / ".git").exists()


def test_sibling_worktree_gitdir_is_left_alone(home, repo, xdg, monkeypatch):
    """E8, fix 1: a dir at <root>/s1 whose .git names a live sibling's metadata (worktrees/s2) has no matching back-pointer
    from that metadata to this dir, so it is not rmtree'd; it is left and logged."""
    root = xdg / plan._engine_tag() / "pS"
    d = make_plan(home, repo, "pS", "done", root=root)
    common = plan._git_common_dir(str(repo))
    sh(repo, "git", "worktree", "remove", "--force", str(root / "s1"))
    _forged(root / "s1", f"gitdir: {common}/worktrees/s2\n")
    logged = []
    monkeypatch.setattr(engine, "log", lambda line: logged.append(line))

    plan.discard_worktrees(d)

    assert (root / "s1" / "precious.txt").exists()
    assert any("wt_leftover" in line for line in logged)


def test_plan_repo_nested_in_another_repo_is_not_the_owner_of_its_worktrees(home, repo, xdg):
    """E9, fix 2: plan.json names a plain dir inside another git repo. rev-parse answers for the outer repo, so the outer
    .git was taken as the plan's common dir and an outer worktree at <root>/s1 (metadata pruned) was rmtree'd."""
    inner = repo / "plainsub"
    inner.mkdir()
    root = xdg / plan._engine_tag() / "pN"
    d = make_plan(home, repo, "pN", "done", root=root)
    pj = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    pj["repo"] = str(inner)
    (d / "plan.json").write_text(json.dumps(pj), encoding="utf-8")
    assert plan._git_common_dir(str(inner)) is None
    shutil.rmtree(repo / ".git" / "worktrees" / "s1")

    plan.discard_worktrees(d)

    assert (root / "s1" / ".git").exists()


def test_plan_repo_that_is_a_linked_worktree_still_resolves_its_common_dir(repo, tmp_path):
    """E4 guard, fix 2: a plan repo that is itself a linked worktree is its own toplevel, so its common dir is still the main .git."""
    linked = tmp_path / "linked"
    sh(repo, "git", "worktree", "add", "-q", "-b", "side", str(linked), "HEAD")

    assert plan._git_common_dir(str(linked)) == os.path.realpath(repo / ".git")


def test_report_does_not_raise_when_every_worktree_root_is_a_symlink(home, repo, xdg, tmp_path, monkeypatch):
    """Fix 3: report() asks wt_root for its last line. With every candidate a symlink and nothing pinned, that raised PlanError
    and lost the whole report; it now writes a placeholder instead."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    target = tmp_path / "tgt"
    target.mkdir()
    for base in (xdg, tmp_path / "tmp" / "flow-wt"):
        (base / plan._engine_tag()).mkdir(parents=True)
        (base / plan._engine_tag() / "pR").symlink_to(target)
    make_plan(home, repo, "pR", "done")

    text = plan.report("pR").read_text(encoding="utf-8")

    assert "không có thư mục worktree hợp lệ" in text


def test_outer_worktree_under_a_root_survives_when_plan_repo_is_nested(home, repo, xdg):
    """Fix 2 extended: the listing and the common dir share one repo-root check. With plan.json naming a plain dir inside the outer
    repo, git worktree list and git worktree remove would both answer for the outer repo, so the outer linked worktree at <root>/s1
    (registered, metadata intact) was removed. Discard must run no git worktree remove for a repo that is not its own root."""
    inner = repo / "plainsub"
    inner.mkdir()
    root = xdg / plan._engine_tag() / "pW"
    d = make_plan(home, repo, "pW", "done", root=root)
    pj = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    pj["repo"] = str(inner)
    (d / "plan.json").write_text(json.dumps(pj), encoding="utf-8")

    plan.discard_worktrees(d)

    assert (root / "s1" / ".git").exists()
    listed = [os.path.realpath(x[len("worktree "):]) for x in sh(repo, "git", "worktree", "list", "--porcelain").splitlines() if x.startswith("worktree ")]
    assert os.path.realpath(root / "s1") in listed  # git prints C:/... on Windows, realpath gives C:\...: compare normalised


PLAN_REPLY = json.dumps({"analysis": {}, "steps": [
    {"id": "s1", "title": "t", "reason": "r", "prompt": "p", "deps": [], "files": ["s1.py"], "acceptance": "test -f s1.py"}]})


def _create_with(monkeypatch, workdir, home_dir=None):
    """plan.create with the planner stubbed: the real plan.json is written from the repo state the caller's folder resolves to."""
    monkeypatch.setenv("FLOW_WORKDIR", str(workdir))
    monkeypatch.setenv("FLOW_MAP", "0")
    monkeypatch.setattr(plan.bridge, "recall", lambda *a, **k: "")
    monkeypatch.setattr(plan.method, "problems", lambda *a, **k: [])  # the analysis content is not what these tests check
    monkeypatch.setattr(plan.method, "clean", lambda a: a)
    monkeypatch.setattr(plan.agents, "call", lambda *a, **k: (type("R", (), {"ok": True, "text": PLAN_REPLY, "unknown_cost": 0, "backend": "fake", "error": ""})(), 0.0, {}))
    return plan.create("g")


def test_plan_created_from_a_subdir_records_the_toplevel_and_discard_cleans_it(home, repo, xdg, monkeypatch):
    sub = repo / "service"
    sub.mkdir()
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "sub")
    logged = []
    monkeypatch.setattr(engine, "log", lambda line: logged.append(line))

    pid = _create_with(monkeypatch, sub)
    d = home / "plans" / pid
    pj = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    assert os.path.realpath(pj["repo"]) == os.path.realpath(repo)  # the toplevel, not the subdir the caller ran from
    assert plan.latest_here() == pid  # `flow-task where` from the same subdir still finds its plan

    root = plan.wt_root(d, {}, pj["repo"])
    (d / "state.json").write_text(json.dumps({"id": pid, "status": "done", "goal": "g", "steps": {"s1": {"status": "done"}},
                                              "finished": "2020-01-01T00:00:00+00:00", "wt_root": str(root)}))
    for name in ("s1", "_plan"):
        sh(repo, "git", "worktree", "add", "-q", "-b", f"flowstep/{pid}/{name}" if name != "_plan" else f"flow/{pid}", str(root / name), pj["base"])

    plan.discard_worktrees(d)

    assert not (root / "s1").exists() and not (root / "_plan").exists()
    assert sh(repo, "git", "worktree", "list", "--porcelain").count("worktree ") == 1  # only the main checkout is left
    assert not any("wt_leftover" in line for line in logged)


def test_bare_repo_is_refused_at_plan_creation(home, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    sh(work, "git", "init", "-q")
    sh(work, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "b")
    bare = tmp_path / "bare.git"
    sh(tmp_path, "git", "clone", "-q", "--bare", str(work), str(bare))

    with pytest.raises(plan.PlanError, match="work tree"):
        _create_with(monkeypatch, bare)
    assert not (home / "plans").exists() or not any((home / "plans").iterdir())  # refused before any plan directory is made


def test_toplevel_timeout_is_a_plan_error_not_a_hang(home, repo, monkeypatch):
    """git that hangs must not hang create(): toplevel() has a timeout and turns a timeout into "" (no work tree), so create raises PlanError."""
    seen = []

    def hang(args, *a, **k):
        seen.append(k.get("timeout"))
        raise subprocess.TimeoutExpired(args, 60)

    monkeypatch.setattr(planbase.subprocess, "run", hang)
    assert planbase.toplevel(str(repo)) == ""
    assert seen == [60]
    with pytest.raises(plan.PlanError, match="git could not be run"):
        _create_with(monkeypatch, repo)
    assert not (home / "plans").exists() or not any((home / "plans").iterdir())


@pytest.mark.parametrize("case, match", [
    ("missing", "does not exist"),
    ("bare", "a bare repo has no work tree"),
    ("gitdir", "is a .git dir, not a work tree"),
    ("symlink_gitdir", "is a .git dir, not a work tree"),
    ("gitfile", "is a .git file, not a work tree"),
    ("file", "is a file, not a directory"),
    ("nogit", "git could not be run"),
    ("plain", "not inside a git work tree"),
])
def test_create_names_the_actual_reason_there_is_no_work_tree(home, repo, tmp_path, monkeypatch, case, match):
    if case == "missing":
        target = tmp_path / "nope"
    elif case == "bare":
        target = tmp_path / "bare.git"
        sh(tmp_path, "git", "clone", "-q", "--bare", str(repo), str(target))
    elif case == "gitdir":
        target = repo / ".git"
    elif case == "symlink_gitdir":
        target = tmp_path / "link-to-gitdir"
        target.symlink_to(repo / ".git", target_is_directory=True)
    elif case == "gitfile":
        wt = tmp_path / "linked"
        sh(repo, "git", "worktree", "add", "-q", "-b", "linked-branch", str(wt))
        target = wt / ".git"  # a gitfile: a linked worktree's .git is a file, not a dir
    elif case == "file":
        target = tmp_path / "plain-file"
        target.write_text("x", encoding="utf-8")
    elif case == "nogit":
        target = repo
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
    else:
        target = tmp_path / "plain"
        target.mkdir()

    with pytest.raises(plan.PlanError, match=match):
        _create_with(monkeypatch, target)
    assert not (home / "plans").exists() or not any((home / "plans").iterdir())  # refused before any plan directory is made


def _timing_out_popen(monkeypatch, seen, only=None):
    """A real Popen whose communicate() times out for argv containing `only` (or always): git() must report it and kill the group.
    Records the timeout each call was given in `seen`."""
    real = subprocess.Popen

    class TimingOut(real):
        def communicate(self, input=None, timeout=None):
            is_git = self.args[0] == "git"  # _kill_tree's taskkill runs through this Popen too: it must not count as a git call
            if is_git and (only is None or only in self.args) and not getattr(self, "_timed_out", False):
                self._timed_out = True  # the drain that _kill_tree runs afterwards is the real communicate
                seen.append(timeout)
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().communicate(input, timeout)

    monkeypatch.setattr(plangit.subprocess, "Popen", TimingOut)


def test_git_timeout_is_a_plan_error_in_both_check_modes(monkeypatch, tmp_path):
    """plangit.git must not hang: a timeout is a PlanError (never a plain returncode), with a 60s bound by default."""
    seen = []
    _timing_out_popen(monkeypatch, seen)
    for check in (True, False):
        with pytest.raises(plan.PlanError, match="timed out after 60s"):
            plangit.git(tmp_path, "rev-parse", "HEAD", check=check)
    with pytest.raises(plan.PlanError, match="timed out after 600s"):
        plangit.git(tmp_path, "worktree", "add", "-q", "x", timeout=plangit.LONG_GIT_TIMEOUT)
    assert seen == [60, 60, 600]  # git calls only: taskkill (Windows kill) is not counted


def test_git_missing_binary_is_a_plan_error(monkeypatch, tmp_path):
    def gone(args, *a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(plangit.subprocess, "Popen", gone)
    with pytest.raises(plan.PlanError, match="git rev-parse HEAD"):
        plangit.git(tmp_path, "rev-parse", "HEAD")


def test_create_surfaces_a_hung_git_as_plan_error_and_makes_no_plan_dir(home, repo, monkeypatch):
    """toplevel() works, then the first plangit.git call in create() hangs: create raises PlanError before any plan dir exists."""
    _timing_out_popen(monkeypatch, [], only="--git-dir")
    with pytest.raises(plan.PlanError, match="timed out after 60s"):
        _create_with(monkeypatch, repo)
    assert not (home / "plans").exists() or not any((home / "plans").iterdir())


def _sleepers(marker):
    """(pid, args) of live processes whose command line holds marker (unique to the test, so only its own sleeps match).

    POSIX: ps. Windows: PowerShell Win32_Process (no extra package). No query tool at all fails the test: an empty list would
    make every leftover check pass vacuously."""
    if os.name == "nt":
        script = 'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.CommandLine)" }'
        cmd = ["powershell", "-NoProfile", "-Command", script]
    else:
        cmd = ["ps", "-axo", "pid=,args="]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        pytest.fail(f"cannot list processes with {cmd[0]!r} ({e}): the leftover check would be vacuous")
    if os.name == "nt" and proc.returncode != 0:
        pytest.fail(f"powershell process query failed (rc {proc.returncode}): {proc.stderr.strip()[:200]}")
    out = proc.stdout
    found = []
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        if marker in args and pid.isdigit():
            found.append((int(pid), args))
    return found


def _kill_leftovers(marker, known=()):
    """finally-block cleanup: kill the sleeps in known plus a fresh query's. A failing query does not skip the kill; its failure is re-raised after."""
    failure = None
    pids = {pid for pid, _ in known}
    try:
        pids |= {pid for pid, _ in _sleepers(marker)}
    except BaseException as e:  # pytest.fail raises a BaseException subclass
        failure = e
    for pid in pids:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    if failure is not None:
        raise failure


def test_sleepers_reads_output_that_is_not_utf8(monkeypatch):
    """A process line with bytes that are not UTF-8 must not stop the leftover check: the output is decoded with errors=replace."""
    real_run = subprocess.run
    marker = "sleep 30733"  # unique to this test
    out = b"99 \xff\xfe junk\n4242 " + marker.encode() + b"\n"
    script = f"import sys; sys.stdout.buffer.write({out!r})"
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: real_run([sys.executable, "-c", script], **kw))
    assert _sleepers(marker) == [(4242, marker)]


def test_kill_leftovers_still_kills_when_the_query_fails(monkeypatch):
    """_sleepers fails in the finally: the known sleep is still killed, and the failure is re-raised afterwards."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30747)"])  # unique to this test, runs on every OS
    try:
        def broken(_marker):
            pytest.fail("cannot list processes")

        monkeypatch.setattr(sys.modules[__name__], "_sleepers", broken)
        with pytest.raises(pytest.fail.Exception, match="cannot list"):
            _kill_leftovers("sleep 30747", [(child.pid, "sleep 30747")])
        assert child.wait(timeout=5) in (-9, 9)  # SIGKILL on POSIX; Windows os.kill ends the process with the signal number
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("survivor", [False, True])
def test_git_timeout_kills_the_hook_and_its_children(tmp_path, monkeypatch, survivor):
    """A pre-commit hook that sleeps, foreground and in the background: git() times out, and no sleep from the hook survives.
    survivor=True also starts a detached sleep that outlives the kill, and every process query after the first one fails.
    The cleanup must still kill the sleep that the first query saw. An inline kill loop (no fresh query, no kill after a failed
    query) leaves that sleep alive and fails this case."""
    repo_dir = tmp_path / "hookrepo"
    repo_dir.mkdir()
    sh(repo_dir, "git", "init", "-q")
    marker = "sleep 30171"  # unique to this test
    started = tmp_path / "hook-started"
    hook = repo_dir / ".git" / "hooks" / "pre-commit"
    detached = ""
    if survivor:  # a new session: the timeout's kill of the hook's group misses it
        detached = f"{shlex.quote(sys.executable)} -c \"import subprocess; subprocess.Popen(['sh', '-c', '{marker}'], start_new_session=True)\"\n"
    hook.write_text(f"#!/bin/sh\ntouch {started}\n{detached}{marker} &\n{marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    (repo_dir / "f.txt").write_text("x", encoding="utf-8")
    sh(repo_dir, "git", "add", "f.txt")
    real = _sleepers
    queries = []
    if survivor:
        def flaky(m):
            queries.append(m)
            if len(queries) > 1:
                pytest.fail("cannot list processes")
            return real(m)

        monkeypatch.setattr(sys.modules[__name__], "_sleepers", flaky)
    seen = []

    def run():
        try:
            with pytest.raises(plan.PlanError, match="timed out after 2s"):
                plangit.git(repo_dir, *plangit.IDENT, "commit", "-q", "-m", "x", timeout=2)
            assert started.exists(), "the hook must have run, or the test proves nothing"
            deadline = time.time() + 3
            while time.time() < deadline:
                seen[:] = _sleepers(marker)
                if not seen:
                    break
                time.sleep(0.1)
            assert _sleepers(marker) == []
        finally:
            _kill_leftovers(marker, seen)  # leftovers only: never leave a sleep behind, even if a query fails

    if not survivor:
        run()
        return
    with pytest.raises(pytest.fail.Exception, match="cannot list"):
        run()
    try:
        deadline = time.time() + 3
        while real(marker) and time.time() < deadline:
            time.sleep(0.1)
        assert real(marker) == [], "the sleep the first query saw must be killed although the later query failed"
    finally:
        for pid, _ in real(marker):  # never leave the survivor behind, even when the check above fails
            try:
                os.kill(pid, 9)
            except OSError:
                pass


# The child spawns a grandchild that inherits its stdout/stderr (the pipe) and detaches from the child's group/tree, then sleeps.
# POSIX: start_new_session, so killpg misses it. Windows: DETACHED_PROCESS in a new group; taskkill /T may still reach it [UNVERIFIED].
_PIPE_HOLDER = """
import os, subprocess, sys, time
if os.name == "nt":
    kw = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    kw = {"start_new_session": True}
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=sys.stdout, stderr=sys.stderr, **kw)
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(str(g.pid))
time.sleep(30)
"""


def test_kill_tree_does_not_wait_for_a_grandchild_that_holds_the_pipe(monkeypatch, tmp_path):
    """Windows hang: communicate() reads the pipes in threads, and a file close() waits for a thread still inside read(). A grandchild
    that outlives the kill holds the pipe, so _kill_tree must return on its own bound, not when that grandchild ends (30 s here).
    Spawned with plangit._own_group(), the same flags plangit.git uses."""
    import threading
    monkeypatch.setattr(plangit, "KILL_DRAIN", 1)
    bound = 5 if os.name == "nt" else 3  # s: Windows adds process start-up for taskkill [UNVERIFIED timing]
    pidfile = tmp_path / "grandchild.pid"
    p = subprocess.Popen([sys.executable, "-c", _PIPE_HOLDER, str(pidfile)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         **plangit._own_group())
    threading.Thread(target=p.stdout.read, daemon=True).start()  # the reader communicate() would have started
    grandchild = None
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not (pidfile.exists() and pidfile.read_text(encoding="utf-8").strip()):
            time.sleep(0.05)
        grandchild = int(pidfile.read_text(encoding="utf-8"))  # fails loudly if the child never spawned it
        t0 = time.time()
        plangit._kill_tree(p)
        elapsed = time.time() - t0
        assert elapsed < bound, f"_kill_tree took {elapsed:.1f}s: it waited for the grandchild that holds the pipe"
        # nt arm is smoke-only: nothing here proves the grandchild survived taskkill /T on Windows, so only the bound is checked there.
        # test_kill_tree_returns_bounded_with_a_pipe_holding_fake_on_every_os is the deterministic guard on nt.
        if os.name != "nt":  # on POSIX the grandchild must still hold the pipe, or the test proves nothing
            os.kill(grandchild, 0)
    finally:
        if grandchild is not None:
            try:
                os.kill(grandchild, 9)
            except OSError:
                pass
        if p.poll() is None:
            p.kill()


def test_kill_tree_returns_bounded_with_a_pipe_holding_fake_on_every_os(monkeypatch):
    """Deterministic on every OS, no real process, signal or taskkill. The fake pipe blocks in read() the way a surviving grandchild
    would, so any wait on it that is not bounded hangs. The thread join turns a hang into a failure. Guards against a blocking
    p.stdout.close(), an unbounded communicate() and an unbounded wait().
    Not a real Windows pipe: the reader-thread timing on nt is unverified here, only the call pattern is checked."""
    monkeypatch.setattr(plangit, "KILL_DRAIN", 1)
    monkeypatch.setattr(plangit.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))  # nt taskkill
    monkeypatch.setattr(plangit.os, "killpg", lambda *a, **k: None, raising=False)  # POSIX: never signal a real group
    gate = threading.Event()  # set in teardown: unblocks the fake reader
    wait_gate = threading.Event()  # set in teardown: unblocks a wait() with no timeout

    class _BlockingPipe:
        def __init__(self, calls):
            self.calls = calls
            self.lock = threading.Lock()  # the reader holds it in read(), as CPython's buffered reader does

        def read(self):
            with self.lock:
                gate.wait()
            return ""

        def close(self):
            self.calls["close"] += 1
            with self.lock:  # blocks while the reader is inside read(), like a real buffered close()
                pass

    class _FakePopen:
        def __init__(self):
            self.pid = 999999  # fake: never signalled, the os.killpg and subprocess.run patches above take the kill
            self.calls = {"close": 0, "wait_timeout": [], "communicate_timeout": []}
            self.stdout = _BlockingPipe(self.calls)
            self._reader = threading.Thread(target=self.stdout.read, daemon=True)
            self._reader.start()

        def kill(self):
            pass

        def wait(self, timeout=None):
            self.calls["wait_timeout"].append(timeout)
            if timeout is None:
                wait_gate.wait()  # unbounded wait: blocks until teardown, so the join below fails
            return 0

        def communicate(self, timeout=None):
            self.calls["communicate_timeout"].append(timeout)
            self._reader.join(timeout)  # timeout None: blocks with the reader, as a real unbounded communicate would
            if self._reader.is_alive():
                raise subprocess.TimeoutExpired(cmd="git", timeout=timeout)
            return ("", "")

    p = _FakePopen()
    done = threading.Thread(target=plangit._kill_tree, args=(p,), daemon=True)
    try:
        t0 = time.time()
        done.start()
        done.join(plangit.KILL_DRAIN * 3 + 2)  # slack so a healthy run is never cut short; a blocking mutation fails here
        elapsed = time.time() - t0
        assert not done.is_alive(), "_kill_tree did not return: it blocked on the pipe or on an unbounded wait"
        assert elapsed < plangit.KILL_DRAIN * 3, f"_kill_tree took {elapsed:.1f}s"
        assert p.calls["close"] == 0, "_kill_tree closed stdout: a close() waits on the reader thread"
        assert p.calls["communicate_timeout"] and all(t is not None for t in p.calls["communicate_timeout"]), p.calls
        assert p.calls["wait_timeout"] and all(t is not None for t in p.calls["wait_timeout"]), p.calls
    finally:
        gate.set()
        wait_gate.set()
        done.join(5)
        p._reader.join(5)


def test_merge_timeout_is_a_failed_merge_and_is_aborted(home, monkeypatch, tmp_path):
    """A merge that times out counts as a failed merge (returncode 1) and runs merge --abort under the long bound, not git()'s default."""
    calls = []

    def fake(wt, *a, **k):  # IDENT puts "-c" first, so look for the verb anywhere in argv
        if "reset" in a and "--hard" in a:
            calls.append(("reset", k.get("timeout")))
            return subprocess.CompletedProcess([], 0, "", "")
        if "merge" not in a:  # the debris probe (rev-parse) is not under test here: it fails, which is fine
            raise plan.PlanError("git rev-parse: not a repo")
        calls.append(("abort" if "--abort" in a else "merge", k.get("timeout")))
        if "--abort" in a:
            raise plan.PlanError("git merge --abort: timed out")  # the abort may hang too: must not escape
        raise plangit.GitTimeout("git merge: timed out after 600s")

    monkeypatch.setattr(plan, "git", fake)
    m = plan._merge_step(tmp_path, "s1", "t", "flowstep/p/s1")
    assert m.returncode == 1 and "timed out" in m.stderr
    assert calls == [("merge", plangit.LONG_GIT_TIMEOUT), ("abort", plangit.LONG_GIT_TIMEOUT), ("reset", plangit.LONG_GIT_TIMEOUT)]
    assert "merge_abort_failed" in (engine.LOG.read_text() if engine.LOG.exists() else "")  # an abort failure is logged, not swallowed


def _git_id(cwd, *a):
    return sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@t", *a)


def _commit_file(wt, name, text, msg):
    (wt / name).write_text(text)
    _git_id(wt, "add", name)
    _git_id(wt, "commit", "-q", "-m", msg)


def _plan_repo(tmp_path, sleep_secs):
    """Repo + one plan worktree on flow/probe. Branch br changes f.txt (the merge driver sleeps there: a real hang), okb changes h.txt only.
    The plan side also changes f.txt, so merging br conflicts. Returns (plan worktree, base sha)."""
    repo_dir = tmp_path / "probe"
    repo_dir.mkdir()
    sh(repo_dir, "git", "init", "-q", "-b", "main")
    sh(repo_dir, "git", "config", "merge.sleeper.driver", f"sleep {sleep_secs}")
    (repo_dir / ".gitattributes").write_text("f.txt merge=sleeper\n")
    _git_id(repo_dir, "add", ".gitattributes")
    _commit_file(repo_dir, "f.txt", "base\n", "base")
    base = sh(repo_dir, "git", "rev-parse", "HEAD")
    sh(repo_dir, "git", "worktree", "add", "-q", "-b", "flow/probe", str(tmp_path / "plan_wt"), base)
    wt = tmp_path / "plan_wt"
    _git_id(wt, "checkout", "-q", "-b", "br", base)
    _commit_file(wt, "f.txt", "branch side\n", "branch side")
    _git_id(wt, "checkout", "-q", "-b", "okb", base)
    _commit_file(wt, "h.txt", "h\n", "h")
    _git_id(wt, "checkout", "-q", "flow/probe")
    _commit_file(wt, "f.txt", "plan side\n", "plan side")
    return wt, base


def test_timed_out_merge_leaves_nothing_behind_and_the_next_merge_works(home, tmp_path, monkeypatch):
    """Real probe, no monkeypatched git: a merge driver that sleeps is killed at the 2 s bound. The abort must leave no index.lock,
    no .merge_file_* temp, no MERGE_HEAD and a clean tree, so a later merge into the same plan worktree still succeeds."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=47)
    monkeypatch.setattr(plan, "LONG_GIT_TIMEOUT", 2)
    m = plan._merge_step(wt, "s1", "t", "br")
    assert m.returncode == 1 and "timed out" in m.stderr
    assert subprocess.run(["git", "-C", str(wt), "rev-parse", "-q", "--verify", "MERGE_HEAD"], capture_output=True).returncode != 0
    lock = wt / sh(wt, "git", "rev-parse", "--git-path", "index.lock")
    assert not lock.exists(), "index.lock must not survive the killed merge"
    assert not list(wt.glob(".merge_file_*"))
    assert sh(wt, "git", "status", "--porcelain") == ""
    m2 = plan._merge_step(wt, "s2", "t", "okb")
    assert m2.returncode == 0, m2.stderr
    assert sh(wt, "git", "status", "--porcelain") == ""


def test_timed_out_clean_merge_killed_in_pre_merge_commit_hook_is_reset(home, tmp_path, monkeypatch):
    """Real probe: a non-conflicting merge is killed while a pre-merge-commit hook sleeps. The index holds the step's staged file but
    there is no MERGE_HEAD, so merge --abort does nothing. The reset must drop the staged file from index and tree, leave no lock,
    and let the next merge (hook removed) succeed."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    marker = "sleep 30517"  # unique to this test
    hook = tmp_path / "probe" / ".git" / "hooks" / "pre-merge-commit"
    hook.write_text(f"#!/bin/sh\n{marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    monkeypatch.setattr(plan, "LONG_GIT_TIMEOUT", 2)
    try:
        m = plan._merge_step(wt, "s1", "t", "okb")
        assert m.returncode == 1 and "timed out" in m.stderr
    finally:
        _kill_leftovers(marker)  # leftovers only: never leave a sleep behind, even if a query fails
    assert subprocess.run(["git", "-C", str(wt), "rev-parse", "-q", "--verify", "MERGE_HEAD"], capture_output=True).returncode != 0
    lock = wt / sh(wt, "git", "rev-parse", "--git-path", "index.lock")
    assert not lock.exists(), "index.lock must not survive the killed merge"
    assert sh(wt, "git", "ls-files", "h.txt") == "", "the killed step's staged file must leave the index"
    assert not (wt / "h.txt").exists(), "and the worktree"
    assert sh(wt, "git", "status", "--porcelain") == ""
    hook.unlink()
    m2 = plan._merge_step(wt, "s2", "t", "okb")
    assert m2.returncode == 0, m2.stderr
    assert (wt / "h.txt").exists()


def test_debris_removal_keeps_a_tracked_merge_file_name(home, tmp_path):
    """A tracked file named like merge debris is repo content: _merge_debris must not unlink it, an untracked one is removed."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    _commit_file(wt, ".merge_file_keep", "tracked\n", "keep")
    (wt / ".merge_file_junk").write_text("temp", encoding="utf-8")
    plan._merge_debris(wt)
    assert (wt / ".merge_file_keep").read_text(encoding="utf-8") == "tracked\n"
    assert not (wt / ".merge_file_junk").exists()


def test_timed_out_merge_restores_a_tracked_merge_file_name(home, tmp_path, monkeypatch):
    """End to end: a tracked .merge_file_keep survives a timed-out merge with its committed content."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=47)
    _commit_file(wt, ".merge_file_keep", "tracked\n", "keep")
    monkeypatch.setattr(plan, "LONG_GIT_TIMEOUT", 2)
    m = plan._merge_step(wt, "s1", "t", "br")
    assert m.returncode == 1 and "timed out" in m.stderr
    assert (wt / ".merge_file_keep").read_text(encoding="utf-8") == "tracked\n"
    assert sh(wt, "git", "status", "--porcelain") == ""


def test_debris_removal_keeps_everything_when_the_index_is_corrupt(home, tmp_path):
    """ls-files fails on a corrupt index: nothing can be shown to be untracked, so the committed file and the debris are both kept."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    _commit_file(wt, ".merge_file_keep", "tracked\n", "keep")
    (wt / ".merge_file_junk").write_text("temp", encoding="utf-8")
    index = wt / sh(wt, "git", "rev-parse", "--git-path", "index")
    index.write_bytes(b"DIRC corrupt")
    plan._merge_debris(wt)
    assert (wt / ".merge_file_keep").read_text(encoding="utf-8") == "tracked\n"
    assert (wt / ".merge_file_junk").exists(), "a failed ls-files keeps every file"


def test_debris_removal_keeps_everything_when_the_index_is_missing(home, tmp_path):
    """No index: a file that is in HEAD would look untracked, so nothing is unlinked."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    _commit_file(wt, ".merge_file_keep", "tracked\n", "keep")
    (wt / ".merge_file_junk").write_text("temp", encoding="utf-8")
    (wt / sh(wt, "git", "rev-parse", "--git-path", "index")).unlink()
    plan._merge_debris(wt)
    assert (wt / ".merge_file_keep").read_text(encoding="utf-8") == "tracked\n"
    assert (wt / ".merge_file_junk").exists()


def test_debris_removal_keeps_a_staged_deleted_tracked_name(home, tmp_path):
    """git rm --cached: the name is still in HEAD and on disk, only the index lost it. It is repo content, not debris."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    _commit_file(wt, ".merge_file_keep", "tracked\n", "keep")
    _git_id(wt, "rm", "-q", "--cached", ".merge_file_keep")
    plan._merge_debris(wt)
    assert (wt / ".merge_file_keep").read_text(encoding="utf-8") == "tracked\n"


def test_debris_removal_keeps_a_name_that_is_not_utf8(home, tmp_path, monkeypatch):
    """A candidate whose name is not valid UTF-8 cannot be matched against git's list: fail closed and keep it.
    The name is a lone surrogate, which is what os.fsdecode gives such a byte name. Using it runs on every OS (no skip, no
    file with non-UTF-8 bytes). The directory listing is faked to add the entry; unlink is recorded, never run."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)

    class Entry:
        name = ".merge_file_\udcff"

        def is_file(self, follow_symlinks=True):
            return True

    class Listing:
        def __init__(self, real):
            self.real = real

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.real.close()

        def __iter__(self):
            return iter([*self.real, Entry()])

    real_scandir = os.scandir
    unlinked = []
    monkeypatch.setattr(plan.os, "scandir", lambda p: Listing(real_scandir(p)))
    monkeypatch.setattr(plan.os, "unlink", unlinked.append)
    plan._merge_debris(wt)
    assert unlinked == [], "a name that is not valid UTF-8 must never be unlinked"


def _merge_reset_record():
    lines = [ln for ln in (engine.LOG.read_text() if engine.LOG.exists() else "").splitlines() if '"event": "merge_reset"' in ln]
    assert lines, "a merge_reset event must be logged"
    return json.loads(lines[0])


def test_reset_log_keeps_untracked_entries_apart_from_discarded_edits(home, tmp_path):
    """reset --hard leaves untracked files alone: they go under kept_untracked, only tracked edits under discarded."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    (wt / "f.txt").write_text("edited by a pass\n", encoding="utf-8")
    (wt / "new_untracked.txt").write_text("new", encoding="utf-8")
    plan._merge_reset(wt)
    rec = _merge_reset_record()
    assert "f.txt" in rec["discarded"] and "new_untracked.txt" not in rec["discarded"]
    assert "new_untracked.txt" in rec["kept_untracked"] and "f.txt" not in rec["kept_untracked"]
    assert (wt / "new_untracked.txt").exists()


def test_reset_log_says_status_unavailable_when_status_fails(home, tmp_path, monkeypatch):
    """git status that exits non-zero (no output) must log the unavailable marker, not an empty discarded field."""
    def fake(wt, *a, **k):
        if "status" in a:
            return subprocess.CompletedProcess([], 128, "", "fatal: index")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(plan, "git", fake)
    plan._merge_reset(tmp_path)
    rec = _merge_reset_record()
    assert rec["discarded"] == "(status unavailable)"
    assert rec["kept_untracked"] == "(status unavailable)"


def test_reset_after_a_timeout_logs_the_uncommitted_edits_it_discards(home, tmp_path):
    """reset --hard drops tracked edits from any writer. The status is logged in the merge_reset event before the reset runs."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)
    (wt / "f.txt").write_text("edited by a pass\n", encoding="utf-8")
    plan._merge_reset(wt)
    line = [ln for ln in (engine.LOG.read_text() if engine.LOG.exists() else "").splitlines() if '"merge_reset"' in ln]
    assert line and "f.txt" in line[0], "the discarded edit must be visible in the log"
    assert (wt / "f.txt").read_text() == "plan side\n", "the reset still runs"


def test_failed_reset_after_a_timed_out_merge_is_logged_not_raised(home, tmp_path, monkeypatch):
    """A reset that fails is logged as merge_reset_failed; no exception leaves _merge_step."""
    def fake(wt, *a, **k):
        if "reset" in a and "--hard" in a:
            raise plan.PlanError("git reset: index.lock exists")
        if "--abort" in a or "merge" not in a:  # abort and the debris/status probes succeed with no output
            return subprocess.CompletedProcess([], 0, "", "")
        raise plangit.GitTimeout("git merge: timed out after 600s")

    monkeypatch.setattr(plan, "git", fake)
    m = plan._merge_step(tmp_path, "s1", "t", "br")
    assert m.returncode == 1
    assert "merge_reset_failed" in (engine.LOG.read_text() if engine.LOG.exists() else "")


def test_normal_merge_failure_keeps_a_pre_existing_index_lock(home, tmp_path):
    """A merge that fails without a timeout may have another writer holding index.lock: the lock is not touched."""
    wt, _ = _plan_repo(tmp_path, sleep_secs=0)  # a driver that returns at once: the conflict is a normal nonzero exit, no timeout
    lock = wt / sh(wt, "git", "rev-parse", "--git-path", "index.lock")
    lock.write_text("someone else")
    m = plan._merge_step(wt, "s1", "t", "br")
    assert m.returncode != 0 and "timed out" not in m.stderr
    assert lock.read_text() == "someone else", "a normal failure must never delete another writer's lock"


def test_discard_survives_a_timed_out_worktree_remove_and_still_logs_leftovers(home, xdg, repo, monkeypatch):
    """Item 3: git worktree remove now goes through the group-kill wrapper. A timeout there is a failed remove (the real-dir fallback
    runs) and a stray dir is still logged as wt_leftover."""
    root = xdg / plan._engine_tag() / "pT"
    d = make_plan(home, repo, "pT", "done", root=root)
    sh(repo, "git", "worktree", "remove", "--force", str(root / "s2"))
    (root / "s2").mkdir()
    (root / "s2" / "precious.txt").write_text("user")
    real = plan.git

    routed = []

    def fake(cwd, *a, **k):
        if a[:2] == ("worktree", "remove"):
            routed.append(k.get("timeout"))
        if a[:2] == ("worktree", "remove") and str(root / "s1") in a:
            raise plangit.GitTimeout("git worktree: timed out after 600s")
        return real(cwd, *a, **k)

    monkeypatch.setattr(plan, "git", fake)
    plan.discard_worktrees(d)
    assert routed and set(routed) == {plangit.LONG_GIT_TIMEOUT}, "worktree remove must run under the long bound, through plan.git"
    assert (root / "s2" / "precious.txt").read_text() == "user"
    assert not (root / "s1").exists(), "the timed-out remove falls back to removing this linked worktree alone"
    log = engine.LOG.read_text() if engine.LOG.exists() else ""
    assert "wt_leftover" in log and '"s2"' in log


def test_accept_at_removes_the_tmp_checkout_even_when_the_remove_times_out(monkeypatch, tmp_path):
    """_accept_at: a remove that times out still lets rmtree clear the claims checkout."""
    repo_dir = tmp_path / "accrepo"
    repo_dir.mkdir()
    sh(repo_dir, "git", "init", "-q")
    sh(repo_dir, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    sha = sh(repo_dir, "git", "rev-parse", "HEAD")
    ctx = SimpleNamespace(d=tmp_path / "ctxd", repo=repo_dir, glock=threading.Lock())
    real = plan.git
    removes = []

    def fake(cwd, *a, **k):
        if a[:2] == ("worktree", "remove"):
            removes.append(a)
            if len(removes) > 1:  # the first remove (before add) is real; the cleanup one times out
                raise plan.PlanError("git worktree: timed out after 600s")
        return real(cwd, *a, **k)

    monkeypatch.setattr(plan, "git", fake)
    monkeypatch.setattr(plan, "accept", lambda step, wt: {"ok": True, "wt": wt})
    with pytest.raises(plan.PlanError, match="timed out"):
        plan._accept_at(ctx, {"id": "s1", "acceptance": "true"}, sha)
    assert not (ctx.d / "claims-wt" / "s1").exists()
