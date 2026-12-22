"""Fakes for the flowexec runner tests (B2-T5): no root, bwrap, network or claude binary.

``FakeSpawner`` hands out ``FakeProc`` objects; a proc's ``on_start`` plays the worker's
file effects (workspace edits, files in /ctl) when the runner spawns it. Real git is used
for staging and workspaces. Everything lives under pytest's ``tmp_path``.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from planfix import BRIEF, mkplan, pol

from flow_engine.agentbridge.grants import write_grant
from flow_engine.agentbridge.planschema import sha256_hex
from flow_engine.flowexec.runner import Config, Job

TOKEN = b"FAKE-CLAUDE-TOKEN-0001"
GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@localhost",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@localhost",
}
Item = Union[str, Callable[[], str]]


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), env=GIT_ENV, check=True,
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    ).stdout.strip()  # fmt: skip


def make_staging(root: Path, name: str) -> Tuple[Path, str]:
    """Bare repo (HEAD names an absent ref) with one commit on main; returns (bare, sha)."""
    root.mkdir(parents=True, exist_ok=True)
    bare = root / (name + ".git")
    git("init", "-q", "--bare", "--initial-branch=staging-head-unused", str(bare), cwd=root)
    scratch = root / (name + "-scratch")
    git("clone", "-q", str(bare), str(scratch), cwd=root)
    (scratch / "a.txt").write_text("one\n")
    git("add", "-A", cwd=scratch)
    git("commit", "-q", "-m", "one", cwd=scratch)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=scratch)
    return bare, git("rev-parse", "HEAD", cwd=scratch)


class FakeClock:
    """``clock()`` is the time, ``sleep(s)`` records s and moves the time by s."""

    def __init__(self, t: float = 1_700_000_000.0) -> None:
        self.t = t
        self.sleeps: List[float] = []

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> str:
        self.t += s
        return ""

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s
        time.sleep(0.001)  # let the other step threads run


class FakeProc:
    """lines: str items, or callables run when reached (they return the line, "" = silence)."""

    def __init__(
        self,
        lines: Sequence[Item] = (),
        rc: int = 0,
        on_start: Optional[Callable[[Job], None]] = None,
    ) -> None:
        self._lines = list(lines)
        self.rc = rc
        self.on_start = on_start
        self.killed = False
        self.done = False

    def lines(self) -> Iterator[str]:
        for it in self._lines:
            if self.killed:
                return
            yield it() if callable(it) else it
        self.done = True

    def poll(self) -> Optional[int]:
        if self.killed:
            return -9
        return self.rc if self.done else None

    def kill(self) -> None:
        self.killed = True


def worker(
    report: str = "all good\n",
    files: Optional[Mapping[str, str]] = None,
    ctl: Optional[Mapping[str, str]] = None,
    lines: Sequence[Item] = (),
    rc: int = 0,
    requests: Optional[Mapping[int, str]] = None,
) -> FakeProc:
    """A worker that edits its workspace, writes /ctl files and exits with rc."""

    def go(job: Job) -> None:
        for name, text in (files if files is not None else {job.job_id + ".txt": "x\n"}).items():
            (job.workspace / name).write_text(text)
        (job.ctl / "report.md").write_text(report)
        for name, text in (ctl or {}).items():
            (job.ctl / name).write_text(text)
        for n, text in (requests or {}).items():
            (job.ctl / "requests" / ("%d.json" % n)).write_text(text)

    return FakeProc(lines, rc, go)


ProcOrFactory = Union[FakeProc, Callable[[Job], FakeProc]]


class FakeSpawner:
    """script: callable(job) -> FakeProc, or {job_id or "*": FakeProc | [FakeProc...] | callable}.

    A list is consumed one proc per spawn; a missing entry gives a default clean worker.
    """

    def __init__(self, script: object = None) -> None:
        self.script = script
        self.started: List[Job] = []
        self.procs: Dict[str, FakeProc] = {}
        self._lock = threading.Lock()

    def _pick(self, job: Job) -> FakeProc:
        s = self.script
        if callable(s):
            p: FakeProc = s(job)
            return p
        if isinstance(s, dict):
            with self._lock:
                base = re.sub(r"(\.h\d+)+$", "", job.job_id)  # a continuation shares its job's script
                v = s.get(job.job_id, s.get(base, s.get("*")))
                if isinstance(v, list):
                    v = v.pop(0) if v else None
            if isinstance(v, FakeProc):
                return v
            if callable(v):
                q: FakeProc = v(job)
                return q
        return worker()

    def start(self, job: Job) -> FakeProc:
        proc = self._pick(job)
        if proc.on_start is not None:
            proc.on_start(job)
        with self._lock:
            self.started.append(job)
            self.procs[job.job_id] = proc
        return proc


def step(sid: str, deps: Sequence[str] = (), model: str = "sonnet", **kw: object) -> Dict[str, object]:
    d: Dict[str, object] = {
        "id": sid, "brief": BRIEF, "model": model, "token_budget": 1000,
        "wall_time": 10**6, "max_children": 1, "depends_on": list(deps), "secrets": [],
        "inputs": [], "target_branch": "agent/demo/" + sid,
    }  # fmt: skip
    d.update(kw)
    return d


def mkcfg(
    tmp_path: Path,
    spawner: Optional[FakeSpawner] = None,
    clock: Optional[FakeClock] = None,
    secrets_on: bool = False,
) -> Config:
    clock = clock or FakeClock()
    state = tmp_path / "state"
    (state / "secrets" / "step").mkdir(parents=True)
    (state / "secrets" / "claude_token").write_bytes(TOKEN + b"\n")
    return Config(
        bridge=tmp_path / "bridge",
        state=state,
        approver_uid=os.getuid(),
        caps={"opus": 2, "sonnet": 3, "haiku": 4},
        clock=clock,
        sleep=clock.sleep,
        spawner=spawner or FakeSpawner(),
        policy=pol(tmp_path, secrets=secrets_on),
    )


def approved(
    tmp_path: Path,
    patch: Optional[Dict[str, object]] = None,
    secrets_on: bool = False,
    spawner: Optional[FakeSpawner] = None,
    clock: Optional[FakeClock] = None,
) -> Tuple[Config, str]:
    """Config + sha of a granted plan whose base_commit is a real commit in staging."""
    cfg = mkcfg(tmp_path, spawner, clock, secrets_on)
    _bare, base = make_staging(cfg.bridge / "staging", "Close_workflow")
    full: Dict[str, object] = {"base_commit": base, "steps.0.wall_time": 10**6}
    full.update(patch or {})
    raw = mkplan(full)
    sha = sha256_hex(raw)
    (cfg.bridge / "plans").mkdir()
    (cfg.bridge / "plans" / sha).write_bytes(raw)
    (cfg.bridge / "plans" / sha).chmod(0o444)
    grants = cfg.bridge / "grants"
    grants.mkdir()
    grants.chmod(0o750)
    write_grant(sha, grants, cfg.clock(), tty_ok=lambda: True)
    return cfg, sha


def agent_refs(cfg: Config) -> List[str]:
    out = git("for-each-ref", "--format=%(refname)", "refs/heads/agent", cwd=cfg.bridge / "staging" / "Close_workflow.git")
    return out.splitlines()


def ledger_text(cfg: Config, plan_id: str = "demo") -> str:
    p = cfg.bridge / "reports" / plan_id / "ledger.jsonl"
    return p.read_text() if p.exists() else ""
