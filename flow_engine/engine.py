"""Tasks in Redis, one gated `claude -p` run per task, and the file-drop listener."""

import codecs
import datetime
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from flow_engine import (
    agents,
    api,
    backup,
    bridge,
    filelock,
    gate,
    human,
    intake,
    notify,
    sandbox,
)
from flow_engine.cost import estimate_spent
from flow_engine.resp import Redis, RedisError

ROOT = Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent)
INCOMING, LOGS = ROOT / "incoming_tasks", ROOT / "logs"
LOG = LOGS / "flow_engine.log"
TTL = 30 * 24 * 3600  # task:<id> lives 30 days

# Audit C3: backup reads the engine root through this seam (a call-time read of the engine.ROOT
# global, so monkeypatching engine.ROOT still works) instead of importing engine itself.
# agents and sandbox use the same seam: all three used to import engine (lazy) and close cycles.
backup.set_engine_root(lambda: ROOT)
agents.set_engine_root(lambda: ROOT)
sandbox.set_engine_root(lambda: ROOT)


def user() -> str:
    """The caller's namespace for multi-user installs (SRS §2.2): FLOW_USER, else '' (flat single-user, keys unchanged)."""
    return os.environ.get("FLOW_USER", "").strip()


def _ns(prefix):
    """Namespace a Redis key prefix per user: task: -> task:<user>: when FLOW_USER is set."""
    u = user()
    return f"{prefix}:{u}:" if u else f"{prefix}:"


def load_env():
    """Read ROOT/.env, then ~/.config/flow_redis/redis.env (Redis password), into os.environ without overriding what the caller already set."""
    for f in (ROOT / ".env", Path("~/.config/flow_redis/redis.env").expanduser()):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:  # missing, or unreadable by this uid (flowexec): skip silently
            continue
        for line in lines:
            k, sep, v = line.partition("=")
            if sep and not k.startswith("#"):
                os.environ.setdefault(k.strip(), v.strip())


# config.toml [models] key -> the env var the engine already reads
CONFIG_KEYS = {"task": "FLOW_MODEL", "default": "FLOW_DEFAULT_BACKEND", "bench": "FLOW_BENCH_BACKENDS", "backends": "FLOW_BACKENDS", "parent": "FLOW_PARENT_MODEL",
               "ollama_base_url": "OLLAMA_BASE_URL", "ollama_model": "FLOW_OLLAMA_MODEL", "claude_model": "FLOW_CLAUDE_MODEL",
               "route_prefix": "FLOW_ROUTE_PREFIX", "pinned_parent": "FLOW_PINNED_PARENT", "code_backends": "FLOW_CODE_BACKENDS", "explorer_backends": "FLOW_EXPLORER_BACKENDS",
               "code_model": "FLOW_CODE_MODEL", "general_model": "FLOW_GENERAL_MODEL", "agy_model": "FLOW_AGY_MODEL", "policy": "FLOW_POLICY", "ask_user": "FLOW_ASK_USER",
               "confirm_model": "FLOW_CONFIRM_MODEL", "sandbox": "FLOW_SANDBOX", "kiri_image": "FLOW_KIRI_IMAGE"}


def load_config():
    """Read ROOT/config.toml [models] into os.environ without overriding the caller's env or .env. An empty value means unset.
    A broken file is an error, not a silent fall back to the default model."""
    f = ROOT / "config.toml"
    if not f.is_file():
        return
    try:
        import tomllib
    except ImportError:  # Python < 3.11 has no built-in TOML reader
        try:
            import tomli as tomllib
        except ImportError:
            raise RuntimeError(f"{f} needs Python 3.11+ or the 'tomli' backport; remove it or set the FLOW_* env vars instead")
    try:
        config = tomllib.loads(f.read_text(encoding="utf-8"))
        models = config.get("models", {})
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise RuntimeError(f"bad {f}: {e}")
    from flow_engine.backend_config import DEFAULTS
    routes = config.get("routing", {})
    if not isinstance(routes, dict):
        raise RuntimeError(f"bad {f}: [routing] must be a table")
    for task, spec in routes.items():
        if task not in DEFAULTS["routes"] or not isinstance(spec, str):
            raise RuntimeError(f"bad {f}: invalid routing.{task}")
        if spec.strip():
            os.environ.setdefault(f"FLOW_ROUTE_{task.upper()}", spec.strip())
    if not isinstance(models, dict):
        raise RuntimeError(f"bad {f}: [models] must be a table")
    for key, value in models.items():
        if key not in CONFIG_KEYS or not isinstance(value, str):
            raise RuntimeError(f"bad {f}: models.{key} (known keys: {', '.join(CONFIG_KEYS)}; values are strings)")
        if key == "confirm_model" and value.strip() == "1":
            os.environ["FLOW_CONFIRM_MODEL"] = "1"  # local human approval also applies to automation
        elif value.strip():
            os.environ.setdefault(CONFIG_KEYS[key], value.strip())


load_env()
load_config()


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def redis() -> Any:
    """SRS v3.0: the SQLite queue store is the default broker; FLOW_QUEUE=redis opts back in."""
    from flow_engine import queue_store
    if os.environ.get("FLOW_QUEUE", "sqlite").strip().lower() in ("redis", "tcp"):
        return Redis(os.environ.get("REDIS_HOST", "localhost"), os.environ.get("REDIS_PORT", 6379), os.environ.get("REDIS_PASSWORD") or None)
    return queue_store.SqliteQueue(ROOT / "queue.sqlite3")


def log(line):
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# Audit C3: notify, sandbox and api write their JSON lines through this seam (reads the engine.LOG/LOGS
# globals at call time, so monkeypatching them still redirects the writes) instead of importing engine.
notify.set_log_sink(log)
sandbox.set_log_sink(log)
api.set_log_sink(log)

# Audit C3: the listener's plan maintenance (resume stale runners, auto-revise awaiting plans) comes
# through this seam instead of engine importing plan, which would close the engine<->plan cycle.
# plan registers it at import time; the real listener path (cli `flow-task listen`) imports plan.
_plan_maintenance = None


def set_plan_maintenance(fn):
    """Install the per-loop plan maintenance step (plan does this at import time)."""
    global _plan_maintenance
    _plan_maintenance = fn


def _record_model_confirm(spec):
    with intake.transaction(ROOT) as db:
        intake.record_approval(db, user(), "model_confirm", reason=f"approved model {spec}", actor=user())


agents.set_model_confirm_recorder(_record_model_confirm)


def _payload(message, parent_model=None, workdir=None):
    extra = {k: v for k, v in (("parent_model", parent_model), ("workdir", workdir)) if v}
    return {"task_id": str(time.time_ns()), "message": message, "status": "queued", "timestamp": now(), **extra}


def _cache_task(client, payload):
    client.call("SET", f"{_ns('task')}{payload['task_id']}", json.dumps(payload, ensure_ascii=False), "EX", TTL)


def submit(message, parent_model=None, workdir=None):
    """Store a task without scheduling it; plain CLI submission may execute it directly."""
    payload = _payload(message, parent_model, workdir)
    with intake.transaction(ROOT) as db:
        intake.store(db, user(), payload)
    _cache_task(redis(), payload)
    tid = payload["task_id"]
    log(f"[{now()}] [TASK:{tid}] {message} -> stored")
    return tid


def enqueue(message, parent_model=None, workdir=None):
    """Store a task and queue it for the listener. The record carries the human approval the listener checks before it runs a file."""
    human.require("enqueue")
    payload = {**_payload(message, parent_model, workdir), "approved_by_human": True}
    with intake.transaction(ROOT) as db:
        intake.store(db, user(), payload, pending=True)
    try:
        _cache_task(redis(), payload)
    except (RedisError, OSError):
        pass  # The listener restores the payload from SQLite before handing it to the worker.
    intake.publish(ROOT, INCOMING, user())
    tid = payload["task_id"]
    log(f"[{now()}] [TASK:{tid}] {message} -> stored")
    return tid


def status(tid):
    key = (user(), tid)
    with intake.transaction(ROOT) as db:
        saved = db.execute("SELECT fields, source FROM task_status WHERE namespace=? AND id=?", key).fetchone()
        head = intake.plan_head(db, *key)
        if head:
            pid, revision, digest = head
            state = json.loads((ROOT / "plans" / pid / "state.json").read_text(encoding="utf-8"))
            record = json.loads(saved[0]) if saved else {}
            record.update(status=state["status"], head_plan_id=pid, revision=revision, review_hash=digest)
            record["result"] = record.get("result", "")[:1000]
            return record
        queued = db.execute("SELECT 1 FROM task WHERE namespace=? AND id=?", key).fetchone()
        receipt = None
        if queued and not saved:
            receipt = db.execute("SELECT outcome FROM delivery WHERE namespace=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
                                 key).fetchone()
    if saved and saved[1] == "worker":
        d = json.loads(saved[0])
    else:
        try:
            client = redis()
            h = client.call("HGETALL", f"{_ns('taskstate')}{tid}") or []
            live = dict(zip(h[::2], h[1::2]))
            if not live and not saved and not queued and client.call("EXISTS", f"{_ns('task')}{tid}"):
                live = {"status": "queued"}
        except (RedisError, OSError):
            if not saved and not queued:
                raise
            live = {}
        if live:
            with intake.transaction(ROOT) as db:
                d = intake.save_status(db, *key, live, "redis")
        elif saved:
            d = json.loads(saved[0])
        else:
            d = {"status": receipt[0] if receipt else ("queued" if queued else "unknown")}
    d["result"] = d.get("result", "")[:1000]
    return d


def _failed(g):
    return [n for n, x in g["gates"].items() if not x["ok"]]


def _saved_gate(g):
    """The gate field of the task status: valid JSON within 1000 characters, with every gate's state and what failed."""
    state = {n: {k: x[k] for k in ("ok", "skipped") if k in x} for n, x in g["gates"].items()}
    limit = 600
    while len(text := json.dumps({"ok": g["ok"], "gates": state, "failures": gate.failures(g, limit)}, ensure_ascii=False)) > 1000 and limit:
        limit = limit * 3 // 4  # JSON escaping makes the text longer than the limit
    return text


# A backticked path in the answer (`dir/file.py` or `dir/file.py:12`). ponytail: only paths with a "/" are checked;
# a bare file name could live anywhere in the tree, add a search if agents cite bare names wrongly.
CITE = re.compile(r"`([^`\s:]*/[^`\s:]*)(?::(\d+))?`")


def missing_citations(text, workdir):
    """Cited paths that do not exist under workdir, or whose cited line is past the end of the file."""
    out = set()
    for path, line in CITE.findall(text or ""):
        if "://" in path or any(c in path for c in "*<>{}$|"):
            continue  # a URL or a pattern, not a file
        f = Path(workdir, os.path.expanduser(path))
        if not f.exists():
            out.add(path)
        elif line and f.is_file() and int(line) > len(f.read_bytes().splitlines()):
            out.add(f"{path}:{line}")
    return sorted(out)


class LinkedTaskError(ValueError):
    """A linked task must be implemented through its approved plan."""


def _save_status(tid, **fields):
    with intake.transaction(ROOT) as db:
        if fields.get("status") == "running" and intake.plan_head(db, user(), tid):
            raise LinkedTaskError("this task has a plan; use its plan approval and runner")
        intake.save_status(db, user(), tid, fields, "worker")
    client, key = redis(), f"{_ns('taskstate')}{tid}"
    try:
        client.call("HSET", key, *[x for k, v in fields.items() for x in (k, v)])
        client.call("EXPIRE", key, TTL)
    except (OSError, RedisError):
        pass  # The durable checkpoint already holds the worker outcome.


def execute(tid, message):
    """Run one task; any crash marks it failed so it never stays "running"."""
    try:
        return _execute(tid, message)
    except LinkedTaskError:
        raise
    except Exception as e:
        _save_status(tid, status="failed", error=f"{type(e).__name__}: {e}"[:500], finished=now())
        raise


def _execute(tid, message):
    """FLOW_GATE=1: gate after each attempt, retry with the gate output (FLOW_RETRIES) inside one budget.
    API trouble (503, 429, timeouts) is retried with backoff and falls over to the next FLOW_BACKENDS entry.
    SRS v3.0 BR-4: the spend cap is a per-task pool (across every plan, retry and resume) settled in
    SQLite cost_entry; hitting it stops the task at a checkpoint in state waiting_approve."""
    gated = os.environ.get("FLOW_GATE") == "1"
    retries, model = int(os.environ.get("FLOW_RETRIES", "2")), os.environ.get("FLOW_MODEL") or ""
    r_ = redis()
    try:
        task = json.loads(r_.call("GET", f"{_ns('task')}{tid}") or "{}")
    except ValueError:
        task = {}
    parent = task.get("parent_model")
    workdir = task.get("workdir") or os.environ.get("FLOW_WORKDIR", str(ROOT))
    if not os.path.isdir(workdir):
        raise OSError(f"workdir {workdir} does not exist")
    chain = agents.chain_from_env((model if ":" in model else f"claude:{model}") if model else None, parent)  # a task is hands-on work: role "code"
    if parent and chain:
        model = chain[0]

    _save_status(tid, status="running", started=now(), model=model)
    t0 = time.time()
    rec = {"event": "exec", "task_id": tid, "model": model}
    tok = {"input_tokens": 0, "cache_read": 0, "cache_create": 0, "output_tokens": 0}
    spent, attempt, ok, res, gate_out, first_fail, trace = 0.0, 0, False, agents.Result(False), "", None, []
    prompt = bridge.recall(message) + message
    budget_hit = False
    with intake.transaction(ROOT) as db:  # BR-4: the cap is the task's pool, raised only via an approval with reason
        budget = intake.task_budget(db, user(), tid)
        # BR-4 (EVAL #2): seed `spent` from the durable ledger so a resumed task continues the
        # same pool instead of re-spending from zero. call_id keeps retries distinct.
        spent = intake.settled_spend(db, user(), tid)
    while True:
        attempt += 1
        gate_failed = False
        remaining = max(budget - spent, 0.01)
        o = agents.Opts(workdir, os.environ.get("FLOW_TOOLS", agents.READ_TOOLS), remaining, int(os.environ.get("FLOW_TIMEOUT", "600")))
        res, cost, tokens = agents.call(chain, prompt, o, trace)
        if cost == 0 and tokens:
            who = res.backend or (chain[0].rstrip("!+") if chain else "")
            if who.startswith("agy:"):  # agy reports tokens, not dollars: estimate its spend so the budget below still binds
                cost = estimate_spent(who, tokens) or 0.0  # unknown price: 0 here, logged by cost.py; the token budget still binds
        spent += cost
        with intake.transaction(ROOT) as db:  # settle this call exactly once: spent survives Redis expiry and resumes
            intake.record_cost(db, user(), tid, f"{tid}:{int(time.time()*1000)}:{attempt}", res.backend or model, cost)
        for k, v in tokens.items():
            tok[k] = tok.get(k, 0) + v
        ok = res.ok
        if ok and gated:
            g = gate.run_gates(workdir)
            gate_out = _saved_gate(g)
            gate_failed, ok = not g["ok"], g["ok"]
        budget_hit = spent >= budget
        if ok or not gate_failed or attempt > retries or budget_hit:
            break
        first_fail = first_fail or g
        prompt = f"{message}\n\nYour previous attempt failed these automated checks. Fix them:\n{gate.failures(g)}"

    result = (res.text or "")[:4000]
    if res.text:  # Redis keeps 4000 chars; the whole answer goes to a file
        out = LOGS / f"{tid}.md"
        LOGS.mkdir(parents=True, exist_ok=True)
        out.write_text(res.text, encoding="utf-8")
        rec["result_file"] = str(out)
        missing = missing_citations(res.text, workdir)
        if missing:  # the answer names files that are not there: flag it, the reader decides
            rec["cited_missing"] = ", ".join(missing)[:500]
    rec["workdir"] = workdir
    rec.update(status="done" if ok else "failed", duration_ms=int((time.time() - t0) * 1000), cost_usd=round(spent, 6), attempts=attempt, **tok)
    if res.backend:
        rec["backend"] = res.backend
    if len(trace) > 1:  # any retry or fallback: keep the evidence
        rec["api_events"] = len(trace)
    if not res.ok:
        rec["error"] = res.error
    if budget_hit and not ok:  # SRS v3.0: the task stopped at a checkpoint because the pool is spent.
        # F6: a SUCCESSFUL result keeps status=done even when the final settle crossed the cap —
        # the overage is reported, but success is not rewritten into waiting_approve.
        rec["status"] = "waiting_approve"
        rec["error"] = (rec.get("error") or "") + f" [budget pool spent: ${spent:.4f} >= cap; raise it: flow-task budget {tid} --raise <USD> --reason \"why\"]"
        rec["budget_usd"] = budget
    elif budget_hit and ok and spent > budget:
        rec["budget_overage_usd"] = round(spent - budget, 6)  # cap crossed only by the final settle: record, do not rewrite status
    if gated and gate_out:
        rec["gate_ok"] = not gate_failed
        if attempt > 1:  # a retry happened: keep the lesson so recall finds it next time
            outcome = "still failing after" if gate_failed else "fixed by"
            bridge.record_recipe(",".join(_failed(first_fail)), f"task '{message[:80]}': {outcome} {attempt} attempts; first failure {gate.failures(first_fail, 300)}")
    if ok:
        bridge.learn(tid, message, result)
    _save_status(tid, **{k: v for k, v in rec.items() if k not in ("event", "task_id")}, result=result, gate=gate_out, finished=now())
    log(json.dumps({"ts": now(), "user": user(), **rec}, ensure_ascii=False))
    try:  # SRS v3.0: best-effort notification; a broken notifier never fails the task
        notify.notify(rec["status"], tid, detail=rec.get("error", ""), cost_usd=rec.get("cost_usd"))
    except Exception:
        pass
    return ok, rec


def _read_task(path):
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # PowerShell `>` writes UTF-16
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig", "replace").strip()


def try_lock(path):
    """Hold an OS file lock for the process lifetime (released automatically on crash). None = someone else holds it."""
    f = open(path, "a+")
    try:
        filelock.acquire(f, blocking=False)
    except OSError:
        f.close()
        return None
    return f


def _single_instance():
    return try_lock(ROOT / ".listener.lock")


def listener_running():
    lock = _single_instance()
    if lock:
        lock.close()
    return lock is None


_WARNED = set()


def _receive(path, message, client):
    """Assign one durable ID to this delivery, then claim it before execution.
    "refused": the file has no stored record that enqueue() wrote under a human grant, so nobody approved it."""
    source = intake.source_id(path)
    namespace = user()
    with intake.transaction(ROOT) as db:
        prior = db.execute("SELECT task_id, outcome FROM delivery WHERE namespace=? AND source=?",
                           (namespace, source)).fetchone()
        tid = prior[0] if prior else path.stem
        row = db.execute("SELECT payload FROM task WHERE namespace=? AND id=?", (namespace, tid)).fetchone()
        if prior and prior[1] != "queued":
            return tid, source, prior[1]
        if not row and tid.isdecimal() and db.execute("SELECT 1 FROM task WHERE id=?", (tid,)).fetchone():
            return tid, source, "foreign"
        if not row:
            legacy = client.call("GET", f"{_ns('task')}{tid}") if tid.isdecimal() else None
            payload = {**json.loads(legacy), "task_id": tid} if legacy else {}
        else:
            payload = json.loads(row[0])
        if payload.get("approved_by_human") is not True:
            return tid, source, "refused"
        if not row:
            intake.store(db, namespace, payload)
        tid = payload["task_id"]
        if not prior:
            db.execute("INSERT INTO delivery VALUES (?, ?, ?, 'queued')", (namespace, source, tid))
        db.execute("UPDATE task SET pending=0 WHERE namespace=? AND id=?", (namespace, tid))
    _cache_task(client, payload)
    with intake.transaction(ROOT) as db:
        claimed = db.execute("UPDATE delivery SET outcome='running' WHERE namespace=? AND source=? AND outcome='queued'",
                             (namespace, source)).rowcount
    return tid, source, "claimed" if claimed else "busy"


def _repo_lock(workdir):
    """BR-5 (SRS v3.0): one OS lock per repo — tasks that touch the same repo run one at a time,
    in queue order (the listener processes files in mtime order, so the queue serialises for free).
    None when the lock is held: the task stays queued for the next poll. The lock file lives inside
    the repo's .git/ dir (EVAL #4/M1): git status --porcelain never reports files under .git/, so the
    lock cannot poison the plan dirty-check of the target repo."""
    wd = Path(workdir)
    if not (wd / ".git").exists():
        return None  # not a git repo: no repo-level contention to serialise
    return try_lock(wd / ".git" / "flow_repo.lock")


def _task_workdir(message, tid=""):
    """The repo a dropped task belongs to (EVAL #4/F1): the task payload's workdir (SQLite task
    table, looked up by the file-stem tid), else FLOW_WORKDIR, else ROOT. Plain file-dropped text
    carries no workdir, so it falls back — that is the documented behaviour."""
    if tid:
        try:
            with intake.transaction(ROOT) as db:
                row = db.execute("SELECT payload FROM task WHERE namespace=? AND id=?", (user(), str(tid))).fetchone()
            if row:
                wd = json.loads(row[0]).get("workdir")
                if wd:
                    return Path(wd)
        except (sqlite3.Error, ValueError, OSError) as e:
            _workdir_fallback(tid, e, "FLOW_WORKDIR" if os.environ.get("FLOW_WORKDIR") else "ROOT")  # no row / unreadable payload: fall through to the env/ROOT defaults
    wd = os.environ.get("FLOW_WORKDIR")
    if wd:
        return Path(wd)
    try:
        payload = json.loads(message)
        if isinstance(payload, dict) and payload.get("workdir"):
            return Path(payload["workdir"])
    except (ValueError, TypeError) as e:
        if message.lstrip().startswith("{"):  # a JSON-looking message that does not parse: the fallback is silent otherwise
            _workdir_fallback(tid, e, "ROOT")
    return Path(ROOT)


def _workdir_fallback(tid, e, used):
    try:
        log(json.dumps({"ts": now(), "event": "workdir_fallback", "task_id": tid, "reason": type(e).__name__, "used": used}))
    except OSError:
        pass  # an unwritable log must not turn the fallback into a crash


def _process(path, redis_):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = INCOMING / "failed"
    message = _read_task(path)
    if message:
        tid = None
        # BR-5: same-repo tasks serialise on one OS lock; the file stays queued while held.
        wd = _task_workdir(message, path.stem)
        rl = _repo_lock(wd)
        if rl is None and (wd / ".git").exists():
            return
        try:
            tid, source, outcome = _receive(path, message, redis_)
            if outcome in ("foreign", "busy"):
                return
            if outcome == "refused":
                text = f"refused {path.name}: not human-approved (queue it with flow-task enqueue)"
                print(text, flush=True)
                log(f"[{now()}] {text}")
            if outcome == "claimed":
                ok, rec = execute(tid, message)
                outcome = "done" if ok else "failed"
                with intake.transaction(ROOT) as db:
                    db.execute("UPDATE delivery SET outcome=? WHERE namespace=? AND source=?",
                               (outcome, user(), source))
                LOGS.mkdir(parents=True, exist_ok=True)
                (LOGS / f"{path.stem}_{stamp}.log").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
                print(f"{outcome} task {tid} ({rec['attempts']} attempt(s), ${rec['cost_usd']})", flush=True)
            elif outcome == "running":
                # A process died after claiming the file. Only trust a terminal worker record.
                outcome = status(tid)["status"]
                if outcome not in ("done", "failed"):
                    reason = "listener interrupted: review task effects before retrying"
                    _save_status(tid, status="failed", error=reason, finished=now())
                    print(f"task {tid}: {reason}", flush=True)
            dest = INCOMING / ("processed" if outcome == "done" else "failed")
        except sqlite3.Error as e:
            print(f"intake unavailable, {path.name} stays queued: {e}", flush=True)
            return
        except (RedisError, OSError) as e:
            if tid is None:  # Redis was down before the task was tried: keep it queued for the next poll instead of parking it as failed
                if path.name not in _WARNED:
                    _WARNED.add(path.name)
                    print(f"redis unavailable, {path.name} stays queued: {type(e).__name__}: {e}", flush=True)
                return
            print(f"error on {path.name}: {type(e).__name__}: {e}", flush=True)
        except Exception as e:
            print(f"error on {path.name}: {type(e).__name__}: {e}", flush=True)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(dest / f"{stamp}_{path.name}"))


def listen(poll=2.0):
    lock = _single_instance()
    if not lock:
        print("listener already running")
        return 0
    for d in (INCOMING / "processed", INCOMING / "failed", LOGS):
        d.mkdir(parents=True, exist_ok=True)
    print(f"listener watching {INCOMING}", flush=True)
    r = redis()
    done_since_snapshot = 0
    try:
        while True:
            # ponytail: tasks run one at a time; add a worker pool if queue depth matters
            intake.publish(ROOT, INCOMING, user())
            if _plan_maintenance is not None:
                # plan registers this at import time: resume stale runners + auto-revise awaiting plans
                _plan_maintenance()
            for p in sorted(INCOMING.glob("*.txt"), key=lambda p: p.stat().st_mtime):
                if time.time() - p.stat().st_mtime > 1:  # still being written otherwise
                    before = _count_terminal()
                    _process(p, r)
                    if _count_terminal() > before:
                        done_since_snapshot += 1
                        if backup.should_snapshot(done_since_snapshot):
                            _try_snapshot(backup)
            time.sleep(poll)
    except KeyboardInterrupt:
        return 0


def _count_terminal():
    """Rows in task_status whose worker record says done/failed (the backup trigger counter)."""
    try:
        with intake.transaction(ROOT) as db:
            return db.execute("SELECT COUNT(*) FROM task_status WHERE source='worker'").fetchone()[0]
    except sqlite3.Error:
        return 0


def _try_snapshot(backup):
    try:
        snap = backup.snapshot()
        if snap:
            log(json.dumps({"ts": now(), "event": "backup", "snapshot": str(snap)}, ensure_ascii=False))
            print(f"backup snapshot: {snap}", flush=True)
            backup.prune()  # keep ~1 month of snapshots (owner decision 08/12)
    except Exception as e:  # a backup failure must never stop the listener
        log(json.dumps({"ts": now(), "event": "backup_failed", "error": str(e)[:200]}, ensure_ascii=False))
        if "backup_unavailable" not in _WARNED:  # EVAL #4: a missing backup root is a config fact,
            _WARNED.add("backup_unavailable")     # not a per-task error: warn once, then stay quiet
            print(f"backup unavailable ({str(e)[:80]}): set FLOW_BACKUP_DIR or mount the second drive", flush=True)
