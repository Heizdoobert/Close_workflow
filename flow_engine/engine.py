"""Tasks in Redis, one gated `claude -p` run per task, and the file-drop listener."""

import codecs
import datetime
import json
import os
import re
import shutil
import time
from pathlib import Path

from flow_engine import agents, bridge, gate, human
from flow_engine.cost import CostEstimator
from flow_engine.resp import Redis, RedisError

ROOT = Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent)
INCOMING, LOGS = ROOT / "incoming_tasks", ROOT / "logs"
LOG = LOGS / "flow_engine.log"
TTL = 30 * 24 * 3600  # task:<id> lives 30 days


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
               "code_model": "FLOW_CODE_MODEL", "general_model": "FLOW_GENERAL_MODEL", "agy_model": "FLOW_AGY_MODEL", "policy": "FLOW_POLICY", "ask_user": "FLOW_ASK_USER"}


def load_config():
    """Read ROOT/config.toml [models] into os.environ without overriding the caller's env or .env. An empty value means unset.
    A broken file is an error, not a silent fall back to the default model."""
    f = ROOT / "config.toml"
    if not f.is_file():
        return
    try:
        import tomllib
    except ImportError:  # Python < 3.11 has no TOML reader
        raise RuntimeError(f"{f} needs Python 3.11+ (tomllib); remove it or set the FLOW_* env vars instead")
    try:
        models = tomllib.loads(f.read_text(encoding="utf-8")).get("models", {})
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise RuntimeError(f"bad {f}: {e}")
    if not isinstance(models, dict):
        raise RuntimeError(f"bad {f}: [models] must be a table")
    for key, value in models.items():
        if key not in CONFIG_KEYS or not isinstance(value, str):
            raise RuntimeError(f"bad {f}: models.{key} (known keys: {', '.join(CONFIG_KEYS)}; values are strings)")
        if value.strip():
            os.environ.setdefault(CONFIG_KEYS[key], value.strip())


load_env()
load_config()


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def redis():
    return Redis(os.environ.get("REDIS_HOST", "localhost"), os.environ.get("REDIS_PORT", 6379), os.environ.get("REDIS_PASSWORD") or None)


def log(line):
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def submit(message, parent_model=None, workdir=None, approved=False):
    """Store a queued task; returns its id. `parent_model` = the caller's own model id: execute() picks the backend from it (agents.policy_chain).
    `workdir` = the folder the task runs in (the caller's cwd); without it execute() falls back to FLOW_WORKDIR, then ROOT."""
    tid = str(time.time_ns())
    extra = {k: v for k, v in (("parent_model", parent_model), ("workdir", workdir)) if v}
    if approved:
        extra["approved_by_human"] = True
    payload = json.dumps({"task_id": tid, "message": message, "status": "queued", "timestamp": now(), **extra}, ensure_ascii=False)
    redis().call("SET", f"task:{tid}", payload, "EX", TTL)
    log(f"[{now()}] [TASK:{tid}] {message} -> stored")
    return tid


def enqueue(message, parent_model=None, workdir=None):
    """Store a task and drop it in incoming_tasks/ for the listener to execute."""
    human.require("enqueue")
    tid = submit(message, parent_model, workdir, approved=True)
    INCOMING.mkdir(parents=True, exist_ok=True)
    tmp = INCOMING / f"{tid}.tmp"  # rename so the listener never reads a half-written file
    tmp.write_text(message, encoding="utf-8")
    os.replace(tmp, INCOMING / f"{tid}.txt")
    return tid


def status(tid):
    h = redis().call("HGETALL", f"taskstate:{tid}") or []
    d = dict(zip(h[::2], h[1::2]))
    if not d:
        d = {"status": "queued"} if redis().call("EXISTS", f"task:{tid}") else {"status": "unknown"}
    d["result"] = d.get("result", "")[:1000]
    return d


def _failed(gate_out):
    try:
        return [n for n, g in json.loads(gate_out)["gates"].items() if not g["ok"]]
    except Exception:
        return ["unknown"]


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


def execute(tid, message):
    """Run one task; any crash marks it failed so it never stays "running"."""
    try:
        return _execute(tid, message)
    except Exception as e:
        try:
            redis().call("HSET", f"taskstate:{tid}", "status", "failed", "error", f"{type(e).__name__}: {e}"[:500], "finished", now())
        except (RedisError, OSError):
            pass
        raise


def _execute(tid, message):
    """FLOW_GATE=1: gate after each attempt, retry with the gate output (FLOW_RETRIES) inside one budget.
    API trouble (503, 429, timeouts) is retried with backoff and falls over to the next FLOW_BACKENDS entry."""
    budget, gated = float(os.environ.get("FLOW_MAX_USD", "0.50")), os.environ.get("FLOW_GATE") == "1"
    retries, model = int(os.environ.get("FLOW_RETRIES", "2")), os.environ.get("FLOW_MODEL", "haiku")
    key, r_ = f"taskstate:{tid}", redis()
    try:
        task = json.loads(r_.call("GET", f"task:{tid}") or "{}")
    except ValueError:
        task = {}
    parent = task.get("parent_model")
    workdir = task.get("workdir") or os.environ.get("FLOW_WORKDIR", str(ROOT))
    if not os.path.isdir(workdir):
        raise OSError(f"workdir {workdir} does not exist")
    chain = agents.chain_from_env(f"claude:{model}", parent)  # a task is hands-on work: role "code"
    if parent:
        model = chain[0]

    def hset(**kv):
        r_.call("HSET", key, *[x for k, v in kv.items() for x in (k, v)])
        r_.call("EXPIRE", key, TTL)

    hset(status="running", started=now(), model=model)
    t0 = time.time()
    rec = {"event": "exec", "task_id": tid, "model": model}
    tok = dict(input_tokens=0, cache_read=0, cache_create=0, output_tokens=0)
    spent, attempt, ok, res, gate_out, first_fail, trace = 0.0, 0, False, agents.Result(False), "", "", []
    prompt = bridge.recall(message) + message
    estimator = CostEstimator()  # one pricing snapshot for this task's budget (cost.py is the single source of truth)
    while True:
        attempt += 1
        gate_failed = False
        o = agents.Opts(workdir, os.environ.get("FLOW_TOOLS", agents.READ_TOOLS), max(budget - spent, 0.01), int(os.environ.get("FLOW_TIMEOUT", "600")))
        res, cost, tokens = agents.call(chain, prompt, o, trace)
        if cost == 0 and tokens:
            who = res.backend or (chain[0].rstrip("!+") if chain else "")
            if who.startswith("agy:"):  # agy reports tokens, not dollars: estimate its spend so the budget below still binds
                cost = estimator.estimate(who, tokens)
        spent += cost
        for k, v in tokens.items():
            tok[k] = tok.get(k, 0) + v
        ok = res.ok
        if ok and gated:
            g = gate.run_gates(workdir)
            gate_out = json.dumps(g, ensure_ascii=False)
            gate_failed, ok = not g["ok"], g["ok"]
        if ok or not gate_failed or attempt > retries or spent >= budget:
            break
        first_fail = first_fail or gate_out
        prompt = f"{message}\n\nYour previous attempt failed these automated checks. Fix them:\n{gate_out[:1500]}"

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
    if gated and gate_out:
        rec["gate_ok"] = not gate_failed
        if attempt > 1:  # a retry happened: keep the lesson so recall finds it next time
            outcome = "still failing after" if gate_failed else "fixed by"
            bridge.record_recipe(",".join(_failed(first_fail)), f"task '{message[:80]}': {outcome} {attempt} attempts; first failure {first_fail[:300]}")
    if ok:
        bridge.learn(tid, message, result)
    hset(**{k: v for k, v in rec.items() if k not in ("event", "task_id")}, result=result, gate=gate_out[:1000], finished=now())
    log(json.dumps({"ts": now(), **rec}, ensure_ascii=False))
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
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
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


class _Refused(Exception):
    pass


def _human_approved(stem, redis_):
    """True only if the file stem is a task id whose stored record carries approved_by_human (set by enqueue under a human grant)."""
    if not stem.isdigit():
        return False
    raw = redis_.call("GET", f"task:{stem}")
    if not raw:
        return False
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        rec = json.loads(raw)
    except ValueError:
        return False
    return isinstance(rec, dict) and rec.get("approved_by_human") is True


def _process(path, redis_):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = INCOMING / "failed"
    message = _read_task(path)
    if message:
        tid = None
        try:
            if not _human_approved(path.stem, redis_):
                text = f"refused {path.name}: not human-approved"
                print(text, flush=True)
                log(f"[{now()}] {text}")
                raise _Refused(text)
            tid = path.stem
            ok, rec = execute(tid, message)
            dest = INCOMING / ("processed" if ok else "failed")
            (LOGS / f"{path.stem}_{stamp}.log").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"{'done' if ok else 'failed'} task {tid} ({rec['attempts']} attempt(s), ${rec['cost_usd']})", flush=True)
        except (RedisError, OSError) as e:
            if tid is None:  # Redis was down before the task was tried: keep it queued for the next poll instead of parking it as failed
                if path.name not in _WARNED:
                    _WARNED.add(path.name)
                    print(f"redis unavailable, {path.name} stays queued: {type(e).__name__}: {e}", flush=True)
                return
            print(f"error on {path.name}: {type(e).__name__}: {e}", flush=True)
        except _Refused:
            pass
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
    from flow_engine import plan  # late import: plan needs engine
    r = redis()
    try:
        while True:
            # ponytail: tasks run one at a time; add a worker pool if queue depth matters
            plan.resume_stale()  # a plan runner that died mid-run is restarted here
            for p in sorted(INCOMING.glob("*.txt"), key=lambda p: p.stat().st_mtime):
                if time.time() - p.stat().st_mtime > 1:  # still being written otherwise
                    _process(p, r)
            time.sleep(poll)
    except KeyboardInterrupt:
        return 0
