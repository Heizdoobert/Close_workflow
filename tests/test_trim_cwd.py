"""C1: a prompt-only claude call runs from an empty scratch dir outside the worktree, so claude -p does not load the
worktree's CLAUDE.md files, and it gets a short --system-prompt. Calls that read the repo keep the worktree and the default prompt."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from flow_engine import agents

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")


@pytest.fixture
def seen(monkeypatch, tmp_path):
    """Fakes the claude subprocess: records (cmd, cwd seen by the process, whether that cwd existed during the call)."""
    out = {"calls": [], "wrap": []}
    monkeypatch.setattr(agents, "claude_bin", lambda: "claude")
    monkeypatch.setattr(agents.sandbox, "available", lambda: None)
    monkeypatch.setattr(agents.sandbox, "warn_no_sandbox", lambda: None)

    def fake_run(cmd, o, stdin=None, env=None):
        (tmp_path / "CLAUDE.md").write_text("repo rules")
        out["calls"].append((cmd, o.workdir, os.path.isdir(o.workdir)))
        if out.get("timeout"):
            raise subprocess.TimeoutExpired(cmd, o.timeout)
        return subprocess.CompletedProcess(cmd, 0, '{"type": "result", "result": "{}", "usage": {}}', "")
    monkeypatch.setattr(agents, "_run", fake_run)
    return out


def _has(cmd, flag):
    return flag in cmd


def test_prompt_only_claude_call_runs_outside_the_worktree_in_an_empty_dir(seen, tmp_path):
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    cmd, cwd, existed = seen["calls"][0]
    assert existed and cwd != str(tmp_path)
    assert not os.path.exists(os.path.join(cwd, "CLAUDE.md"))
    assert not os.path.exists(cwd)  # removed after the call
    assert cmd[cmd.index("--system-prompt") + 1].startswith("You are a careful reviewer")


def test_scratch_dir_is_removed_even_when_the_call_times_out(seen, tmp_path):
    seen["timeout"] = True
    res = agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    _cmd, cwd, _existed = seen["calls"][0]
    assert res.error and not os.path.exists(cwd)


def test_read_repo_call_keeps_the_worktree_and_the_default_prompt(seen, tmp_path):
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True, read_repo=True))
    cmd, cwd, _ = seen["calls"][0]
    assert cwd == str(tmp_path) and not _has(cmd, "--system-prompt")


def test_step_call_keeps_the_worktree_and_the_default_prompt(seen, tmp_path):
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS))
    cmd, cwd, _ = seen["calls"][0]
    assert cwd == str(tmp_path) and not _has(cmd, "--system-prompt")


def test_sandbox_still_binds_the_worktree_not_the_scratch_dir(seen, tmp_path, monkeypatch):
    monkeypatch.setattr(agents.sandbox, "available", lambda: "bwrap")
    monkeypatch.setattr(agents.sandbox, "wrap", lambda argv, workdir, claude=True: seen["wrap"].append(workdir) or argv)
    agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    assert seen["wrap"] == [str(tmp_path)]
    assert seen["calls"][0][1] != str(tmp_path)


def test_scratch_dir_is_removed_when_sandbox_wrap_raises(seen, tmp_path, monkeypatch):
    made = []
    real_mkdtemp = agents.tempfile.mkdtemp
    monkeypatch.setattr(agents.tempfile, "mkdtemp", lambda **kw: made.append(real_mkdtemp(**kw)) or made[-1])
    monkeypatch.setattr(agents.sandbox, "available", lambda: "bwrap")

    def boom(argv, workdir, claude=True):
        raise RuntimeError("wrap failed")
    monkeypatch.setattr(agents.sandbox, "wrap", boom)
    with pytest.raises(RuntimeError):
        agents.run_claude("haiku", "p", agents.Opts(str(tmp_path), tools=agents.READ_TOOLS, prompt_only=True))
    assert len(made) == 1 and not os.path.exists(made[0])


def test_tmpdir_inside_the_worktree_still_gives_a_cwd_outside_it(seen, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(agents.tempfile, "tempdir", str(wt))  # TMPDIR pointing into the worktree
    agents.run_claude("haiku", "p", agents.Opts(str(wt), tools=agents.READ_TOOLS, prompt_only=True))
    _cmd, cwd, existed = seen["calls"][0]
    assert existed
    assert wt.resolve() not in Path(cwd).resolve().parents and Path(cwd).resolve() != wt.resolve()
