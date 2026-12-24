"""A retrying agent must be told what failed: the failed gates' findings, files or pytest output reach the retry text."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_feedback_loop import _prompts, loop_env  # noqa: F401  (engine path: real gates, fake claude)
from test_plan import env, step  # noqa: F401  (plan path: fake-agent fixture)

from flow_engine import engine, gate, plan

FAKE_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path, test_body):
    (path / "tests").mkdir()
    (path / "tests" / "test_x.py").write_text(test_body, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")


def _py(code):
    # acceptance runs under bash on POSIX and under cmd.exe on Windows: only double quotes work on both, so code uses single quotes
    return f'"{sys.executable}" -c "{code}"'


@pytest.mark.skipif(sys.platform == "win32", reason="fake claude is a POSIX script")
def test_failing_test_name_reaches_the_engine_retry(loop_env):
    repo, state = loop_env
    ok, rec = engine.execute("910002", "fix calc")
    assert ok and rec["attempts"] == 2
    assert "test_f" in _prompts(state)[1].split("Your previous attempt failed these automated checks")[1]


def test_failing_test_name_reaches_the_plan_retry(env, monkeypatch):
    _repo(env.repo, "from calc import f\n\n\ndef test_f_doubles():\n    assert f(2) == 4\n")
    seen = []
    real = plan.agents.call
    monkeypatch.setattr(plan.agents, "call", lambda chain, prompt, o, t: (seen.append(prompt), real(chain, prompt, o, t))[1])
    env.script([step("s1", files=["calc.py"])],
               {"s1": {"files": {"calc.py": "def f(x):\n    return x\n"}, "fixed_files": {"calc.py": "def f(x):\n    return x * 2\n"}}})
    plan.approve(plan.create("g"), wait_for=True)
    retry = next(p for p in seen if "Your previous attempt failed these automated checks" in p)
    assert "test_f_doubles" in retry


def test_syntax_file_is_named_and_a_secret_in_pytest_output_is_masked(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _repo(tmp_path, f"def test_leak():\n    print('{FAKE_KEY[:4]}' + '{FAKE_KEY[4:]}')\n    assert False\n")
    (tmp_path / "broken.py").write_text("def (:\n", encoding="utf-8")
    res = gate.run_gates(str(tmp_path))
    text = gate.failures(res)
    assert '"syntax": broken.py' in text and "test_leak" in text
    assert FAKE_KEY not in text and FAKE_KEY not in "\n".join(res["gates"]["tests"]["tail"])


def test_each_failed_gate_keeps_its_share_and_passing_gates_add_nothing():
    res = {"ok": False, "gates": {"secrets": {"ok": True, "findings": ["p" * 9000]},
                                  "blast_radius": {"ok": False, "findings": ["f" * 9000]},
                                  "tests": {"ok": False, "tail": ["x" * 9000, "FAILED tests/test_x.py::test_last"]}}}
    text = gate.failures(res)
    assert len(text) <= 1500 and "p" * 20 not in text and "f" * 600 in text and text.endswith("::test_last")


def test_noisy_stderr_does_not_remove_stdout(tmp_path):
    code = "import sys; print('FAILED test_name'); sys.stderr.write('noise ' * 500 + 'LASTERR'); sys.exit(1)"
    r = plan.accept({"acceptance": _py(code)}, str(tmp_path))
    assert "FAILED test_name" in r["tail"] and r["tail"].endswith("LASTERR") and len(r["tail"]) <= 600


def _recipes(monkeypatch):
    seen = []
    monkeypatch.setattr(plan.bridge, "get_recipe", lambda names: "")
    monkeypatch.setattr(plan.bridge, "record_recipe", lambda names, text: seen.append(text))
    return seen


def test_plan_recipe_names_the_failed_test(env, monkeypatch):
    _repo(env.repo, "from calc import f\n\n\ndef test_f_doubles():\n" + "    # padding\n" * 40 + "    assert f(2) == 4\n")
    seen = _recipes(monkeypatch)
    env.script([step("s1", files=["calc.py"])], {"s1": {"files": {"calc.py": "def f(x):\n    return x\n"}}})
    plan.approve(plan.create("g"), wait_for=True)
    assert "test_f_doubles" in seen[0]


def test_plan_recipe_keeps_the_end_of_an_acceptance_failure(env, monkeypatch):
    seen = _recipes(monkeypatch)
    code = "print('noise ' * 200 + 'LAST' + 'ERR'); raise SystemExit(1)"
    env.script([step("s1", files=["a.py"], acc=_py(code))], {"s1": {"files": {"a.py": "X = 1\n"}}})
    plan.approve(plan.create("g"), wait_for=True)
    assert "LASTERR" in seen[0]


@pytest.mark.skipif(sys.platform == "win32", reason="fake claude is a POSIX script")
def test_saved_gate_text_names_a_gate_after_a_long_tests_tail(loop_env, monkeypatch):
    res = {"ok": False, "gates": {"tests": {"ok": False, "tail": ['"x" ' * 50] * 30}, "constraints": {"ok": False, "findings": ["lost assert"]},
                                  "critic": {"ok": True, "skipped": "off"}}}
    monkeypatch.setattr(engine.gate, "run_gates", lambda workdir: res)
    engine.execute("910003", "fix calc")
    text = engine.status("910003")["gate"]
    saved = json.loads(text)
    assert len(text) <= 1000 and saved["gates"] == {"tests": {"ok": False}, "constraints": {"ok": False}, "critic": {"ok": True, "skipped": "off"}}
    assert "lost assert" in saved["failures"]


def test_conftest_import_error_reaches_the_retry_text(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text("import no_such_module_cw7\n", encoding="utf-8")
    (tmp_path / "tests" / "test_x.py").write_text("def test_f():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    assert "no_such_module_cw7" in gate.failures(gate.run_gates(str(tmp_path)))


def test_cut_lists_and_output_are_marked():
    def shown(**gate_result):
        return gate.failures({"ok": False, "gates": {"g": {"ok": False, **gate_result}}}, 300)

    for text, mark in ((shown(files=[f"pkg/mod{i}.py" for i in range(200)]), "[more not shown]"), (shown(findings=["f"] * 9), "[more not shown]"),
                       (shown(findings=["f" * 900]), "[cut]"), (shown(tail=["x" * 900]), "[cut]")):
        assert mark in text and "+" not in text and len(text) <= 300


def _attempts(env, monkeypatch, write=lambda wd, n: None, acc=None):
    """(stuck, attempts) of one plan step with 5 attempts; write(worktree, n) is what attempt n leaves there."""
    monkeypatch.setenv("FLOW_RETRIES", "4")
    n, real = [0], plan.agents.call

    def call(chain, prompt, o, trace):
        out = real(chain, prompt, o, trace)
        if "please do s1" in prompt:
            n[0] += 1
            write(Path(o.workdir), n[0])
        return out

    monkeypatch.setattr(plan.agents, "call", call)
    env.script([step("s1", files=["a.py"], acc=acc)], {"s1": {"files": {"a.py": "X = 1\n"}}})
    pid = plan.create("g")
    plan.approve(pid, wait_for=True)
    ev = json.loads((env.home / "plans" / pid / "state.json").read_text(encoding="utf-8"))["steps"]["s1"]
    return bool(ev.get("stuck")), len(ev["attempts"])


def test_a_random_temporary_path_in_the_tests_output_is_stuck(env, monkeypatch):
    _repo(env.repo, "import uuid\n\n\ndef test_f():\n    assert '/tmp/tmp' + uuid.uuid4().hex[:8] == ''\n")
    assert _attempts(env, monkeypatch) == (True, 3)


def test_another_missing_file_on_each_attempt_is_not_stuck(env, monkeypatch):
    def write(wd, n):
        (wd / "a.py").write_text(f"X = {['index.html', 'style.css', 'app.js', ''][min(n, 4) - 1]!r}\n", encoding="utf-8")

    acc = _py("import sys; from a import X; sys.exit('No such file: /tmp/out/' + X if X else 0)")
    assert _attempts(env, monkeypatch, write, acc) == (False, 4)


def test_removing_one_suppression_marker_per_attempt_is_not_stuck(env, monkeypatch):
    marker = "  # type" + ": ignore"

    def write(wd, n):
        (wd / "a.py").write_text(f"X = 1{marker}\n" * max(4 - n, 0) + "X = 1\n", encoding="utf-8")

    assert _attempts(env, monkeypatch, write) == (False, 4)


def test_noisy_stderr_of_random_length_before_the_same_end_is_stuck(env, monkeypatch):
    acc = _py("import random, sys; sys.stderr.write('noise ' * random.randint(200, 400) + 'END'); sys.exit(1)")
    assert _attempts(env, monkeypatch, acc=acc) == (True, 3)
