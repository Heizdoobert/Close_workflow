"""End-to-end plan journeys with the fake agents: create -> approve -> run -> merge, and a runner killed mid-step then recovered.

Covered elsewhere (not repeated here): merge and the 16-step table in test_selftest.py, the SIGKILL resume through resume_stale
in test_plan.py, recover's unit rules in test_recover.py. This file adds the journey assertions those miss: state status, the step
commit on the result branch, the token ledger on the default path, and a real respawn of the runner by recover.
"""

import json
import os
import signal
import subprocess
import sys
import time

import pytest
from test_plan import env, sh, step  # noqa: F401  (env is the shared fake-agent fixture)

from flow_engine import engine, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")
LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="process groups and PR_SET_PDEATHSIG are Linux-only here")


def until(cond, what, timeout=30):
    """Poll cond() until it returns a truthy value; fail with what we waited for."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = cond()
        if v:
            return v
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {what}")


def runner_pids(pid):
    out = subprocess.run(["pgrep", "-f", f"flow_engine run {pid}"], capture_output=True, text=True).stdout.split()
    return [int(p) for p in out]


def lock_free(d):
    lk = engine.try_lock(d / "run.lock")
    if lk:
        lk.close()
        return True
    return False


def edit_state(d, **kw):
    st = json.loads((d / "state.json").read_text(encoding="utf-8"))
    st.update(kw)
    (d / "state.json").write_text(json.dumps(st), encoding="utf-8")
    return st


def read_state(d):
    return json.loads((d / "state.json").read_text(encoding="utf-8"))


def test_journey_create_approve_run_merge_and_evidence(env):
    env.script([step("s1", files=["a.py"], acc="test -f a.py")], {"s1": {"files": {"a.py": "1\n"}}})
    pid = plan.create("build a")
    d = env.home / "plans" / pid
    assert plan.approve(pid, wait_for=True) == "done"

    st = read_state(d)
    assert st["status"] == "done" and st["steps"]["s1"]["status"] == "done"
    commit = st["steps"]["s1"]["commit"]
    assert "step s1: do s1" in sh(env.repo, "git", "log", "--format=%s", f"flow/{pid}").splitlines()  # the step's own commit, under the merge
    assert sh(env.repo, "git", "show", f"flow/{pid}:a.py") == "1"
    assert sh(env.repo, "git", "rev-parse", "--short", f"flow/{pid}^").strip() == sh(env.repo, "git", "rev-parse", "--short", env.main_head)
    assert subprocess.run(["git", "merge-base", "--is-ancestor", commit, f"flow/{pid}"], cwd=str(env.repo)).returncode == 0  # the step commit is on the result branch

    rep = (d / "report.md").read_text(encoding="utf-8")
    rows = [x.split("|")[1].strip() for x in rep.splitlines() if x.startswith("| ") and x.split("|")[1].strip().isdigit()]
    assert rows == [str(i) for i in range(1, 17)]
    assert any(x.startswith("## Quyết định SHIP: ") and x.split(": ", 1)[1] in ("GO", "NO-GO") for x in rep.splitlines())

    assert st["calls"], "every agent call is in the ledger"
    for k, v in st["tokens"].items():
        assert v == sum(c.get(k, 0) for c in st["calls"]), k
    assert st["tokens"]["input_tokens"] > 0


@LINUX_ONLY
def test_journey_runner_killed_mid_step_is_recovered_and_orphan_agent_killed(env):
    env.script([step("s1", files=["a.py"], acc="test -f a.py")], {"s1": {"files": {"a.py": "1\n"}, "sleep": 2}})
    pid = plan.create("build a")
    d = env.home / "plans" / pid
    assert plan.approve(pid) == "started"
    until(lambda: len([c for c in env.calls() if c[0] == "step-start"]) == 1, "the agent to start")
    (runner,) = until(lambda: runner_pids(pid), "the runner process")
    os.killpg(os.getpgid(runner), signal.SIGKILL)  # the runner's whole process group; its agents die with it (PDEATHSIG)
    until(lambda: lock_free(d), "the dead runner to release its lock")

    # an orphan agent group the dead runner recorded: a stand-in that names claude, so recover may kill it
    orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "claude"], start_new_session=True)
    try:
        st = read_state(d)
        st["heartbeat"] = time.time() - 1000  # silent for longer than FLOW_STALE=1
        st["steps"]["s1"]["agent_pgids"] = [orphan.pid]
        (d / "state.json").write_text(json.dumps(st), encoding="utf-8")

        out = plan.recover()
        assert len(out) == 1 and out[0].startswith(f"resumed {pid} (running") and "killed 1 orphan agent group(s)" in out[0]
        assert orphan.wait(timeout=10) == -signal.SIGKILL
        until(lambda: read_state(d)["status"] in ("done", "failed", "partial"), "the resumed runner to finish")
        st = read_state(d)
        assert st["status"] == "done" and st["resumes"] == 1
        assert orphan.pid not in st["steps"]["s1"].get("agent_pgids", [])  # the dead runner's group is forgotten once handled
        assert sh(env.repo, "git", "show", f"flow/{pid}:a.py") == "1"
    finally:
        if orphan.poll() is None:
            orphan.kill()
            orphan.wait()


@LINUX_ONLY
def test_journey_runner_that_dies_again_past_the_cap_ends_failed_and_is_not_respawned(env, monkeypatch):
    monkeypatch.setenv("FLOW_MAX_RESUMES", "1")
    env.script([step("s1", files=["a.py"], acc="test -f a.py")], {"s1": {"files": {"a.py": "1\n"}, "sleep": 2}})
    pid = plan.create("build a")
    d = env.home / "plans" / pid
    assert plan.approve(pid) == "started"

    def kill_runner_mid_step(starts):
        until(lambda: len([c for c in env.calls() if c[0] == "step-start"]) == starts, f"agent start #{starts}")
        (runner,) = until(lambda: runner_pids(pid), "a runner process")
        os.killpg(os.getpgid(runner), signal.SIGKILL)
        until(lambda: lock_free(d), "the dead runner to release its lock")
        return runner

    kill_runner_mid_step(1)
    edit_state(d, heartbeat=time.time() - 1000)
    assert plan.recover() == [f"resumed {pid} (running, silent for 1000s)"]  # first death: one resume allowed

    kill_runner_mid_step(2)  # the respawned runner dies mid-step too
    edit_state(d, heartbeat=time.time() - 1000)
    assert plan.recover() == [f"gave up on {pid} after 1 resumes"]

    st = read_state(d)
    assert st["status"] == "failed" and "giving up" in st["error"]
    assert runner_pids(pid) == []  # no third runner was started
    assert plan.recover() == []  # a failed plan stays failed
    assert len([c for c in env.calls() if c[0] == "step-start"]) == 2
