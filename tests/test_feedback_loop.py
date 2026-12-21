"""Feedback loop: a planted-bad change fails the gates, and the gate output reaches the retry prompt that a real agent call sends.

The fake claude is a real subprocess (FLOW_CLAUDE) that records each prompt it is given. It writes the planted bad change
until the prompt carries the gate feedback, so a broken feedback channel leaves the task failed.
"""

import os
import stat
import subprocess
import sys

import pytest

from flow_engine import engine, intake

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake claude is a POSIX script")

FEEDBACK = "Your previous attempt failed these automated checks"
BAD = "def f(c):\n    return int(c) + 1\n"  # planted: the committed test expects f("4") == 4
GOOD = "def f(c):\n    return int(c)\n"
TEST = "from calc import f\n\n\ndef test_f():\n    assert f(\"4\") == 4\n"

FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
state = os.environ["FB_STATE"]
prompt = sys.stdin.read()
n = 1 + sum(1 for f in os.listdir(state) if f.startswith("prompt-"))
with open(os.path.join(state, f"prompt-{n}.txt"), "w", encoding="utf-8") as fh:
    fh.write(prompt)
fixed = "Your previous attempt failed these automated checks" in prompt
with open("calc.py", "w", encoding="utf-8") as fh:
    fh.write(os.environ["FB_GOOD"] if fixed else os.environ["FB_BAD"])
print(json.dumps({"type": "result", "is_error": False, "result": "wrote calc.py",
                  "total_cost_usd": 0.001, "usage": {"input_tokens": 10, "output_tokens": 5}}))
'''


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def loop_env(fake_redis, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text(GOOD, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    state = tmp_path / "state"
    state.mkdir()
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    launcher = tmp_path / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FLOW_CLAUDE", str(launcher))
    monkeypatch.setenv("FLOW_BACKENDS", "claude:fake")
    monkeypatch.setenv("FLOW_GATE", "1")
    monkeypatch.setenv("FLOW_RETRIES", "2")
    monkeypatch.setenv("FLOW_RECALL", "0")
    monkeypatch.setenv("FLOW_LEARN", "0")
    monkeypatch.setenv("FLOW_WORKDIR", str(repo))
    monkeypatch.setenv("FB_STATE", str(state))
    monkeypatch.setenv("FB_BAD", BAD)
    monkeypatch.setenv("FB_GOOD", GOOD)
    return repo, state


def _prompts(state):
    return [(state / f"prompt-{n}.txt").read_text(encoding="utf-8") for n in range(1, 1 + sum(1 for f in os.listdir(state) if f.startswith("prompt-")))]


def test_gate_output_reaches_the_retry_prompt_and_the_fix_passes(loop_env):
    repo, state = loop_env
    tid = "910001"
    with intake.transaction(engine.ROOT) as db:
        intake.store(db, "", {"task_id": tid, "message": "fix calc", "status": "queued", "timestamp": engine.now()})
    ok, rec = engine.execute(tid, "fix calc")
    prompts = _prompts(state)
    assert ok and rec["status"] == "done" and rec["attempts"] == 2, rec
    assert len(prompts) == 2 and FEEDBACK not in prompts[0] and FEEDBACK in prompts[1]
    retry = prompts[1]
    assert '"tests"' in retry and "1 failed" in retry  # the failing gate and the tail of its output
    assert (repo / "calc.py").read_text(encoding="utf-8") == GOOD
