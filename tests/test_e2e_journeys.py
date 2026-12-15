"""End-to-end journeys through the real stack. Only the LLM CLI and the HTTP endpoint are fakes.

Journey 1: `python -m flow_engine enqueue` (a real subprocess) -> the listener's per-file step (engine._process)
-> execute -> done, read back through `python -m flow_engine status`.
Journey 2: a prompt-only call through agents.call: the api backend answers while healthy, then 503s open its
circuit breaker and the chain falls to the claude fake, which answers; the breaker-open call never reaches the server.

Isolation: HOME and FLOW_HOME are temp dirs, the queue is SQLite (no Redis), the API endpoint is 127.0.0.1.
No real sleeps: the chain's sleep is a no-op and the breaker cool-down (60 s) is never reached.
"""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import fake_api
import pytest

from flow_engine import agents, api, engine

REPO = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
KEY = "sk-e2e-not-a-real-key"
MODEL = "anthropic/claude-haiku"
CLAUDE = "claude:claude-haiku-5-5"
# The fake CLI is a shell launcher (#!/bin/sh): Windows cannot run it (WinError 193).
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="fake claude is a POSIX shell launcher")
ANSWER = "Read `src/app.py:2` and `src/app.py:99`; `src/missing.py` was removed.\n"

# fake_claude.py only answers step, plan, interview, persona, scout and review prompts; a plain task
# prompt makes it crash on the "Your step" regex. This stub answers any prompt with ANSWER instead.
STUB = "import json, sys\nsys.stdin.read()\nprint(json.dumps({'type': 'result', 'is_error': False, 'result': %r, 'total_cost_usd': 0.001, 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n" % ANSWER


def launcher(d, src):
    """Shell wrapper that runs a fake with this interpreter, as tests/test_agents.py does."""
    w = Path(d) / (Path(src).stem + ".sh")
    w.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, src))
    w.chmod(w.stat().st_mode | stat.S_IEXEC)
    return str(w)


def clean_env(tmp_path, home, **extra):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "userhome"), "FLOW_HOME": str(home), "PYTHONPATH": str(REPO),
           "FLOW_ASK_USER": "0", "FLOW_RECALL": "0", "FLOW_LEARN": "0", "FLOW_RATE_LIMIT": "0",
           "AGENT_SYSTEM_DB_DIR": str(tmp_path / "agent_db"), "FLOW_SLOT_DIR": str(tmp_path / "slots")}
    env.update(extra)
    return env


def flow(args, cwd, env):
    return subprocess.run([sys.executable, "-m", "flow_engine", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


def flow_status(work, env, tid):
    res = flow(["status", tid], work, env)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def exec_records(log_path, tid):
    lines = [x for x in log_path.read_text(encoding="utf-8").splitlines() if x.startswith("{")]  # JSON lines only; "[ts] ... -> stored" is plain text
    return [r for r in map(json.loads, lines) if r.get("event") == "exec" and r.get("task_id") == tid]


@POSIX_ONLY
def test_enqueue_listener_done_with_cited_missing(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / "src" / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "claude_stub.py").write_text(STUB)
    stub = launcher(tmp_path, str(tmp_path / "claude_stub.py"))  # a shell launcher: a shebang cannot hold this repo's path (it has a space)
    env = clean_env(tmp_path, home, FLOW_CLAUDE=stub)

    enq = flow(["enqueue", "summarise the app"], work, env)
    assert enq.returncode == 0, enq.stderr
    tid = enq.stdout.strip()
    assert tid.isdigit()
    assert flow_status(work, env, tid)["status"] == "queued"
    inbox = home / "incoming_tasks" / f"{tid}.txt"
    assert inbox.read_text(encoding="utf-8") == "summarise the app"

    # Listener side, in process: the real per-file step. The spy reads the status the task has while its agent runs.
    seen, real_call = [], agents.call

    def spy(chain, prompt, o, trace=None, sleep=time.sleep):
        seen.append(engine.status(tid)["status"])
        return real_call(chain, prompt, o, trace, sleep)

    monkeypatch.setattr(agents, "call", spy)
    monkeypatch.setattr(engine, "ROOT", home)
    monkeypatch.setattr(engine, "INCOMING", home / "incoming_tasks")
    monkeypatch.setattr(engine, "LOGS", home / "logs")
    monkeypatch.setattr(engine, "LOG", home / "logs" / "flow_engine.log")
    monkeypatch.setenv("FLOW_CLAUDE", stub)
    engine._process(inbox, engine.redis())

    assert seen == ["running"]
    assert not inbox.exists()
    assert len(list((home / "incoming_tasks" / "processed").glob(f"*_{tid}.txt"))) == 1

    st = flow_status(work, env, tid)
    assert st["status"] == "done"
    assert st["result"] == ANSWER
    answer_file = home / "logs" / f"{tid}.md"
    assert answer_file.read_text(encoding="utf-8") == ANSWER

    (rec,) = exec_records(home / "logs" / "flow_engine.log", tid)
    assert rec["status"] == "done" and rec["attempts"] == 1 and rec["backend"].startswith("claude:")  # no --model: the default claude model
    assert rec["result_file"] == str(answer_file)
    # src/app.py:2 exists, src/app.py:99 is past its end, src/missing.py does not exist
    assert rec["cited_missing"].split(", ") == ["src/app.py:99", "src/missing.py"]


@pytest.fixture
def api_world(monkeypatch, tmp_path):
    srv = fake_api.start()
    monkeypatch.setenv("FLOW_API_BASE_URL", srv.base)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("FLOW_API_RETRIES", "0")  # one request per call: each scripted 503 is one failed request, not a retry that succeeds
    monkeypatch.setenv("FAKE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FLOW_CLAUDE", launcher(tmp_path, str(HERE / "fake_claude.py")))
    monkeypatch.setenv("FLOW_SLOT_DIR", str(tmp_path / "slots"))
    for k in ("FLOW_BACKENDS", "FLOW_API_CACHE", "FLOW_PRICE_ANTHROPIC_CLAUDE_HAIKU"):
        monkeypatch.delenv(k, raising=False)
    api.breaker.clear()
    api.breaker_at.clear()
    api.cache.clear()
    yield srv
    srv.shutdown()
    srv.server_close()
    api.breaker.clear()
    api.breaker_at.clear()


@POSIX_ONLY
def test_api_503s_open_breaker_and_claude_fallback_answers(api_world, tmp_path, monkeypatch):
    srv = api_world
    monkeypatch.setenv("FAKE_REVIEW", '{"review":[],"simplify":[],"edge_cases":["answered by claude fallback"]}')
    trace = []
    prompt = "review and simplification agent: check the diff.\n+x = 1\n"
    chain = [f"api:{MODEL}", CLAUDE]

    def ask():
        return agents.call(chain, prompt, agents.Opts(str(tmp_path), prompt_only=True), trace, sleep=lambda s: None)

    res, _, api_tokens = ask()  # healthy endpoint: the api answers
    assert res.ok and res.backend == f"api:{MODEL}" and res.text == "hello world"
    assert api_tokens["input_tokens"] == 12 and api_tokens["output_tokens"] == 5

    claude_tokens = []
    for _ in range(api.BREAKER_LIMIT):
        srv.fail_next = 503
        res, _, t = ask()
        assert srv.fail_next is None  # the scripted 503 was served
        assert res.ok and res.backend == CLAUDE and "claude fallback" in res.text
        claude_tokens.append(t)
    assert api.breaker["anthropic"] == api.BREAKER_LIMIT

    srv.last_body = None  # breaker open: the next call must not reach the endpoint at all
    res, _, t = ask()
    assert res.ok and res.backend == CLAUDE
    assert srv.last_body is None
    claude_tokens.append(t)
    assert [e["error"] for e in trace if e["backend"] == f"api:{MODEL}"][-1] == "breaker open"

    # ledger: one api line per request that reached the endpoint (1 ok, 5 transient), none for the breaker-open call
    lines = [json.loads(x) for x in Path(engine.LOG).read_text(encoding="utf-8").splitlines() if '"event": "api"' in x]
    assert sorted(r["status"] for r in lines) == ["ok"] + ["transient"] * api.BREAKER_LIMIT
    assert sum(r["input_tokens"] for r in lines) == 12 and sum(r["output_tokens"] for r in lines) == 5

    # both backends' tokens are reported back to the caller: api 12/4/3/5 once, claude 10/0/0/5 per fallback call
    assert all(t["input_tokens"] == 10 and t["output_tokens"] == 5 for t in claude_tokens)
    assert len(claude_tokens) == api.BREAKER_LIMIT + 1
