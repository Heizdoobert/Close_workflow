"""B2-T5: the flowexec runner (spec 5.2, 5.3, 6.2, 6.3, 6.5, 6.6; P6, P20; GAP-16; F-14, F-18).

``prepare_run`` turns an approved plan into a Run (copy, re-validate the COPY, grant,
consume, ledger ``decision``); ``run_plan`` runs one thread per runnable step; ``run_step``
runs a step's workers (top-level, children, continuations) and maps what happens to a state.

Budget charging (S6): ``StepBudget`` is charged with the DELTA of ``WorkerMonitor.charged``
after each line, for every worker of the step. ``charged`` counts cache_read tokens again on
every turn, so this over-counts: that is the fail-safe direction (a step stops early, never late).

Locking: ``_Ctx.lock`` guards the step's budget, token total, proc list and abort flag.
Secret values live in memory (``_Ctx.secrets``) and never reach a log, ledger or exception text.
Python 3.9 compatible.
"""

from __future__ import annotations

import collections
import hashlib
import itertools
import json
import logging
import os
import queue
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import (
    Callable,
    Deque,
    Dict,
    Iterator,
    List,
    Optional,
    Protocol,
    Set,
    Tuple,
)

from flow_engine.agentbridge import APPROVER_UID, BRIDGE
from flow_engine.agentbridge.cli import _read_plan
from flow_engine.agentbridge.grants import check_grant, consume
from flow_engine.agentbridge.ledger import Ledger, LedgerError, events, verify
from flow_engine.agentbridge.planschema import (
    SHA_RE,
    Plan,
    PlanError,
    Policy,
    Step,
    sha256_hex,
    validate_plan,
)
from flow_engine.flowexec import children as ch
from flow_engine.flowexec import worker_sandbox
from flow_engine.flowexec.budget import (
    FLAG_NAME,
    Quota,
    StaleWatch,
    StepBudget,
    WorkerMonitor,
    detect_quota,
    quota_wait_until,
    resolve_handover,
)
from flow_engine.flowexec.checkouts import clone_workspace, push_branch, refresh_all
from flow_engine.flowexec.inputs import InputError, stage_inputs, write_index
from flow_engine.flowexec.secretscan import SecretHit, copy_report_files
from flow_engine.flowexec.worker_sandbox import (
    SandboxError,
    WorkerSpec,
    build_argv,
    build_env,
    claude_argv,
    probe,
)

STATE = Path("/var/lib/flowexec")
QUOTA_RETRY_MAX = 3
QUOTA_PAUSE_MAX_S = 6 * 3600
SLOT_POLL = 1.0
POLL_S = 5.0
REFRESH_S = 60.0
TAIL_LINES = 200  # ponytail: quota markers are read from the last lines only
MAX_SECRET = 64 * 1024
CAPS = {"opus": 2, "sonnet": 3, "haiku": 4}
STATES = (
    "PENDING_APPROVAL EXPIRED REFUSED_HASH_MISMATCH REFUSED_GRANT_CONSUMED QUEUED RUNNING "
    "STALE QUOTA_WAIT LEDGER_CORRUPT FAILED_INPUT_HASH FAILED_BUDGET FAILED_CONTEXT "
    "FAILED_SANDBOX FAILED_SECRET FAILED_WORKER FAILED_QUOTA_CAP DONE NOT_RUN"
).split()

log = logging.getLogger("flowexec")


class Proc(Protocol):
    def lines(self) -> Iterator[str]: ...

    def poll(self) -> Optional[int]: ...

    def kill(self) -> None: ...


@dataclass(frozen=True)
class Job:
    job_id: str
    step: Step
    depth: int
    tier: str
    workspace: Path
    ctl: Path
    flag_dir: Path
    brief: str
    resume_of: Optional[str]
    inputs: Tuple[Path, ...] = ()
    inputs_index: Optional[Path] = None
    secrets: Dict[str, bytes] = field(default_factory=dict, repr=False)
    token: str = field(default="", repr=False)


class Spawner(Protocol):
    def start(self, job: Job) -> Proc: ...


@dataclass
class Config:
    bridge: Path
    state: Path
    approver_uid: int
    caps: Dict[str, int]
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    spawner: Spawner
    policy: Policy = field(default_factory=Policy)
    policy_dir: Path = Path(worker_sandbox.POLICY_DIR)
    claude_dir: Path = Path("/opt/flowexec/claude")
    bwrap: str = "bwrap"
    refused: Set[str] = field(default_factory=set)  # shas not retried until a restart
    noted: Set[Tuple[str, str]] = field(default_factory=set)  # (sha, code) already logged


class Slots:
    """Global worker slots per tier (D-Q11); thread-safe."""

    def __init__(self, caps: Dict[str, int]) -> None:
        self._caps = dict(caps)
        self._used: Dict[str, int] = {}
        self._lock = threading.Lock()

    def try_acquire(self, tier: str) -> bool:
        with self._lock:
            if self._used.get(tier, 0) >= self._caps.get(tier, 0):
                return False
            self._used[tier] = self._used.get(tier, 0) + 1
            return True

    def release(self, tier: str) -> None:
        with self._lock:
            self._used[tier] = max(0, self._used.get(tier, 0) - 1)


@dataclass
class Run:
    plan: Plan
    sha: str
    ledger: Ledger
    live: Dict[str, str] = field(default_factory=dict)
    halt: threading.Event = field(default_factory=threading.Event)


# ---- files ----------------------------------------------------------------------


def _write(path: Path, data: bytes, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        while data:
            data = data[os.write(fd, data) :]
    finally:
        os.close(fd)


def _read_file(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise OSError("file too large")
    return data


def ensure_tmp(state: Path) -> Path:
    """The ``tmp`` dir under ``state`` (0700, a real dir owned by us) becomes TMPDIR and tempfile.tempdir (S2)."""
    p = state / "tmp"
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(p)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise RuntimeError("flowexec tmp is not a real directory owned by this user")
    os.chmod(p, 0o700)
    os.environ["TMPDIR"] = str(p)
    tempfile.tempdir = str(p)
    return p


# ---- plans ----------------------------------------------------------------------


def _validated(raw: bytes, sha: str, policy: Policy) -> Plan:
    if sha256_hex(raw) != sha:
        raise PlanError("REFUSED_HASH_MISMATCH")
    return validate_plan(raw, policy)


def check_plan(sha: str, bridge: Path, policy: Policy = Policy()) -> Plan:
    """Read, hash and validate ``plans/<sha>``; writes nothing."""
    if not SHA_RE.fullmatch(sha):
        raise PlanError("BAD_SHA")
    try:
        raw = _read_plan(bridge, sha)
    except OSError:
        raise PlanError("PLAN_UNREADABLE") from None
    return _validated(raw, sha, policy)


def prepare_run(sha: str, cfg: Config) -> Run:
    if not SHA_RE.fullmatch(sha):  # the sha becomes a path component below
        raise PlanError("BAD_SHA")
    try:
        raw = _read_plan(cfg.bridge, sha)
    except OSError:
        raise PlanError("PLAN_UNREADABLE") from None
    run_dir = cfg.state / "runs" / sha
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write(run_dir / "plan.json", raw)
    plan = _validated(_read_file(run_dir / "plan.json", len(raw)), sha, cfg.policy)  # the COPY
    now = cfg.clock()
    g = check_grant(sha, cfg.bridge / "grants", now, cfg.approver_uid)
    out = cfg.bridge / "reports" / plan.plan_id
    try:
        evs = events(out / "ledger.jsonl")
    except LedgerError:
        raise PlanError("LEDGER_CORRUPT") from None
    if evs and evs[0].get("prev_sha256") != sha:  # before consume: do not burn the grant
        raise PlanError("REFUSED_PLAN_ID_USED")
    consume(sha, cfg.state, now)
    out.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(out / "ledger.jsonl", sha)
    ledger.append("decision", text="granted by uid %d until %s" % (g.approver_uid, g.expires_at), ts=now)
    return Run(plan, sha, ledger)


# ---- step context ---------------------------------------------------------------


class _Ctx:
    def __init__(self, run: Run, step: Step, cfg: Config, slots: Slots) -> None:
        self.run, self.step, self.cfg, self.slots = run, step, cfg, slots
        self.lock = threading.Lock()
        self.secrets: Dict[str, bytes] = {}  # token + declared step secrets: for scans only
        self.step_secrets: Dict[str, bytes] = {}
        self.token = ""
        self.inputs: Tuple[Path, ...] = ()
        self.inputs_index: Optional[Path] = None
        self.budget = self.fresh_budget()
        self.tokens = 0
        self.procs: List[Proc] = []
        self.abort: Optional[str] = None  # "budget" | "secret": set once, ends the step
        self.abort_why = ""
        self.kids: Set[int] = set()
        self.threads: List[threading.Thread] = []
        self.quota_retries = 0
        self.quota_paused_s = 0.0
        self.held = False
        self.parent_done = threading.Event()  # set while the top-level job's children are only being joined

    def fresh_budget(self) -> StepBudget:
        s = self.step
        return StepBudget(s.token_budget, s.wall_time, s.max_children, self.cfg.clock())

    def ev(self, typ: str, job_id: str, text: str) -> None:
        self.run.ledger.append(typ, job_id=job_id, text=text, ts=self.cfg.clock())

    def kill_all(self) -> None:
        with self.lock:
            procs = list(self.procs)
        for p in procs:
            p.kill()

    def acquire(self) -> bool:
        while not self.slots.try_acquire(self.step.model):
            if self.run.halt.is_set():
                return False
            self.cfg.sleep(SLOT_POLL)
        self.held = True
        return True

    def release(self) -> None:
        if self.held:
            self.slots.release(self.step.model)
            self.held = False


def _read_secret(path: Path) -> bytes:
    data = _read_file(path, MAX_SECRET)
    if not data:
        raise OSError("empty secret")
    return data


def _mkjob(
    ctx: _Ctx, job_id: str, depth: int, tier: str, ws: Path, brief: str, resume_of: Optional[str]
) -> Job:
    jd = ctx.cfg.state / "runs" / ctx.run.sha / "jobs" / job_id
    ctl, flag, tr = jd / "ctl", jd / "flag", jd / "transcripts"
    for d in (ctl, flag, tr):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
    for sub in ch.ctl_dirs(depth):
        (ctl / sub).mkdir(mode=0o700, exist_ok=True)
    try:
        os.unlink(flag / FLAG_NAME)  # S5: a continuation never inherits a handover_only flag
    except FileNotFoundError:
        pass
    _write(jd / "brief.md", brief.encode("utf-8"))
    top = depth == 0
    return Job(
        job_id, ctx.step, depth, tier, ws, ctl, flag, brief, resume_of,
        inputs=ctx.inputs if top else (),
        inputs_index=ctx.inputs_index if top else None,
        secrets=ctx.step_secrets if top else {},
        token=ctx.token,
    )  # fmt: skip


def _clone(ctx: _Ctx, name: str) -> Path:
    plan = ctx.run.plan
    ws = ctx.cfg.state / "work" / ctx.run.sha / name
    ws.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    clone_workspace(ctx.cfg.bridge / "staging" / (plan.repo + ".git"), plan.base_commit, ws)
    return ws


def _spawn(ctx: _Ctx, job: Job) -> Proc:
    proc = ctx.cfg.spawner.start(job)
    with ctx.lock:
        ctx.procs.append(proc)
    return proc


def _drive(ctx: _Ctx, job: Job, proc: Proc) -> Tuple[str, int, List[str]]:
    """Watch one worker. Reason: exit, ctx (context cut), stale or aborted (step abort)."""
    cfg = ctx.cfg
    mon = WorkerMonitor(job.flag_dir, job.ctl / "handover.md")
    watch = StaleWatch(cfg.clock())
    tail: Deque[str] = collections.deque(maxlen=TAIL_LINES)
    state, charged = "ok", 0
    for line in itertools.chain([""], proc.lines()):  # "" = a tick, also first
        now = cfg.clock()
        if line:
            tail.append(line)
            state = mon.on_line(line)
            delta, charged = mon.charged - charged, mon.charged
            watch.touch(now)
            with ctx.lock:
                ctx.budget.charge(delta)
                ctx.tokens += delta
        with ctx.lock:
            over = ctx.budget.exceeded(now) if ctx.abort is None else None
            if over:
                ctx.abort, ctx.abort_why = "budget", over
            aborted = ctx.abort
        if aborted:
            ctx.kill_all()
            return "aborted", -1, list(tail)
        if state == "kill":
            proc.kill()
            return "ctx", -1, list(tail)
        if watch.stale(now):
            proc.kill()
            return ("ctx" if state != "ok" else "stale"), -1, list(tail)
        if job.depth == 0:
            _children(ctx, job)
    rc = proc.poll()
    return ("ctx" if state != "ok" else "exit"), (-1 if rc is None else rc), list(tail)


def _copy_reports(ctx: _Ctx, job: Job) -> Tuple[Optional[str], List[str], Path]:
    """S7: copy the job's report files to reports/<plan>/jobs/<job_id>/; (failure state, names, dir)."""
    dest = ctx.cfg.bridge / "reports" / ctx.run.plan.plan_id / "jobs" / job.job_id
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except OSError:
        ctx.ev("job_failed", job.job_id, "FAILED_WORKER: report dir exists or is unusable")
        return "FAILED_WORKER", [], dest
    try:
        names = copy_report_files(job.ctl, dest, ctx.secrets)
    except SecretHit as e:
        shutil.rmtree(dest, ignore_errors=True)
        ctx.ev("job_failed", job.job_id, "FAILED_SECRET: " + ", ".join(e.names))
        return "FAILED_SECRET", [], dest
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)
        ctx.ev("job_failed", job.job_id, "FAILED_WORKER: report copy: " + type(e).__name__)
        return "FAILED_WORKER", [], dest
    return None, names, dest


# ---- children -------------------------------------------------------------------


def _children(ctx: _Ctx, parent: Job) -> None:
    for req in ch.scan_requests(parent.ctl, parent.depth):
        try:
            if req.n in ctx.kids:
                raise ch.ChildRefused("DUP_CHILD")
            with ctx.lock:
                left = ctx.step.token_budget - ctx.tokens
            ch.accept_child(req, ctx.step, len(ctx.kids), left)
        except ch.ChildRefused as e:
            log.warning("step %s: child request %d refused: %s", ctx.step.id, req.n, e.code)
            ch.remove_request(parent.ctl, req.n)
            continue
        ch.remove_request(parent.ctl, req.n)
        ctx.kids.add(req.n)
        with ctx.lock:
            ctx.budget.add_child()
        t = threading.Thread(target=_run_child, args=(ctx, parent, req), daemon=True)
        ctx.threads.append(t)
        t.start()


def _run_child(ctx: _Ctx, parent: Job, req: ch.ChildRequest) -> None:
    cid = "%s.%d" % (ctx.step.id, req.n)
    ws: Optional[Path] = None
    held = False
    try:
        while not held:
            if ctx.abort:
                return
            held = ctx.slots.try_acquire(req.tier)
            if held:
                break
            if ctx.parent_done.is_set():  # nobody is waiting for this child any more
                ctx.ev("job_failed", cid, "CHILD_CANCELLED: parent ended")
                return
            with ctx.lock:  # a slot wait must not outlive wall_time
                over = ctx.budget.exceeded(ctx.cfg.clock()) if ctx.abort is None else None
                if over:
                    ctx.abort, ctx.abort_why = "budget", over
            if ctx.abort:
                ctx.kill_all()
                return
            ctx.cfg.sleep(SLOT_POLL)
        ws = _clone(ctx, cid)
        job = _mkjob(ctx, cid, 1, req.tier, ws, req.brief, None)
        ctx.ev("job_start", cid, "child of %s tier=%s" % (parent.job_id, req.tier))
        reason, rc, _tail = _drive(ctx, job, _spawn(ctx, job))
        fail, names, dest = _copy_reports(ctx, job)
        if fail == "FAILED_SECRET":
            with ctx.lock:
                ctx.abort = ctx.abort or "secret"
            ctx.kill_all()
            return
        if names:
            try:
                ch.deliver_report(parent.ctl, req.n, dest, names)
            except OSError as e:
                log.warning("child %s: report not delivered: %s", cid, type(e).__name__)
        if fail is None and reason == "exit" and rc == 0:
            ctx.ev("job_done", cid, "child done")
        elif fail is None:
            ctx.ev("job_failed", cid, "child ended: %s rc=%d" % (reason, rc))
    except Exception as e:
        log.warning("child %s failed: %s", cid, type(e).__name__)
        try:
            ctx.ev("job_failed", cid, "FAILED_WORKER: " + type(e).__name__)
        except (LedgerError, OSError):
            pass
    finally:
        if held:
            ctx.slots.release(req.tier)
        if ws is not None:
            shutil.rmtree(ws, ignore_errors=True)


# ---- one step -------------------------------------------------------------------


def _resume_brief(step: Step, ctl: Path, required: bool) -> Optional[str]:
    """Brief for a continuation: S5. None only when ``required`` and nothing to resume from."""
    r = resolve_handover(ctl, step.brief)
    if r is None:
        return None if required else step.brief
    text, generated = r
    return text if generated else step.brief + "\n\n## Handover\n" + text


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _quota_wait(ctx: _Ctx, job: Job, q: Quota, names: List[str], dest: Path) -> Optional[str]:
    """S4: a failure state if the cap is reached (nothing slept), else None after the wait."""
    cfg = ctx.cfg
    now = cfg.clock()
    wait = quota_wait_until(q, now) - now
    if (
        ctx.quota_retries + 1 > QUOTA_RETRY_MAX
        or ctx.quota_paused_s + wait > QUOTA_PAUSE_MAX_S
    ):
        ctx.ev(
            "job_failed",
            job.job_id,
            "QUOTA_CAP: retries=%d paused=%ds next=%ds" % (ctx.quota_retries, ctx.quota_paused_s, wait),
        )
        return "FAILED_QUOTA_CAP"
    if "checkpoint.json" in names:
        ref = {"path": str(dest / "checkpoint.json"), "sha256": _sha_of(dest / "checkpoint.json")}
        ctx.run.ledger.append(
            "checkpoint", job_id=job.job_id, ref=ref, text="quota stop", ts=now
        )
    ctx.ev("quota", job.job_id, "wait %ds" % wait)
    with ctx.lock:
        ctx.budget.pause(now)
    ctx.run.live[ctx.step.id] = "QUOTA_WAIT"
    ctx.release()  # other jobs may use the slot while this step waits
    cfg.sleep(wait)
    with ctx.lock:
        ctx.budget.resume(cfg.clock())
    ctx.quota_paused_s += wait
    ctx.quota_retries += 1
    return None if ctx.acquire() else "NOT_RUN"


def _push(ctx: _Ctx, ws: Path, job_id: str) -> str:
    plan, step = ctx.run.plan, ctx.step
    try:
        push_branch(
            ws,
            ctx.cfg.bridge / "staging" / (plan.repo + ".git"),
            plan.plan_id,
            step.id,
            "flowexec %s/%s" % (plan.plan_id, step.id),
            base=plan.base_commit,
            secrets=ctx.secrets,
        )
    except SecretHit as e:
        ctx.ev("job_failed", job_id, "FAILED_SECRET: push: " + ", ".join(e.names))
        return "FAILED_SECRET"
    except Exception as e:  # git, nested repo, bad ids: nothing was pushed
        why = type(e).__name__
        tail = (getattr(e, "stderr", None) or "")[-200:]  # git stderr tail, unless it holds a secret
        if isinstance(tail, str) and tail and not any(v in tail.encode() for v in ctx.secrets.values()):
            why += ": " + tail.strip()
        ctx.ev("job_failed", job_id, "FAILED_WORKER: push: " + why)
        return "FAILED_WORKER"
    ctx.ev("job_done", job_id, "pushed %s" % step.target_branch)
    return "DONE"


def _top(ctx: _Ctx, ws: Path) -> str:
    step, cfg = ctx.step, ctx.cfg
    job_id, brief, resume_of, k = step.id, step.brief, None, 0
    while True:
        ctx.parent_done.clear()
        job = _mkjob(ctx, job_id, 0, step.model, ws, brief, resume_of)
        ctx.ev("job_start", job_id, "tier=%s resume_of=%s" % (step.model, resume_of))
        ctx.run.live[step.id] = "RUNNING"
        try:
            proc = _spawn(ctx, job)
        except SandboxError as e:
            ctx.ev("job_failed", job_id, "FAILED_SANDBOX: " + str(e))
            return "FAILED_SANDBOX"
        except (OSError, ValueError) as e:
            ctx.ev("job_failed", job_id, "FAILED_WORKER: spawn: " + type(e).__name__)
            return "FAILED_WORKER"
        reason, rc, tail = _drive(ctx, job, proc)
        ctx.parent_done.set()
        for t in list(ctx.threads):
            t.join()
        fail, names, dest = _copy_reports(ctx, job)
        if ctx.abort == "secret":
            ctx.ev("job_failed", job_id, "FAILED_SECRET: a child report held a secret")
            return "FAILED_SECRET"
        if fail:
            return fail
        if ctx.abort:
            ctx.ev("job_failed", job_id, "FAILED_BUDGET: " + ctx.abort_why)
            return "FAILED_BUDGET"
        if reason == "exit" and rc == 0:
            return _push(ctx, ws, job_id)
        nxt: Optional[str]
        if reason == "ctx":
            nxt = _resume_brief(step, job.ctl, True)
            if nxt is None:
                ctx.ev("job_failed", job_id, "FAILED_CONTEXT: no handover and no checkpoint")
                return "FAILED_CONTEXT"
            ctx.ev("handover", job_id, "context cut; continuing as %s.h%d" % (step.id, k + 1))
        elif reason == "stale":
            ctx.run.live[step.id] = "STALE"
            ctx.ev("job_failed", job_id, "STALE: no output, killed")
            nxt = _resume_brief(step, job.ctl, False)
        else:
            q = detect_quota(tail, rc, cfg.clock())
            if q is None:
                ctx.ev("job_failed", job_id, "FAILED_WORKER: exit %d" % rc)
                return "FAILED_WORKER"
            stop = _quota_wait(ctx, job, q, names, dest)
            if stop:
                return stop
            nxt = _resume_brief(step, job.ctl, False)
        assert nxt is not None
        k += 1
        job_id, brief, resume_of = "%s.h%d" % (step.id, k), nxt, job_id


def _run_step(run: Run, step: Step, cfg: Config, slots: Slots) -> str:
    plan = run.plan
    try:
        verify(run.ledger.path, plan.sha256)
    except (LedgerError, OSError):
        run.halt.set()
        return "LEDGER_CORRUPT"
    ctx = _Ctx(run, step, cfg, slots)
    missing = ""
    try:
        token = _read_secret(cfg.state / "secrets" / "claude_token").strip()
    except OSError:
        token = b""
    if token:
        ctx.token = token.decode("utf-8", "replace")
        ctx.secrets["claude_token"] = token
    else:
        missing = "claude_token"
    for name in step.secrets if not missing else ():
        try:
            ctx.step_secrets[name] = _read_secret(cfg.state / "secrets" / "step" / name)
        except OSError:
            missing = name
            break
    if missing:
        ctx.ev("job_failed", step.id, "FAILED_SECRET: missing " + missing)
        return "FAILED_SECRET"
    ctx.secrets.update(ctx.step_secrets)
    if step.inputs:
        dest = cfg.state / "runs" / run.sha / "inputs" / step.id
        try:
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            ctx.inputs = tuple(stage_inputs(step.inputs, cfg.bridge / "reports", dest))
            ctx.inputs_index = write_index(dest, step.inputs)
        except (InputError, OSError) as e:
            ctx.ev("job_failed", step.id, "FAILED_INPUT_HASH: " + str(e))
            return "FAILED_INPUT_HASH"
    run.live[step.id] = "QUEUED"
    if not ctx.acquire():
        return "NOT_RUN"
    try:
        ctx.budget = ctx.fresh_budget()
        try:
            ws = _clone(ctx, step.id)
        except Exception as e:
            ctx.ev("job_failed", step.id, "FAILED_WORKER: clone: " + type(e).__name__)
            return "FAILED_WORKER"
        return _top(ctx, ws)
    finally:
        ctx.kill_all()  # nothing of this step outlives it
        ctx.release()
        shutil.rmtree(cfg.state / "work" / run.sha / step.id, ignore_errors=True)


def run_step(run: Run, step: Step, cfg: Config, slots: Slots) -> str:
    try:
        return _run_step(run, step, cfg, slots)
    except LedgerError:
        run.halt.set()
        return "LEDGER_CORRUPT"
    except Exception as e:
        log.error("step %s crashed: %s", step.id, type(e).__name__)
        return "FAILED_WORKER"


def run_plan(run: Run, cfg: Config, slots: Slots) -> Dict[str, str]:
    steps = run.plan.steps
    results: Dict[str, str] = {}
    started: Set[str] = set()
    cond = threading.Condition()

    def work(s: Step) -> None:
        st = run_step(run, s, cfg, slots)
        with cond:
            results[s.id] = st
            run.live[s.id] = st
            cond.notify_all()

    with cond:
        while len(results) < len(steps):
            changed = True
            while changed:
                changed = False
                for s in steps:
                    if s.id in results or s.id in started:
                        continue
                    dep = [results.get(d) for d in s.depends_on]
                    if run.halt.is_set() or any(d is not None and d != "DONE" for d in dep):
                        results[s.id] = "NOT_RUN"
                        changed = True
                    elif all(d == "DONE" for d in dep):
                        started.add(s.id)
                        threading.Thread(target=work, args=(s,), daemon=True).start()
            if len(results) < len(steps):
                cond.wait()
    try:
        run.ledger.append(
            "close", text=" ".join("%s=%s" % kv for kv in sorted(results.items())), ts=cfg.clock()
        )
    except (LedgerError, OSError) as e:
        log.error("close event not written: %s", type(e).__name__)
    return results


# ---- processes ------------------------------------------------------------------


class RealProc:
    def __init__(self, p: "subprocess.Popen[bytes]") -> None:
        self.p = p
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        out = self.p.stdout
        assert out is not None
        for raw in iter(lambda: out.readline(1 << 20), b""):
            self._q.put(raw.decode("utf-8", "replace").rstrip("\n"))
        self._q.put(None)

    def lines(self) -> Iterator[str]:
        """Stdout lines; "" after each second of silence, so the caller can check clocks."""
        while True:
            try:
                item = self._q.get(timeout=1.0)
            except queue.Empty:
                yield ""
                continue
            if item is None:
                break
            yield item
        while self.p.poll() is None:  # stdout closed but the process lives on
            time.sleep(1.0)
            yield ""

    def poll(self) -> Optional[int]:
        return self.p.poll()

    def kill(self) -> None:
        if self.p.poll() is not None:  # reaped: its pid may be reused
            return
        try:
            os.killpg(self.p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class RealSpawner:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def start(self, job: Job) -> Proc:
        jd = job.ctl.parent
        spec = WorkerSpec(
            workspace=job.workspace, ctl=job.ctl, brief=jd / "brief.md", flag_dir=job.flag_dir,
            transcript_dir=jd / "transcripts", policy_dir=self.cfg.policy_dir,
            claude_dir=self.cfg.claude_dir, inputs=job.inputs, inputs_index=job.inputs_index,
            argv=claude_argv(job.tier),
        )  # fmt: skip
        env = build_env(job.token, job.tier)
        fds: Dict[str, int] = {}
        try:
            for name, value in job.secrets.items():
                fd = os.memfd_create(name)
                fds[name] = fd
                data = value
                while data:
                    data = data[os.write(fd, data) :]
                os.lseek(fd, 0, os.SEEK_SET)
            argv = build_argv(spec, fds, self.cfg.bwrap)
            with open(jd / "brief.md", "rb") as brief:
                p = subprocess.Popen(
                    argv, env=env, stdin=brief, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, pass_fds=tuple(fds.values()),
                    start_new_session=True,
                )  # fmt: skip
        finally:
            for fd in fds.values():
                os.close(fd)
        return RealProc(p)


# ---- polling --------------------------------------------------------------------


def _note(cfg: Config, sha: str, code: str) -> None:
    """S9: one {ts, sha, code} line per (sha, code) and process; never any plan text."""
    if (sha, code) in cfg.noted:
        return
    cfg.noted.add((sha, code))
    line = json.dumps({"ts": cfg.clock(), "sha": sha, "code": code}).encode("utf-8") + b"\n"
    try:
        d = cfg.bridge / "reports"
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(d / "refusals.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            os.fchmod(fd, 0o644)
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as e:
        log.error("refusal not recorded: %s", type(e).__name__)


def poll_once(cfg: Config, slots: Slots) -> List[str]:
    """Run every approved, not yet consumed plan (one thread per plan); the shas that ran."""
    try:
        names = sorted(os.listdir(cfg.bridge / "plans"))
    except OSError:
        return []
    runs: List[Run] = []
    for name in names:
        if not SHA_RE.fullmatch(name) or name in cfg.refused:
            continue
        if (cfg.state / "consumed" / name).exists():
            continue
        try:
            check_grant(name, cfg.bridge / "grants", cfg.clock(), cfg.approver_uid)
            runs.append(prepare_run(name, cfg))
        except Exception as e:
            code = str(getattr(e, "code", type(e).__name__))
            if code == "PENDING_APPROVAL":
                continue  # waiting for the human: not a refusal
            _note(cfg, name, code)
            if code != "EXPIRED":  # a fresh approval of the same sha is still possible
                cfg.refused.add(name)
    # ponytail: poll_once blocks until its plans end (refresh_all waits); detach if that hurts
    threads = [threading.Thread(target=_run_logged, args=(r, cfg, slots)) for r in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [r.sha for r in runs]


def _run_logged(run: Run, cfg: Config, slots: Slots) -> None:
    try:
        run_plan(run, cfg, slots)
    except Exception as e:
        log.error("plan %s crashed: %s", run.plan.plan_id, type(e).__name__)


def _default_config() -> Config:
    base = Config(
        bridge=BRIDGE, state=STATE, approver_uid=APPROVER_UID, caps=dict(CAPS),
        clock=time.time, sleep=time.sleep, spawner=_NoSpawner(),
    )  # fmt: skip
    return replace(base, spawner=RealSpawner(base))


class _NoSpawner:
    def start(self, job: Job) -> Proc:
        raise SandboxError("no spawner configured")


def _logged(fn: Callable[..., object], *args: object) -> None:
    try:
        fn(*args)
    except Exception as e:
        log.error("%s failed: %s", getattr(fn, "__name__", "call"), type(e).__name__)


def main() -> int:
    ensure_tmp(STATE)  # first: every tempfile and git child must land in the tmp dir under state
    logging.basicConfig(level=logging.INFO)
    cfg = _default_config()
    probe(cfg.bwrap)
    log.info("sandbox ok")
    _logged(refresh_all, cfg.bridge)
    slots = Slots(cfg.caps)
    last = cfg.clock()
    try:
        while True:
            _logged(poll_once, cfg, slots)
            if cfg.clock() - last >= REFRESH_S:
                _logged(refresh_all, cfg.bridge)
                last = cfg.clock()
            cfg.sleep(POLL_S)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
