"""B2-T7 checkouts tests (H-1, E-71, G14, M-4): host git runs on staging and workspaces."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from flow_engine.flowexec import checkouts
from flow_engine.flowexec.checkouts import (
    HOST_GIT,
    clone_workspace,
    push_branch,
    refresh_all,
    refresh_checkout,
)

ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@localhost",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@localhost",
}


_RUN = subprocess.run  # helpers keep working while a test patches subprocess.run


def git(*args: str, cwd: Path) -> str:
    return _RUN(
        ["git", *args], cwd=str(cwd), env=ENV, check=True,
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    ).stdout.strip()  # fmt: skip


def make_staging(root: Path, name: str = "staging") -> Tuple[Path, str]:
    """Bare repo whose HEAD names an absent ref, with one commit on main."""
    bare = root / (name + ".git")
    git("init", "-q", "--bare", "--initial-branch=staging-head-unused", str(bare),
        cwd=root)  # fmt: skip
    scratch = root / (name + "-scratch")
    git("clone", "-q", str(bare), str(scratch), cwd=root)
    (scratch / "a.txt").write_text("one\n")
    git("add", "-A", cwd=scratch)
    git("commit", "-q", "-m", "one", cwd=scratch)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=scratch)
    return bare, git("rev-parse", "HEAD", cwd=scratch)


def push_main(bare: Path, root: Path, name: str, text: str) -> str:
    scratch = root / (name + "-scratch")
    (scratch / "b.txt").write_text(text)
    git("add", "-A", cwd=scratch)
    git("commit", "-q", "-m", text, cwd=scratch)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=scratch)
    return git("rev-parse", "HEAD", cwd=scratch)


def refs(bare: Path) -> str:
    return git("for-each-ref", "--format=%(refname) %(objectname)", cwd=bare)


@pytest.fixture(autouse=True)
def _host_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


@pytest.fixture()
def repo(tmp_path: Path) -> Tuple[Path, str, Path]:
    bare, sha = make_staging(tmp_path)
    ws = tmp_path / "ws"
    clone_workspace(bare, sha, ws)
    return bare, sha, ws


def test_clone_at_base_detached_despite_absent_head(tmp_path: Path) -> None:
    bare, sha = make_staging(tmp_path)
    assert (bare / "HEAD").read_text().strip() == "ref: refs/heads/staging-head-unused"
    ws = tmp_path / "ws"
    clone_workspace(bare, sha, ws)
    assert git("rev-parse", "HEAD", cwd=ws) == sha
    head = _RUN(["git", "symbolic-ref", "-q", "HEAD"], cwd=str(ws), env=ENV)
    assert head.returncode != 0


def test_push_creates_exactly_one_ref(repo: Tuple[Path, str, Path]) -> None:
    bare, sha, ws = repo
    before = refs(bare)
    (ws / "new.txt").write_text("x\n")
    got = push_branch(ws, bare, "p", "s", "msg")
    assert got is not None and len(got) == 40
    after = refs(bare)
    new = set(after.splitlines()) - set(before.splitlines())
    assert new == {"refs/heads/agent/p/s " + got}
    assert git("rev-parse", "refs/heads/main", cwd=bare) == sha


def test_hooks_never_run(repo: Tuple[Path, str, Path], tmp_path: Path) -> None:
    bare, _sha, ws = repo
    marker = tmp_path / "marker"
    for d, names in ((ws / ".git" / "hooks", ("post-commit", "pre-commit", "pre-push")),
                     (bare / "hooks", ("pre-receive", "update", "post-receive"))):  # fmt: skip
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).write_text("#!/bin/sh\ntouch %s\n" % marker)
            (d / n).chmod(0o755)
    (ws / "new.txt").write_text("x\n")
    assert push_branch(ws, bare, "p", "s", "msg") is not None
    assert not marker.exists()


@pytest.mark.parametrize("as_file", [False, True])
def test_nested_git_refused(repo: Tuple[Path, str, Path], as_file: bool) -> None:
    bare, _sha, ws = repo
    before = refs(bare)
    (ws / "sub").mkdir()
    if as_file:
        (ws / "sub" / ".git").write_text("gitdir: /elsewhere\n")
    else:
        (ws / "sub" / ".git").mkdir()
        (ws / "sub" / ".git" / "HEAD").write_text("ref: refs/heads/x\n")
    with pytest.raises(ValueError, match="nested_git"):
        push_branch(ws, bare, "p", "s", "msg")
    assert refs(bare) == before


def test_gitlink_refused(repo: Tuple[Path, str, Path]) -> None:
    bare, sha, ws = repo
    before = refs(bare)
    git("update-index", "--add", "--cacheinfo", "160000,%s,sm" % sha, cwd=ws)
    (ws / "sm").mkdir()  # an empty dir at a gitlink path is an unpopulated submodule
    with pytest.raises(ValueError, match="nested_git"):
        push_branch(ws, bare, "p", "s", "msg")
    assert refs(bare) == before


@pytest.mark.parametrize("bad", ["A", "../x", "a/b", "x\n", "a" * 33, "", "-a"])
def test_bad_ids_no_git_call(
    repo: Tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    bare, _sha, ws = repo

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("git called")

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(ValueError, match="bad_id"):
        push_branch(ws, bare, bad, "s", "m")
    with pytest.raises(ValueError, match="bad_id"):
        push_branch(ws, bare, "p", bad, "m")


def test_no_change_returns_none(repo: Tuple[Path, str, Path]) -> None:
    bare, _sha, ws = repo
    before = refs(bare)
    assert push_branch(ws, bare, "p", "s", "msg") is None
    assert refs(bare) == before


def test_argv_and_env_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: List[Tuple[List[str], Dict[str, str]]] = []
    real = _RUN

    def spy(argv: Any, *a: Any, **k: Any) -> Any:
        calls.append((list(argv), dict(k.get("env") or {})))
        return real(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    monkeypatch.setenv("GIT_DIR", "/nonexistent")  # inherited GIT_* must be dropped
    bare, sha = make_staging(tmp_path)
    ws = tmp_path / "ws"
    del calls[:]
    clone_workspace(bare, sha, ws)
    (ws / "n.txt").write_text("x\n")
    assert push_branch(ws, bare, "p", "s", "m") is not None
    push_main(bare, tmp_path, "staging", "two")
    refresh_checkout(bare, tmp_path / "co")
    assert calls
    for argv, env in calls:
        assert tuple(argv[: len(HOST_GIT)]) == HOST_GIT
        assert "safe.directory=*" not in argv
        assert any(a.startswith("safe.directory=") for a in argv)
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert "GIT_DIR" not in env
        assert "GIT_AUTHOR_NAME" not in env
    for argv, _env in calls:
        if "push" in argv or "clone" in argv:
            safe = {a for a in argv if a.startswith("safe.directory=")}
            want = {"safe.directory=" + os.path.realpath(bare)}
            if "push" in argv:
                want.add("safe.directory=" + os.path.realpath(ws))
                assert safe == want
            else:
                assert want < safe and len(safe) == 2
    pushes = [a for a, _ in calls if "push" in a]
    assert pushes and all(
        "--receive-pack=git -c core.hooksPath=/dev/null receive-pack" in p
        and p[-1] == "HEAD:refs/heads/agent/p/s"
        for p in pushes
    )


def test_bad_base_sha(tmp_path: Path) -> None:
    bare, sha = make_staging(tmp_path)
    for bad in ("main", sha[:39], sha.upper(), sha + "0", "-" + sha[1:], ""):
        with pytest.raises(ValueError, match="bad_sha"):
            clone_workspace(bare, bad, tmp_path / "ws")
    assert not (tmp_path / "ws").exists()


def test_refresh_checkout(tmp_path: Path) -> None:
    bare, sha = make_staging(tmp_path)
    co = tmp_path / "co"
    assert refresh_checkout(bare, co) is True
    assert (co / ".git").exists()
    assert git("rev-parse", "HEAD", cwd=co) == sha
    second = push_main(bare, tmp_path, "staging", "two")
    assert refresh_checkout(bare, co) is True
    assert git("rev-parse", "HEAD", cwd=co) == second
    empty = tmp_path / "empty.git"
    git("init", "-q", "--bare", "--initial-branch=staging-head-unused", str(empty),
        cwd=tmp_path)  # fmt: skip
    nope = tmp_path / "nope"
    assert refresh_checkout(empty, nope) is False
    assert not nope.exists()


def test_refresh_all(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    (bridge / "staging").mkdir(parents=True)
    for name in ("Listed", "Unlisted"):
        bare, _ = make_staging(bridge / "staging", name)
        assert bare.name == name + ".git"
    lst = tmp_path / "repos.list"
    lst.write_text("Listed\n# comment\n\nbad name!\n  \n")
    assert refresh_all(bridge, lst) == ["Listed"]
    assert (bridge / "checkouts" / "Listed" / ".git").exists()
    assert not (bridge / "checkouts" / "Unlisted").exists()
    assert refresh_all(bridge, tmp_path / "missing") == []
    assert checkouts.REPOS_LIST.name == "repos.list"


def test_refresh_all_rejects_traversal_name(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    (bridge / "staging").mkdir(parents=True)
    make_staging(bridge / "staging", "Unlisted")
    lst = tmp_path / "repos.list"
    lst.write_text("../staging/Unlisted\n")
    assert refresh_all(bridge, lst) == []
    assert not (bridge / "staging" / "Unlisted").exists()
    assert not (bridge / "checkouts").exists()
