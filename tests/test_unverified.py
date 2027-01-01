"""A closed plan lists the steps that count as done without evidence. Record only: the result does not change."""
import io
import json
import subprocess
import sys

import pytest
import test_plan
from test_plan import sh, step

from flow_engine import gate, plan

env = test_plan.env  # the fixture: repo, fake agents, temp home


def _add_tests(repo):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-q", "-m", "tests")


def _run(env, capsys):
    env.script([step("s1", files=["a.py"])], {"s1": {"files": {"a.py": "A = 1\n"}}})
    pid = plan.create("g")
    capsys.readouterr()
    assert plan.approve(pid, wait_for=True) == "done"
    d = env.home / "plans" / pid
    return json.loads((d / "state.json").read_text(encoding="utf-8"))["unverified"], capsys.readouterr().err, (d / "report.md").read_text(encoding="utf-8")


def _check(result, reason):
    items, out, rep = result
    assert items == [{"step": "s1", "title": "do s1", "reason": reason}]
    want = f"Chưa kiểm chứng: 1\n- [s1] do s1: {reason}\n"
    assert want in out and want in rep


def test_missing_pytest_is_listed(env, monkeypatch, capsys):
    _add_tests(env.repo)
    real = gate._run

    def no_pytest(root, cmd, **kw):
        if "pytest" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "No module named pytest")
        return real(root, cmd, **kw)

    monkeypatch.setattr(gate, "_run", no_pytest)
    _check(_run(env, capsys), "pytest not installed (lúc chạy bước)")


def test_repo_without_tests_is_listed(env, capsys):
    _check(_run(env, capsys), "no tests found (lúc chạy bước)")


def test_step_without_acceptance_is_listed(env, monkeypatch, capsys):
    _add_tests(env.repo)
    monkeypatch.setattr(plan, "trivial_acceptance_reason", lambda cmd: "")  # approve() refuses an empty command; the runner still handles one
    real = plan.validate

    def blank(p, *a, **kw):
        for s in p["steps"]:
            s["acceptance"] = ""
        return real(p, *a, **kw)

    monkeypatch.setattr(plan, "validate", blank)
    _check(_run(env, capsys), "không có lệnh acceptance")


def test_plan_with_full_evidence_lists_nothing(env, capsys):
    _add_tests(env.repo)
    items, out, rep = _run(env, capsys)
    assert items == []
    assert "Chưa kiểm chứng: 0\n" in out and "Chưa kiểm chứng: 0\n" in rep


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), BrokenPipeError(32, "Broken pipe")])
def test_a_broken_stderr_does_not_lose_the_result(env, monkeypatch, error):
    class Broken(io.StringIO):
        def write(self, text):
            if "Chưa kiểm chứng" in text:
                raise error
            return len(text)

    env.script([step("s1", files=["a.py"])], {"s1": {"files": {"a.py": "A = 1\n"}}})
    pid = plan.create("g")
    monkeypatch.setattr(sys, "stderr", Broken())
    assert plan.approve(pid, wait_for=True) == "done"
    d = env.home / "plans" / pid
    assert json.loads((d / "state.json").read_text(encoding="utf-8"))["status"] == "done"
    assert (d / "report.md").is_file()


@pytest.mark.parametrize("recorded, want", [({}, ["s1"]), ({"tests_skipped": ""}, [])])
def test_a_step_with_no_gate_run_of_its_own_takes_the_integration_result(recorded, want):
    state = {"steps": {"s1": {"status": "done", **recorded}, "s2": {"status": "failed"}}, "integration": {"tests_skipped": "no tests found"}}
    steps = {"steps": [{"id": i, "title": i, "acceptance": "x"} for i in ("s1", "s2")]}
    assert [u["step"] for u in plan._unverified(steps, state)] == want
