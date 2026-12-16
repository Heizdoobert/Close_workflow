"""Fake Redis (RESP over TCP) so the suite needs no Redis, Docker or network."""

import os
import re
import socketserver
import sys
import threading

import pytest

from flow_engine import engine, human

# flowexec and agentbridge are Linux-only by design (uid split, bwrap sandbox, fcntl/termios):
# their tests cannot even import elsewhere, so do not collect them off Linux.
collect_ignore = [] if sys.platform.startswith("linux") else ["flowexec", "agentbridge"]

# The developer's real .env / config.toml leak into os.environ at import time
# (engine.load_env / load_config): FLOW_BACKENDS then points every test at a
# live backend instead of the fake claude/agy scripts, and FLOW_REQUIRE_MODEL=1
# makes `flow-task plan` refuse before the brief check runs. CI has no .env, so
# these tests must never depend on the host's configuration.
_CONFIG_ENV = re.compile(r"^(FLOW_[A-Z_0-9]*|OPENAI_API_KEY|ANTHROPIC_API_KEY)$")


@pytest.fixture(autouse=True)
def isolated_worktree_root(tmp_path_factory, monkeypatch):
    """Step worktrees go to $XDG_CACHE_HOME/flow/wt: point it at a per-test dir so no test writes to the real ~/.cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))


@pytest.fixture(autouse=True)
def isolated_config_env(monkeypatch):
    """Remove every flow/model/backend env var a test does not set itself.

    FLOW_SLOT_DIR is kept: isolated_agent_slots sets it per-test and the tests
    gate runs this suite inside a runner where it matters.
    """
    for k in [k for k in os.environ if _CONFIG_ENV.match(k) and k != "FLOW_SLOT_DIR"]:
        monkeypatch.delenv(k, raising=False)


def pytest_configure(config):
    config.addinivalue_line("markers", "no_human: run the test without the default human grant")


@pytest.fixture(autouse=True)
def _human_grant(request):
    if request.node.get_closest_marker("no_human"):
        yield
        return
    with human.grant():
        yield


class _Handler(socketserver.StreamRequestHandler):
    def _cmd(self):
        head = self.rfile.readline()
        if not head:
            return None
        args = []
        for _ in range(int(head[1:])):
            n = int(self.rfile.readline()[1:])
            args.append(self.rfile.read(n + 2)[:-2].decode())
        return args

    def handle(self):
        db, pw = self.server.db, self.server.password
        authed = pw is None
        while (a := self._cmd()) is not None:
            c = a[0].upper()
            if c == "AUTH":
                authed = a[1] == pw
                out = b"+OK\r\n" if authed else b"-ERR invalid password\r\n"
            elif not authed:
                out = b"-NOAUTH Authentication required.\r\n"
            elif c == "PING":
                out = b"+PONG\r\n"
            elif c == "SET":
                db[a[1]] = a[2]
                out = b"+OK\r\n"
            elif c == "GET":
                v = db.get(a[1])
                out = b"$-1\r\n" if v is None else b"$%d\r\n%s\r\n" % (len(v.encode()), v.encode())
            elif c == "EXISTS":
                out = b":%d\r\n" % (a[1] in db)
            elif c == "HSET":
                db.setdefault(a[1], {}).update(dict(zip(a[2::2], a[3::2])))
                out = b":1\r\n"
            elif c == "HGETALL":
                flat = [x for kv in db.get(a[1], {}).items() for x in kv]
                out = b"*%d\r\n" % len(flat) + b"".join(b"$%d\r\n%s\r\n" % (len(x.encode()), x.encode()) for x in flat)
            elif c == "EXPIRE":
                out = b":1\r\n"
            else:
                out = b"-ERR unknown command\r\n"
            self.wfile.write(out)


@pytest.fixture(autouse=True)
def isolated_agent_memory(monkeypatch, tmp_path_factory):
    """Every test gets its own agent-system DB; the user's real memory is never touched."""
    db_dir = tmp_path_factory.mktemp("agent_db")
    monkeypatch.setenv("AGENT_SYSTEM_DB_DIR", str(db_dir))
    return db_dir


@pytest.fixture(autouse=True)
def isolated_flow_log(monkeypatch, tmp_path_factory):
    """Flow log lines (engine.log, API call lines) go to a temp dir, never the repo's logs/."""
    logs = tmp_path_factory.mktemp("flow_logs")
    monkeypatch.setattr(engine, "LOGS", logs)
    monkeypatch.setattr(engine, "LOG", logs / "flow_engine.log")
    return logs


@pytest.fixture(autouse=True)
def isolated_agent_slots(monkeypatch, tmp_path_factory):
    """A plan runner's knobs and the machine-wide agent slots never reach a test: the tests gate runs this suite inside a runner,
    and its FLOW_PARALLEL=1 made the plans built by the tests run their steps one at a time."""
    for k in ("FLOW_PARALLEL", "FLOW_MAX_AGENTS"):
        monkeypatch.delenv(k, raising=False)
    slots = tmp_path_factory.mktemp("agent_slots")
    monkeypatch.setenv("FLOW_SLOT_DIR", str(slots))
    return slots


@pytest.fixture
def fake_redis(monkeypatch, tmp_path):
    # These tests assert on the fake RESP server's dict directly, so they pin the
    # opt-in Redis broker path; the SQLite default has its own tests (test_queue_store.py).
    monkeypatch.setenv("FLOW_QUEUE", "redis")
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads, srv.db, srv.password = True, {}, "s3cret"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", str(srv.server_address[1]))
    monkeypatch.setenv("REDIS_PASSWORD", "s3cret")
    monkeypatch.setattr(engine, "ROOT", tmp_path)
    monkeypatch.setattr(engine, "INCOMING", tmp_path / "incoming_tasks")
    monkeypatch.setattr(engine, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(engine, "LOG", tmp_path / "logs" / "flow_engine.log")
    yield srv
    srv.shutdown()
