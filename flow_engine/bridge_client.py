"""CLI-only client for the Agent_system package (`agent-system`): explicit timeout, retries on transient failures, structured results."""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

TRANSIENT_CODES = (124, 127)

ABS_PATH = re.compile(r"(?<![\w.])/(?:mnt|home|Users|opt|srv|var)/[^\s,;:)\]]+")


@dataclass
class Result:
    ok: bool
    data: str = ""
    error: str = ""


def discover_agent_system():
    """Find agent-system next to this interpreter (shared venv) or on PATH."""
    exe = "agent-system.exe" if os.name == "nt" else "agent-system"
    for cand in (Path(sys.executable).parent / exe, shutil.which("agent-system")):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def local(item, root):
    """False when an insight cites an absolute path outside the repo being worked on: an agent given a foreign path reads and writes there (Light-Story audit, 2026-11-11)."""
    root = os.path.realpath(root or os.environ.get("FLOW_WORKDIR") or os.getcwd())
    return all(os.path.realpath(p) == root or os.path.realpath(p).startswith(root + os.sep) for p in ABS_PATH.findall(item))


def _error_of(proc):
    text = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    return text or f"agent-system exited {proc.returncode}"


def _text_of(value):
    if isinstance(value, bytes):
        return value.decode(errors="ignore")
    return value or ""


class BridgeClient:
    """Agent-system CLI contract: every call is one `agent-system` invocation with `timeout`, retried `retries` times on transient exits (124 timeout, 127 missing binary), and reported as a structured Result instead of raising."""

    def __init__(self, timeout=30, retries=2, agent_system_path=None, runner=None, agent_system_resolver=None):
        self.timeout = timeout
        self.retries = max(0, retries)
        self.agent_system_path = agent_system_path
        self._runner = runner
        self._agent_system_resolver = agent_system_resolver

    def agent_system(self):
        if self.agent_system_path is not None:
            return str(self.agent_system_path)
        if self._agent_system_resolver is not None:
            return self._agent_system_resolver()
        return discover_agent_system()

    def _subprocess_once(self, args, cwd=None, timeout=None):
        exe = self.agent_system()
        if not exe:
            return subprocess.CompletedProcess(args, 127, "", "agent-system not installed")
        try:
            return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired as e:
            return subprocess.CompletedProcess(args, 124, _text_of(e.stdout), _text_of(e.stderr) or str(e) or "timed out")
        except FileNotFoundError as e:
            return subprocess.CompletedProcess(args, 127, "", str(e))
        except OSError as e:
            return subprocess.CompletedProcess(args, 1, "", str(e))

    def _run_once(self, args, cwd=None, timeout=None):
        if self._runner is not None:
            return self._runner(args, cwd=cwd, timeout=timeout)
        return self._subprocess_once(args, cwd=cwd, timeout=timeout)

    def run_agent(self, *args, cwd=None, timeout=None):
        limit = self.timeout if timeout is None else timeout
        proc = self._run_once(args, cwd=cwd, timeout=limit)
        for _ in range(self.retries):
            if proc.returncode not in TRANSIENT_CODES:
                break
            proc = self._run_once(args, cwd=cwd, timeout=limit)
        return proc

    def recall(self, message, max_bytes=1200, root=None):
        """Prior insights relevant to the task, as a short prompt prefix ('' when nothing useful). Insights naming paths outside `root` (default FLOW_WORKDIR or cwd) are dropped."""
        if os.environ.get("FLOW_RECALL", "1") != "1":
            return Result(ok=True, data="")
        proc = self.run_agent("memory", "search", "--query", message[:300], "--top-k", "3")
        if proc.returncode != 0:
            return Result(ok=False, data="", error=_error_of(proc))
        try:
            raw = json.loads(proc.stdout or "")
        except ValueError as e:
            return Result(ok=False, data="", error=f"invalid agent-system response: {e}")
        if not isinstance(raw, list):
            return Result(ok=False, data="", error="invalid agent-system response: expected a list")
        items = [r["content"][:200] for r in raw if isinstance(r, dict) and isinstance(r.get("content"), str)]
        items = [i for i in items if local(i, root)]
        if not items:
            return Result(ok=True, data="")
        text = "Known from earlier tasks (use only if relevant):\n" + "\n".join(f"- {i}" for i in items)
        return Result(ok=True, data=text.encode()[:max_bytes].decode(errors="ignore") + "\n\n")

    def learn(self, task_id, message, result):
        """Index a finished task so the next recall can find it."""
        if os.environ.get("FLOW_LEARN", "1") != "1" or not result:
            return Result(ok=True, data="")
        proc = self.run_agent("memory", "index", "--id", f"flow-{task_id}", "--category", "core_knowledge",
                              "--content", f"task: {message[:150]} -> {result[:300]}")
        if proc.returncode != 0:
            return Result(ok=False, data="", error=_error_of(proc))
        return Result(ok=True, data=proc.stdout or "")

    def record_recipe(self, key, text):
        """Store `text` under `key` verbatim (the `flow-gate:` prefix is the bridge module's convention, not this client's)."""
        proc = self.run_agent("memory", "recipe-record", "--key", key, "--recipe", text)
        if proc.returncode != 0:
            return Result(ok=False, data="", error=_error_of(proc))
        return Result(ok=True, data=proc.stdout or "")

    def get_recipe(self, key):
        """Stored recipe for `key` (at most 500 chars); a plain-text 'no recipe' answer is a structured miss, not an exception."""
        proc = self.run_agent("memory", "recipe-get", "--key", key)
        if proc.returncode != 0:
            return Result(ok=False, data="", error=_error_of(proc))
        try:
            raw = json.loads(proc.stdout or "")
        except ValueError as e:
            return Result(ok=False, data="", error=f"invalid agent-system response: {e}")
        recipe = raw.get("recipe") if isinstance(raw, dict) else None
        if not isinstance(recipe, str):
            return Result(ok=False, data="", error="invalid agent-system response: missing recipe")
        return Result(ok=True, data=recipe[:500])
