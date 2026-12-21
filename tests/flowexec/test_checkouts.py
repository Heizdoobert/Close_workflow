"""B2-T7 checkouts tests (H-1, E-71, G14, M-4): host git runs on staging and workspaces."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from flow_engine.flowexec import checkouts, secretscan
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


def pb(ws: Path, bare: Path, plan: str, step: str, msg: str) -> Optional[str]:
    """push_branch with the base the workspace was cloned at and nothing to scan for."""
    base = git("rev-parse", "HEAD", cwd=ws)
    return push_branch(ws, bare, plan, step, msg, base=base, secrets={})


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
    got = pb(ws, bare, "p", "s", "msg")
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
    assert pb(ws, bare, "p", "s", "msg") is not None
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
        pb(ws, bare, "p", "s", "msg")
    assert refs(bare) == before


def test_gitlink_refused(repo: Tuple[Path, str, Path]) -> None:
    bare, sha, ws = repo
    before = refs(bare)
    git("update-index", "--add", "--cacheinfo", "160000,%s,sm" % sha, cwd=ws)
    (ws / "sm").mkdir()  # an empty dir at a gitlink path is an unpopulated submodule
    with pytest.raises(ValueError, match="nested_git"):
        pb(ws, bare, "p", "s", "msg")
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
        pb(ws, bare, bad, "s", "m")
    with pytest.raises(ValueError, match="bad_id"):
        pb(ws, bare, "p", bad, "m")


def test_no_change_returns_none(repo: Tuple[Path, str, Path]) -> None:
    bare, _sha, ws = repo
    before = refs(bare)
    assert pb(ws, bare, "p", "s", "msg") is None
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
    assert pb(ws, bare, "p", "s", "m") is not None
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
        any(
            a.startswith("--receive-pack=git -c core.hooksPath=/dev/null ")
            and a.endswith(" receive-pack")
            for a in p
        )
        and re.fullmatch(r"[0-9a-f]{40}:refs/heads/agent/p/s", p[-1]) is not None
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


# ---- B2-T5 S1: scan the commit before it is pushed ---------------------------------

SEC = b"STEP-SECRET-VALUE-0042"
SIGNATURE = ["refs/heads/agent/p/s"]


def agent_refs(bare: Path) -> List[str]:
    out = git("for-each-ref", "--format=%(refname)", "refs/heads/agent", cwd=bare)
    return out.splitlines()


def scan_push_error(ws: Path, bare: Path, secrets: Dict[str, bytes]) -> checkouts.SecretHit:
    base = git("rev-parse", "HEAD", cwd=ws)
    with pytest.raises(checkouts.SecretHit) as ei:
        push_branch(ws, bare, "p", "s", "msg", base=base, secrets=secrets)
    e = ei.value
    for text in (str(e), repr(e), repr(e.args), repr(e.names)):
        assert SEC.decode() not in text
    return e


def test_secret_in_new_file_blocks_push(repo: Tuple[Path, str, Path]) -> None:
    bare, _sha, ws = repo
    (ws / "new.txt").write_text("key=" + SEC.decode() + "\n")
    e = scan_push_error(ws, bare, {"TOK": SEC, "OTHER": b"not-present-anywhere"})
    assert e.names == ("TOK",)
    assert agent_refs(bare) == []


def test_secret_in_file_name_blocks_push(repo: Tuple[Path, str, Path]) -> None:
    bare, _sha, ws = repo
    (ws / ("n-" + SEC.decode() + ".txt")).write_text("harmless\n")
    assert scan_push_error(ws, bare, {"TOK": SEC}).names == ("TOK",)
    assert agent_refs(bare) == []


def test_secret_in_commit_message_blocks_push(repo: Tuple[Path, str, Path]) -> None:
    bare, sha, ws = repo
    (ws / "new.txt").write_text("harmless\n")
    with pytest.raises(checkouts.SecretHit):
        push_branch(ws, bare, "p", "s", "msg " + SEC.decode(), base=sha, secrets={"TOK": SEC})
    assert agent_refs(bare) == []


def test_secret_in_workers_own_intermediate_commit_blocks_push(
    repo: Tuple[Path, str, Path],
) -> None:
    """Deleted again before the final tree: only a scan of every new object sees it."""
    bare, sha, ws = repo
    (ws / "tmp.txt").write_text(SEC.decode())
    git("add", "-A", cwd=ws)
    git("commit", "-q", "-m", "oops", cwd=ws)
    (ws / "tmp.txt").unlink()
    (ws / "new.txt").write_text("fine\n")
    with pytest.raises(checkouts.SecretHit):
        push_branch(ws, bare, "p", "s", "msg", base=sha, secrets={"TOK": SEC})
    assert agent_refs(bare) == []


def test_secret_split_across_chunk_boundary(
    repo: Tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, _sha, ws = repo
    monkeypatch.setattr(secretscan, "SCAN_CHUNK", 7)
    (ws / "new.txt").write_text("0123" + SEC.decode() + "89\n")
    assert scan_push_error(ws, bare, {"TOK": SEC}).names == ("TOK",)
    assert agent_refs(bare) == []


def test_secret_only_in_content_unchanged_since_base_is_not_a_hit(
    tmp_path: Path,
) -> None:
    bare, _ = make_staging(tmp_path)
    scratch = tmp_path / "staging-scratch"
    (scratch / "old.txt").write_text("legacy " + SEC.decode() + "\n")
    git("add", "-A", cwd=scratch)
    git("commit", "-q", "-m", "old", cwd=scratch)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=scratch)
    base = git("rev-parse", "HEAD", cwd=scratch)
    ws = tmp_path / "ws"
    clone_workspace(bare, base, ws)
    (ws / "new.txt").write_text("clean\n")
    got = push_branch(ws, bare, "p", "s", "msg", base=base, secrets={"TOK": SEC})
    assert got is not None and agent_refs(bare) == SIGNATURE


def test_scan_runs_after_commit_and_before_push(
    repo: Tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, sha, ws = repo
    seen: List[Tuple[str, str]] = []
    heads: List[str] = []
    real = checkouts.scan_push

    def spy(workspace: Path, base: str, head: str, secrets: Any) -> None:
        seen.append((base, git("log", "--format=%s", "-1", head, cwd=workspace)))
        heads.append(head)
        assert agent_refs(bare) == []  # nothing is pushed yet
        real(workspace, base, head, secrets)

    monkeypatch.setattr(checkouts, "scan_push", spy)
    (ws / "new.txt").write_text("x\n")
    got = push_branch(ws, bare, "p", "s", "the msg", base=sha, secrets={})
    assert got is not None and seen == [(sha, "the msg")]
    # F2: the pushed object set is exactly the scanned one
    assert heads == [got] and git("rev-parse", "refs/heads/agent/p/s", cwd=bare) == got


def test_scan_failure_pushes_nothing(
    repo: Tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, sha, ws = repo
    (ws / "new.txt").write_text("x\n")

    def dead(ws: Path) -> "subprocess.Popen[bytes]":
        return subprocess.Popen(
            ["/bin/sh", "-c", "exit 3"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

    monkeypatch.setattr(checkouts, "_cat_file", dead)
    with pytest.raises(OSError):
        push_branch(ws, bare, "p", "s", "m", base=sha, secrets={"TOK": SEC})
    assert agent_refs(bare) == []


def test_push_branch_requires_base_and_secrets(repo: Tuple[Path, str, Path]) -> None:
    bare, _sha, ws = repo
    with pytest.raises(TypeError):
        push_branch(ws, bare, "p", "s", "m")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        push_branch(ws, bare, "p", "s", "m", base=_sha)  # type: ignore[call-arg]


def test_receive_pack_child_gets_safe_directory(
    repo: Tuple[Path, str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receive-pack child is a fresh git: -c safe.directory on the local push does not reach it."""
    import shlex

    bare, _sha, ws = repo
    seen: List[List[str]] = []

    def spy(argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        if "push" in argv:
            seen.append(argv)
        return _RUN(argv, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    (ws / "new.txt").write_text("x\n")
    assert pb(ws, bare, "p", "s", "msg") is not None
    (rp,) = [a for a in seen[0] if a.startswith("--receive-pack=")]
    words = shlex.split(rp.split("=", 1)[1])
    assert "core.hooksPath=/dev/null" in words
    assert "safe.directory=" + os.path.realpath(bare) in words
    assert words[-1] == "receive-pack"


def test_upload_pack_child_gets_safe_directory(
    repo: Tuple[Path, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """clone and fetch from staging start an upload-pack child that needs its own safe.directory."""
    import shlex

    bare, _sha, _ws = repo
    seen: List[List[str]] = []

    def spy(argv: List[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
        if "clone" in argv or "fetch" in argv:
            seen.append(argv)
        return _RUN(argv, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    assert refresh_checkout(bare, tmp_path / "co")  # clone, then fetch
    assert len(seen) == 2
    for argv in seen:
        (up,) = [a for a in argv if a.startswith("--upload-pack=")]
        words = shlex.split(up.split("=", 1)[1])
        assert "core.hooksPath=/dev/null" in words
        assert "safe.directory=" + os.path.realpath(bare) in words
        assert words[-1] == "upload-pack"
