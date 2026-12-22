"""Sub-agent backends (claude, agy, opencode) behind one call with retry, backoff and fallback.

A backend spec is "claude:haiku", "claude:sonnet", "agy[:model-id]", "opencode[:provider/model]" or "api:<provider>/<model>" (HTTP, see api.py).
Suffix "!" pins the model: persistent retries in fresh sessions, and NEVER a fallback to another model.
Suffix "+" prefers the model with persistent retries, then (only if it truly cannot be called) the next spec runs.
Transient failures (503/529/429/timeouts/connection resets) are retried with exponential backoff;
a hard failure (auth, bad request, exhausted retries) falls through to the next backend in the chain.
Every attempt is appended to `trace` so the final report can prove what happened.
"""

import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from flow_engine import filelock, sandbox, secrets
from flow_engine.backend_config import backend_setting
from flow_engine.cost import estimate_spent
from flow_engine.result import (
    Result,  # now lives in flow_engine/result.py (leaf); api.py imports it directly — no more agents<->api cycle (audit C3)
)

# matched against error text only, never against a successful answer
TRANSIENT = re.compile(
    r"\b(429|500|502|503|504|529)\b|overload|rate.?limit|capacity|temporar|time[sd]?[ -]?out|ECONNRESET|ECONNREFUSED|"
    r"connection (reset|closed|error|refused)|try again|unavailable|high demand|stream (closed|ended)", re.IGNORECASE)

READ_TOOLS = "Read,Grep,Glob"
WRITE_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
# C1: short system prompt for prompt-only claude calls (replaces the default one, measured 4976 -> 2628 cache_create tokens)
PROMPT_ONLY_SYSTEM = "You are a careful reviewer. Follow the user's instructions exactly and answer only in the format they ask for."
BASH_ALLOW = os.environ.get("FLOW_BASH_ALLOW", "Bash(python3:*) Bash(python:*) Bash(pytest:*) Bash(git status:*) Bash(git diff:*) Bash(ls:*) Bash(cat:*)")


# errors no retry can fix: fail loudly instead of looping forever
PERMANENT = re.compile(r"\b(401|403)\b|api key|unauthori[sz]ed|forbidden|expired|invalid (model|argument)|(model|command) .{0,40}not found|unknown model|unsupported model|billing|"
                       r"OCI runtime|no such file or directory|exec failed|permission denied|docker daemon|not found in \$PATH", re.IGNORECASE)
# Audit C3: agents must not import engine (that edge closed the engine/agents cycle).
# engine hands in its ROOT through this seam (a call-time read of the engine.ROOT global, so
# monkeypatching engine.ROOT still works); the fallback is the same expression as engine.ROOT.
_engine_root = None


def set_engine_root(fn):
    """Install the engine-root getter (engine does this at import time)."""
    global _engine_root
    _engine_root = fn


def code_model() -> str:
    return backend_setting("FLOW_CODE_MODEL", "code_model")


def general_model() -> str:
    return backend_setting("FLOW_GENERAL_MODEL", "general_model")


def agy_default_model() -> str:
    return backend_setting("FLOW_AGY_MODEL", "agy_model")


# USD pricing for agy models lives in flow_engine/cost.py (PricingTable there is the single source of truth,
# a model not in the table has an unknown cost (None), never a guessed rate).


@dataclass
class Opts:
    workdir: str = "."
    tools: str = READ_TOOLS
    budget: float = 0.50
    timeout: int = 600
    resume: str = ""
    on_group: object = None  # called with the agent's process group id right after it starts (plan.py records it for recover)
    prompt_only: bool = False  # True: the prompt holds everything the call needs, no repo access. claude gets no tools; the api backend has none either
    read_repo: bool = False  # with prompt_only: claude keeps its read tools anyway (the interview is told to read the repo first)
    token_cap: int = 0  # api only: most tokens this call may spend (estimated input + max_tokens). 0 = no cap. CLI backends cannot be capped mid-call, so one running call can overshoot a plan's token budget
    events: object = None  # a list: claude runs with stream-json and appends each tool call as {step, turn, tool, file}. None: the json path, no events
    step: int = 0  # stamped on each recorded tool event
    budget_exhausted: object = None  # callback checks unrecorded usage against current plan balance
    role: str = ""  # "code" (map, step, scout) or "general" (planner, review, SHIP): the api backend reads it for its role policy
    tag: str = ""  # plan id, or "<plan>/<step>" on a step call: for logs and call records


def claude_bin():
    if os.environ.get("FLOW_CLAUDE"):
        return os.environ["FLOW_CLAUDE"]
    real = Path.home() / ".local" / "bin" / "claude.real"  # host binary; plain `claude` may be a Docker wrapper
    return str(real) if real.exists() else shutil.which("claude")


def _fail(msg, backend, force_transient=None):
    msg = (msg or "unknown error").strip()[:400]
    return Result(False, error=msg, transient=TRANSIENT.search(msg) is not None if force_transient is None else force_transient, backend=backend)


# Global cap on concurrent agent subprocesses (FLOW_MAX_AGENTS, default 4, minimum 1).
# Two layers: a threading.BoundedSemaphore for threads in this process, and one OS file lock per slot
# (slot-0..N-1 under FLOW_SLOT_DIR, default <tempdir>/flow-agent-slots) so separate plan runners share the cap.
# OS locks are released by the kernel when a process dies, so a killed runner never leaks a slot.
_sem, _sem_n = None, 0
_sem_lock = threading.Lock()


def max_agents():
    try:
        n = int(os.environ.get("FLOW_MAX_AGENTS", "4"))
    except ValueError:
        n = 4
    return max(1, n)


def _acquire_file_slot(n):
    d = Path(os.environ.get("FLOW_SLOT_DIR") or Path(tempfile.gettempdir()) / "flow-agent-slots")
    d.mkdir(parents=True, exist_ok=True)
    while True:
        for i in range(n):
            f = open(d / f"slot-{i}.lock", "a+")
            try:
                filelock.acquire(f, blocking=False)
                return f
            except OSError:
                f.close()
        time.sleep(0.05)


def _release_file_slot(f):
    try:
        filelock.release(f)
    finally:
        f.close()


@contextmanager
def _slot():
    global _sem, _sem_n
    n = max_agents()
    with _sem_lock:
        if _sem is None or _sem_n != n:
            _sem, _sem_n = threading.BoundedSemaphore(n), n
        sem = _sem
    sem.acquire()
    try:
        f = _acquire_file_slot(n)
        try:
            yield
        finally:
            _release_file_slot(f)
    finally:
        sem.release()


@contextmanager
def slot():
    """Hold one FLOW_MAX_AGENTS slot, the same one an agent call takes.

    Used by the tests gate and plan.accept, so they share FLOW_MAX_AGENTS with agents
    instead of running several full suites at once.
    """
    with _slot():
        yield


def new_group():
    """Popen kwargs that put the child in its own process group, so a timeout can kill its children too."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


# an agent's command line names claude or agy (also the bwrap-wrapped and claude.real forms); a stray "fake_claude.py" does not count
AGENT_CMD = re.compile(r"(?:^|[\s/])(?:claude|agy)(?:\.real)?(?:\s|$)")


def _load_libc():
    """libc for prctl, loaded once at import: the fork child must not import ctypes (an import lock held by another thread can deadlock it)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True)
    except Exception:
        return None


_LIBC = _load_libc()


def _die_with_runner():
    """Linux, runs in the child before exec: PR_SET_PDEATHSIG makes the kernel SIGKILL the agent when the thread that forked it exits.
    That thread is a step thread of the plan runner, alive as long as the runner, so this fires only when the runner dies (SIGKILL, crash).
    Note: PDEATHSIG is tied to the forking thread, not the process. Step threads live as long as the runner's pool, so this is acceptable.
    Any failure leaves the old behaviour: no-op."""
    try:
        _LIBC.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG = 1
    except Exception:
        pass


def _group_cmdlines(pgid):
    """Command lines of the live processes in process group pgid. Group members, not just the leader: once the leader dies, its children stay in the group."""
    if sys.platform.startswith("linux"):
        out = []
        for d in Path("/proc").iterdir():
            if not d.name.isdigit():
                continue
            try:
                stat = (d / "stat").read_text(errors="replace")
                if int(stat.rsplit(")", 1)[1].split()[2]) == pgid:  # field 5 (pgrp), after the "(comm)" which may hold spaces
                    out.append((d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace"))
            except (OSError, ValueError, IndexError):
                continue  # the process exited while we looked
        return out
    if os.name == "nt":
        return []
    p = subprocess.run(["ps", "-axo", "pgid=,args="], capture_output=True, text=True, errors="replace")
    return [line.split(None, 1)[1] for line in p.stdout.splitlines() if line.split()[:1] == [str(pgid)] and len(line.split(None, 1)) == 2]


def kill_orphan_group(pgid):
    """SIGKILL an agent process group a dead runner left behind. Only if it still holds an agent: the pgid may have been reused. True if killed."""
    if os.name == "nt" or pgid <= 1 or pgid == os.getpgrp():
        return False
    if not any(AGENT_CMD.search(c) for c in _group_cmdlines(pgid)):
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return False
    return True


def kill_group(p):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # session leader: its process group id is its pid
        except OSError:
            pass  # already gone
    p.kill()
    p.wait()


def _run(cmd, o, stdin=None, env=None):
    with _slot():  # only the subprocess itself holds a slot: backoff sleeps happen outside
        if env is None:
            env = secrets.agent_env()
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             cwd=o.workdir, env=env, preexec_fn=_die_with_runner if sys.platform.startswith("linux") else None, **new_group())
        if o.on_group:
            o.on_group(p.pid)  # session leader: its pid is the process group id
        try:
            out, err = p.communicate(stdin, timeout=o.timeout)
        except subprocess.TimeoutExpired:
            kill_group(p)  # subprocess.run would kill only the direct child and leave its children running
            raise
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def _tool_result_text(content):
    """A tool_result content is a string or a list of {type: 'text', text} blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def _scratch_root(workdir):
    """Temp root for the prompt-only scratch dir. A TMPDIR inside the worktree or the engine root would put that tree's
    CLAUDE.md files back on claude's ancestor chain, so such a TMPDIR falls back to /tmp on POSIX."""
    root = _engine_root() if _engine_root is not None else os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent
    avoid = [Path(workdir).resolve(), Path(root).resolve()]
    tmp = Path(tempfile.gettempdir()).resolve()
    if sys.platform != "win32" and any(tmp == a or a in tmp.parents for a in avoid):
        return "/tmp"  # ponytail: fixed /tmp, not a user-chosen temp root; add a scratch-root setting if /tmp is ever unusable
    return str(tmp)


def run_claude(model, prompt, o):
    backend = sandbox.available()
    exe = "claude" if backend == "kiri" else claude_bin()
    if not exe:
        return _fail("claude CLI not found (install it or set FLOW_CLAUDE)", f"claude:{model}", False)
    # ponytail: --setting-sources project + strict MCP + no slash commands cuts a ~125k-token session preamble to ~7k
    # prompt-only: the prompt holds everything the call needs, so the CLI gets no tools ("" = none; checked against claude 2.1.346)
    tools = "" if o.prompt_only and not o.read_repo else o.tools
    cmd = [exe, "-p", "--model", model, "--output-format", "json", "--no-session-persistence", "--max-budget-usd", f"{o.budget:.2f}",
           "--setting-sources", "project", "--strict-mcp-config", "--disable-slash-commands", "--tools", tools]
    if os.environ.get("FLOW_CLAUDE_EFFORT"):  # low|medium|high|xhigh|max; unset = the CLI default
        cmd += ["--effort", os.environ["FLOW_CLAUDE_EFFORT"]]
    if "Edit" in o.tools or "Write" in o.tools or "Bash" in o.tools:
        cmd += ["--permission-mode", "acceptEdits", "--allowedTools", BASH_ALLOW]
    if isinstance(o.events, list):
        i = cmd.index("--output-format")
        cmd[i + 1:i + 2] = ["stream-json", "--verbose"]
    # C1: claude -p loads the CLAUDE.md files of its cwd's ancestors (~11K tokens under a worktree). A prompt-only call has no
    # tools, so it runs from an empty scratch dir outside any repo; sandbox.wrap still binds the worktree as before.
    scratch = None
    try:
        if o.prompt_only and not o.read_repo:
            cmd += ["--system-prompt", PROMPT_ONLY_SYSTEM]
            scratch = tempfile.mkdtemp(prefix="flow-prompt-", dir=_scratch_root(o.workdir))
        if backend is not None:
            cmd = sandbox.wrap(cmd, o.workdir)
        else:
            sandbox.warn_no_sandbox()
        p = _run(cmd, replace(o, workdir=scratch) if scratch else o, stdin=prompt)
    except subprocess.TimeoutExpired:
        return _fail(f"timeout after {o.timeout}s", f"claude:{model}", True)
    except OSError as e:
        return _fail(str(e), f"claude:{model}", False)
    finally:
        if scratch is not None:  # removed on every path, including a non-OSError from sandbox.wrap
            shutil.rmtree(scratch, ignore_errors=True)
    if isinstance(o.events, list):
        r = None
        turn = 0
        by_id = {}  # tool_use id -> its trace event, so a later tool_result can attach its error
        for line in p.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "assistant":
                turn += 1
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                    ev = {"step": o.step, "turn": turn, "tool": block.get("name", ""), "file": inp.get("file_path") or inp.get("path") or ""}
                    if block.get("name") == "Bash":
                        cmd = inp.get("command")
                        ev["cmd"] = secrets.redact(cmd)[:120] if isinstance(cmd, str) else ""  # redact first: a cut token would escape the pattern
                    o.events.append(ev)
                    if isinstance(block.get("id"), str):
                        by_id[block["id"]] = ev
            elif obj.get("type") == "user":
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("is_error") is not True:
                        continue
                    tid = block.get("tool_use_id")
                    if not isinstance(tid, str) or tid not in by_id:
                        continue
                    ev = by_id[tid]
                    text = _tool_result_text(block.get("content"))
                    ev["error"] = secrets.redact(text)[:120]  # redact first, as for cmd
                    if "No such tool available" in text:
                        ev["denied"] = True
            elif obj.get("type") == "result":
                r = obj
        if r is None:
            return _fail(p.stderr or p.stdout or f"exit {p.returncode}", f"claude:{model}")
        if isinstance(r.get("permission_denials"), list):
            for d in r["permission_denials"]:
                if isinstance(d, dict) and isinstance(d.get("tool_use_id"), str) and d["tool_use_id"] in by_id:
                    by_id[d["tool_use_id"]]["denied"] = True
    else:
        try:
            out = json.loads(p.stdout)
            r = [e for e in out if e.get("type") == "result"][-1] if isinstance(out, list) else out
        except Exception:
            return _fail(p.stderr or p.stdout or f"exit {p.returncode}", f"claude:{model}")
        if not isinstance(r, dict):
            return _fail(p.stderr or p.stdout or f"exit {p.returncode}", f"claude:{model}")
    u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
    tokens = {"input_tokens": u.get("input_tokens", 0), "cache_read": u.get("cache_read_input_tokens", 0),
                  "cache_create": u.get("cache_creation_input_tokens", 0), "output_tokens": u.get("output_tokens", 0)}
    if p.returncode != 0 or r.get("is_error"):
        res = _fail(r.get("result") or p.stderr or f"exit {p.returncode}", f"claude:{model}")
        res.cost, res.tokens = r.get("total_cost_usd", 0), tokens
        return res
    return Result(True, r.get("result") or "", r.get("total_cost_usd", 0), tokens, backend=f"claude:{model}")


def run_agy(model, prompt, o):
    exe = os.environ.get("FLOW_AGY") or shutil.which("agy")
    model = model or agy_default_model()
    name = f"agy:{model}"
    if not exe:
        return _fail("agy CLI not found", name, False)
    # --model is always explicit: never rely on a default that a wrapper or settings change could swap
    cmd = [exe, "-p", prompt, "--model", model, "--output-format", "json", "--print-timeout", f"{o.timeout}s"]
    if o.resume:
        cmd += ["--conversation", o.resume]
    if "Edit" in o.tools or "Write" in o.tools or "Bash" in o.tools:
        cmd += ["--mode", "accept-edits"]
    try:
        p = _run(cmd, o)
    except subprocess.TimeoutExpired:
        return _fail(f"timeout after {o.timeout}s", name, True)
    except OSError as e:
        return _fail(str(e), name, False)
    try:
        r = json.loads(p.stdout)
    except Exception:
        return _fail(p.stderr or p.stdout or f"exit {p.returncode}", name)
    u = r.get("usage", {})
    tokens = {"input_tokens": u.get("input_tokens", 0), "cache_read": u.get("cache_read_tokens", 0), "cache_create": 0, "output_tokens": u.get("output_tokens", 0),
                  "thinking": u.get("thinking_tokens", 0)}
    sid = r.get("conversation_id", "") or o.resume
    cost = estimate_spent(model, tokens)  # agy reports tokens, not dollars: estimated from cost.py. None = unknown (unpriced or malformed price): the call is already paid, so never raise here
    if r.get("status") != "SUCCESS":
        res = _fail(f"{r.get('status')}: {r.get('response', '')}", name)
        res.session, res.tokens, res.cost = sid, tokens, cost
        return res
    if cost is not None and cost > o.budget:  # an unknown cost cannot be checked against the USD cap; the token budget still applies
        return Result(False, error=f"agy budget exceeded: estimated ${cost:.4f} > budget ${o.budget:.2f}", cost=cost, tokens=tokens,
                      backend=name, session=sid, over_budget=True)
    return Result(True, r.get("response", ""), cost, tokens, backend=name, session=sid)


def run_opencode(model, prompt, o):
    exe = os.environ.get("FLOW_OPENCODE") or shutil.which("opencode")
    if not exe:
        return _fail("opencode CLI not found", "opencode", False)
    cmd = [exe, "run", prompt, "--format", "json", "--dir", o.workdir] + (["-m", model] if model else [])
    try:
        p = _run(cmd, o, env=secrets.agent_env({"NO_SANDBOX": "1"}))  # NO_SANDBOX: host binary, not the Docker wrapper
    except subprocess.TimeoutExpired:
        return _fail(f"timeout after {o.timeout}s", "opencode", True)
    except OSError as e:
        return _fail(str(e), "opencode", False)
    texts, err, cost, tok = [], None, 0.0, {"input_tokens": 0, "cache_read": 0, "cache_create": 0, "output_tokens": 0}
    permanent = False
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "error":
            d = (ev.get("error") or {}).get("data") or {}
            err = f"{d.get('statusCode', '')} {d.get('message') or ev.get('error')}"
            if d.get("isRetryable") is False and not TRANSIENT.search(str(d.get("statusCode", ""))):
                permanent = True
        elif ev.get("type") == "text":
            texts.append((ev.get("part") or {}).get("text") or ev.get("text") or "")
        elif ev.get("type") == "step_finish":
            pt = ev.get("part") or {}
            cost += pt.get("cost", 0) or 0
            t = pt.get("tokens") or {}
            tok["input_tokens"] += t.get("input", 0)
            tok["output_tokens"] += t.get("output", 0)
            cache = t.get("cache") or {}
            tok["cache_read"] += cache.get("read", 0)
            tok["cache_create"] += cache.get("write", 0)
    if err or p.returncode != 0 or not texts:
        result = _fail(err or p.stderr or "no text in opencode output", "opencode", False if permanent else None)
        return replace(result, cost=cost, tokens=tok)
    return Result(True, "".join(texts).strip(), cost, tok, backend="opencode")


def run_api(model, prompt, o):
    from flow_engine import api  # lazy: api.py imports Result from this module
    return api.run_api(model, prompt, o)


# --- Ollama local backend (SRS v3.0 §5): data stays on the owner's server, one slot instance-wide ---

def ollama_base():
    return backend_setting("OLLAMA_BASE_URL", "ollama_base_url").rstrip("/")


def ollama_default_model():
    return backend_setting("FLOW_OLLAMA_MODEL", "ollama_model")


def ollama_api_key():
    """AHE proxy (port 11436) requires an `x-api-key` header; raw Ollama (11434) does not.
    Read from OLLAMA_API_KEY env or ROOT/.ollama_key (never printed, never committed)."""
    key = os.environ.get("OLLAMA_API_KEY", "").strip()
    if key:
        return key
    if _engine_root is not None:
        root = _engine_root()
    else:  # standalone fallback (no engine import): the same expression as engine.ROOT
        root = Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent)
    f = root / ".ollama_key"
    if f.is_file():
        return f.read_text(encoding="utf-8").strip()
    return ""


def run_ollama(model, prompt, o):
    """One chat completion against the local Ollama server. Cost is 0: local inference has no API bill,
    but tokens are still counted so the plan token budget sees the work."""
    import urllib.error
    import urllib.request
    model = model or ollama_default_model()
    if not model:
        return _fail("Set FLOW_OLLAMA_MODEL or pass ollama:<model>", "ollama", False)
    name = f"ollama:{model}"
    body = json.dumps({"model": model, "stream": False,
                       "options": {"num_ctx": int(os.environ.get("FLOW_OLLAMA_NUM_CTX", "8192"))},
                       "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    key = ollama_api_key()
    if key:
        headers["x-api-key"] = key  # AHE proxy: Bearer is rejected server-side, x-api-key is the contract
    req = urllib.request.Request(ollama_base() + "/api/chat", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=o.timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        return _fail(f"ollama HTTP {e.code}: {detail}", name, e.code in (429, 500, 502, 503, 504))
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return _fail(f"ollama unreachable at {ollama_base()}: {e}", name, True)
    text = ((data.get("message") or {}).get("content") or "").strip()
    tok = {"input_tokens": int(data.get("prompt_eval_count") or 0),
           "output_tokens": int(data.get("eval_count") or 0)}
    if not text:
        return _fail("ollama returned no text", name, False)
    return Result(True, text, 0.0, tok, backend=name)


def ollama_check():
    """`flow-task doctor`: is the local server up and is the model present? (data-not-leave-storage check)"""
    import urllib.error
    import urllib.request
    want = ollama_default_model()
    if not want:
        return False, "Set FLOW_OLLAMA_MODEL to check model availability"
    try:
        with urllib.request.urlopen(ollama_base() + "/api/tags", timeout=5) as r:
            tags = json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        return False, f"ollama unreachable at {ollama_base()}: {e}"
    have = {m.get("name", "") for m in tags.get("models", [])}
    if want not in have:
        return False, f"model {want} is not on the server (has: {', '.join(sorted(have)) or 'none'})"
    return True, f"ollama at {ollama_base()} serves {want}"


BACKENDS = {"claude": run_claude, "agy": run_agy, "opencode": run_opencode, "api": run_api, "ollama": run_ollama}


def policy_chain(parent_model, role="code"):
    """Sub-agent model policy from the model of the agent that handed us the work (its own id, e.g. from `agy models`).
    Gemini Hydrogen XHigh parent  -> inherit it, pinned: no other model, ever.
    Gemini Flash parent  -> role "code" (map, steps, scout: all hands-on work): Gemini Hydrogen XHigh pinned, persistent retries, never the flash planner: if it cannot be called the work fails.
                            role "general" (planner, review, SHIP): Gemini itself, then the lighter one."""
    m = (parent_model or "").lower()
    if os.environ.get("FLOW_POLICY", "").strip().lower() in ("off", "0", "false"):
        return []  # policy disabled: never rewrite the caller's model choice
    if m == backend_setting("FLOW_PINNED_PARENT", "pinned_parent").lower():
        return [f"agy:{parent_model}!"]
    if "gemini" in m and "flash" in m:
        return [f"agy:{code_model()}!"] if role in ("code", "explorer") else [f"agy:{parent_model}", f"agy:{general_model()}"]
    return []


def require_confirm(action: str, rest) -> None:
    """Mandatory human gate before flow-task acts: refuse unless the user confirmed.

    `rest` is the raw argv after the command word. Confirmed by any of: `--confirm`,
    or env FLOW_ASK_USER=0 (automation escape, e.g. the listener), or a yes typed here.
    Without a terminal and without a confirmation it raises ValueError (clean CLI error)
    instead of silently spending tokens. `action` names what was about to run (enqueue/approve).
    """
    if os.environ.get("FLOW_ASK_USER", "1") not in ("0", "off", "false") and "--confirm" not in rest:
        isatty = getattr(sys.stdin, "isatty", None)
        if not (isatty is not None and isatty() and getattr(sys.stdout, "isatty", lambda: False)()):
            raise ValueError(
                f"flow-task {action} is refused: a human has not confirmed this run.\n"
                f"  confirm now:        flow-task {action} ... --confirm\n"
                f"  or ask the user and re-run; automation may set FLOW_ASK_USER=0"
            )
        print(f"flow-task {action}: which model should run this, and do you approve? (y/n) ")
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            raise ValueError(f"flow-task {action} cancelled by the user (no approval given)")


def require_model(parent_model):
    """FLOW_REQUIRE_MODEL=1: a caller that does not say which model it is gets an error, instead of work that silently runs on the default backend."""
    if os.environ.get("FLOW_REQUIRE_MODEL") == "1" and not (parent_model or os.environ.get("FLOW_PARENT_MODEL") or os.environ.get("FLOW_BACKENDS")):
        raise ValueError("FLOW_REQUIRE_MODEL=1: pass --model <your own model id> (e.g. gemini-3.8-flash-high)")


def chain_from_env(default=None, parent_model=None, role="code"):
    """default None = FLOW_DEFAULT_BACKEND (config.toml models.default, a comma-separated chain), else the packaged default.
    Per-role overrides win first: FLOW_CODE_BACKENDS (hands: map, steps), FLOW_EXPLORER_BACKENDS (scout)."""
    role_env = {"code": "FLOW_CODE_BACKENDS", "explorer": "FLOW_EXPLORER_BACKENDS"}.get(role)
    if role_env and os.environ.get(role_env):
        return [s2.strip() for s2 in os.environ[role_env].split(",") if s2.strip()]
    if os.environ.get("FLOW_BACKENDS"):  # an explicit chain always wins
        return [s.strip() for s in os.environ["FLOW_BACKENDS"].split(",") if s.strip()]
    chain = policy_chain(parent_model or os.environ.get("FLOW_PARENT_MODEL"), role)
    out = []
    for s in chain or [x.strip() for x in (default or backend_setting("FLOW_DEFAULT_BACKEND", "default")).split(",") if x.strip()]:
        if s not in out:
            out.append(s)
    api_rung = os.environ.get(f"FLOW_POLICY_API_{role.upper()}")  # optional last rung per role; unset = no change
    pinned = any(s.endswith("!") for s in out)  # call() ends at a pinned spec and never falls back: a rung behind it could not run
    if api_rung and api_rung.strip() not in out and not pinned:
        out.append(api_rung.strip())
    return out


_model_prompt_lock = threading.Lock()


_model_confirm_recorder = None  # engine installs it: importing the ledger here would close an import cycle


def set_model_confirm_recorder(fn):
    """Install the function that writes one confirmed "backend:model" to the approval ledger."""
    global _model_confirm_recorder
    _model_confirm_recorder = fn


def _confirm_model(name, model):
    """Return the explicit model approved for this dispatch, including same-model retries."""
    if not model and name == "agy":
        model = agy_default_model()
    if not model and name == "ollama":
        model = ollama_default_model()
    with _model_prompt_lock:
        if not sys.stdin or not sys.stdin.isatty() or not sys.stderr or not sys.stderr.isatty():
            raise ValueError("Model approval requires an interactive terminal.")
        if not model:
            print(f"Enter model ID for {name} (blank cancels): ", end="", file=sys.stderr, flush=True)
            model = sys.stdin.readline().strip()
            if not model:
                raise ValueError("Model selection cancelled.")
        print(f"Allow {name}:{model} for this call and its retries? [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            raise ValueError("Model approval declined.")
    return model


def call(chain, prompt, o, trace=None, sleep=time.sleep):
    """Run the prompt on the first backend that succeeds. Returns (Result, total_cost, total_tokens).
    Pinned ("!") specs retry persistently and never fall back; preferred ("+") specs retry persistently, then fall back."""
    retries = int(os.environ.get("FLOW_API_RETRIES", "3"))
    persist = int(os.environ.get("FLOW_PIN_RETRIES", "10"))
    base, cap = float(os.environ.get("FLOW_BACKOFF_BASE", "2")), float(os.environ.get("FLOW_BACKOFF_CAP", "30"))
    pin_cap = float(os.environ.get("FLOW_PIN_BACKOFF_CAP", "60"))
    trace = trace if trace is not None else []
    spent, tokens, last, unknown = 0.0, {}, Result(False, error="no backend configured"), 0
    for i, raw in enumerate(chain):
        pinned, prefer = raw.endswith("!"), raw.endswith("+")
        spec = raw.rstrip("!+")
        name, _, model = spec.partition(":")
        fn = BACKENDS.get(name)
        if not fn:
            trace.append({"t": time.time(), "backend": spec, "ok": False, "error": "unknown backend", "action": "skip"})
            continue
        n, limit, ceiling = retries, retries, cap
        if pinned or prefer:
            n, limit, ceiling = persist, persist, pin_cap
        oo, prompt_now = (replace(o, resume="") if i else o), prompt
        for attempt in range(n + 1):
            if o.budget_exhausted and o.budget_exhausted(tokens):
                trace.append({"t": time.time(), "backend": spec, "attempt": attempt + 1, "ok": False, "transient": False,
                              "action": "token budget exhausted", "error": "plan token budget used up"})
                return Result(False, error="plan token budget used up", backend=spec, budget=True, unknown_cost=unknown), spent, tokens
            if attempt == 0:
                if name == "claude" and not model:
                    model = backend_setting("FLOW_CLAUDE_MODEL", "claude_model")
                if os.environ.get("FLOW_CONFIRM_MODEL") == "1":
                    try:
                        model = _confirm_model(name, model)
                        if _model_confirm_recorder:
                            _model_confirm_recorder(f"{name}:{model}")
                    except (ValueError, EOFError, OSError) as exc:
                        return Result(False, error=str(exc), backend=spec, unknown_cost=unknown), spent, tokens
                    except sqlite3.Error as exc:  # no ledger row, no paid call
                        return Result(False, error=f"model approval was not recorded: {exc}", backend=spec, unknown_cost=unknown), spent, tokens
                    spec = f"{name}:{model}"
            res = fn(model or None, prompt_now, oo)
            spent += res.cost or 0.0  # an unknown cost (None) adds nothing here; cost.warn_unknown logged it
            if res.cost is None:
                unknown += 1
            for k, v in res.tokens.items():
                tokens[k] = tokens.get(k, 0) + v
            ev = {"t": time.time(), "backend": spec, "attempt": attempt + 1, "ok": res.ok, "error": res.error[:200], "transient": res.transient}
            last = res
            if res.ok:
                trace.append({**ev, "action": "done"})
                return replace(res, unknown_cost=unknown), spent, tokens
            if res.over_budget:  # the budget is the limit, not the backend: no retry and no fallback
                trace.append({**ev, "action": "over budget: stop"})
                return replace(last, unknown_cost=unknown), spent, tokens
            permanent = PERMANENT.search(res.error) is not None and not res.transient
            # pinned/preferred: any error that a retry could cure is retried; others only when transient
            retryable = (res.transient or (pinned or prefer)) and not permanent
            if retryable and attempt < limit:
                backoff = min(ceiling, base * 2 ** attempt) * (0.5 + random.random() / 2)
                delay = min(ceiling, max(backoff, res.retry_after))
                oo = replace(o, resume="")
                if name == "agy":
                    kind = "transient error" if res.transient else "backend error"
                    prompt_now = f"{prompt}\n\nThe previous attempt ended with a {kind}. Check the current worktree before continuing."
                trace.append({**ev, "action": f"retry in {delay:.1f}s (fresh session)"})
                if not o.budget_exhausted or not o.budget_exhausted(tokens):
                    sleep(delay)
                continue
            if res.budget:
                trace.append({**ev, "action": "token budget used up: no fallback to a backend that cannot be capped"})
                return replace(last, unknown_cost=unknown), spent, tokens
            if pinned:
                trace.append({**ev, "action": "pinned model: no fallback to another model" + (" (permanent error)" if permanent else " (retries exhausted)")})
                return replace(last, unknown_cost=unknown), spent, tokens
            trace.append({**ev, "action": "fallback to next backend" if i < len(chain) - 1 else "give up"})
            break
    return replace(last, unknown_cost=unknown), spent, tokens
