"""OS sandbox for claude sub-agents: the step worktree is the only project path they can write.

Linux with bubblewrap (bwrap): the whole filesystem is mounted read-only, and only these paths are writable:
the step worktree, /tmp, and claude's own config (~/.claude, ~/.claude.json). Network stays on because the API needs it.
Sub-agents get no environment variable whose name matches secrets.SECRET_ENV (see secrets.agent_env). bwrap also hides the
secret directories and files listed in SECRET_DIRS and SECRET_FILES below, and the engine .env. Still visible: claude's own
credentials under ~/.claude and ~/.claude.json, and the network.
wrap(..., claude=False) hides ~/.claude and ~/.claude.json instead, for test code and acceptance commands that must not read them.
Commit and tag signing is off inside the sandbox because the signing keys are hidden, and agents must not sign as the user.
Without bwrap nothing stops a write; plan.py's escaping_paths post-check after each step is the only guard.
agy is not wrapped: its own sandbox already mounts only /mnt/second_drive and /tmp. opencode is not wrapped either.
So the secret paths are hidden from claude only: agy, opencode and any run without bwrap can still read them,
and a secret path inside the bound worktree is not hidden.
"""

import functools
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple, Optional


class SandboxStatus(NamedTuple):
    """Why the sandbox is or is not there. `kind` is "bwrap" when a sandbox really works, else None;
    `reason` names the cause so a caller can print an action instead of a bare None."""
    kind: Optional[str]
    reason: str
    detail: str = ""

    @property
    def available(self) -> bool:
        return self.kind is not None


def _probe_uncached() -> SandboxStatus:
    """Run bwrap once: on PATH is not enough, user namespaces may be blocked (nested container, some CI)."""
    if os.name == "nt":
        return SandboxStatus(None, "windows")
    if not shutil.which("bwrap"):
        return SandboxStatus(None, "missing-binary")
    try:
        p = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"], capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        return SandboxStatus(None, "probe-timeout")
    except OSError as e:
        return SandboxStatus(None, "probe-error", str(e)[:200])
    if p.returncode == 0:
        return SandboxStatus("bwrap", "ok")
    return SandboxStatus(None, "userns-blocked", (p.stderr or b"").decode("utf-8", "replace").strip()[:200])


@functools.lru_cache(maxsize=None)
def status() -> SandboxStatus:
    return _probe_uncached()


def _clear_status_cache():
    status.cache_clear()


def available():
    """'bwrap' when bubblewrap can really create a sandbox here, else None. Kept for callers that only ask yes/no."""
    return status().kind


_ACTIONS = {
    "windows": "sandbox unavailable on Windows: only the post-step escaping_paths check applies",
    "missing-binary": "sandbox unavailable: bwrap is not installed, so sub-agent writes are only checked after each step by "
                      "escaping_paths; install bubblewrap, or set FLOW_GATE_SANDBOX=0 to stop the gate from warning",
    "userns-blocked": "sandbox unavailable: bwrap cannot start because user namespaces are blocked (nested container or CI); "
                      "writes are only checked after each step by escaping_paths. Fix user namespaces, or set "
                      "FLOW_GATE_SANDBOX=0 to run without a sandbox on purpose",
    "probe-timeout": "sandbox unavailable: the bwrap probe timed out; writes are only checked after each step by escaping_paths",
    "probe-error": "sandbox unavailable: the bwrap probe failed; writes are only checked after each step by escaping_paths",
}


def doctor() -> dict:
    """A report a caller can print: ok/sandbox/reason plus an action that names the way out. Never a bare None."""
    st = status()
    if st.available:
        return {"ok": True, "sandbox": st.kind, "reason": st.reason, "message": f"sandbox {st.kind} is available"}
    return {"ok": False, "sandbox": None, "reason": st.reason,
            "message": _ACTIONS.get(st.reason, f"sandbox unavailable ({st.reason}); writes are only checked after each step by escaping_paths")}


def _claude_homes():
    home = Path.home()
    return [p for p in (home / ".claude", home / ".claude.json") if p.exists()]


SECRET_DIRS = ['.ssh', '.gnupg', '.aws', '.kube', '.gemini', '.config/gh', '.config/gcloud']
SECRET_FILES = ['.netrc', '.git-credentials', '.pypirc', '.npmrc', '.docker/config.json', '.local/share/opencode/auth.json']


def _inside(p, wd_path):
    return p.resolve() == wd_path or wd_path in p.resolve().parents


def _hidden(wd):
    """bwrap flags that hide the secret dirs and files that exist (an empty tmpfs or /dev/null over them); never the worktree.
    bwrap binds are nodev, so a hidden file is not empty but unreadable: opening it fails with "Permission denied"."""
    from flow_engine import engine  # lazy: engine imports agents, which imports this module
    home = Path.home()
    wd_path = Path(wd).resolve()

    out = []
    for rel in SECRET_DIRS:
        p = home / rel
        if p.is_dir() and not _inside(p, wd_path):
            out += ["--tmpfs", str(p)]
    for rel in SECRET_FILES:
        p = home / rel
        if p.is_file() and not _inside(p, wd_path):
            out += ["--ro-bind", "/dev/null", str(p)]
    env_file = Path(engine.ROOT) / ".env"
    if env_file.is_file() and not _inside(env_file, wd_path):
        out += ["--ro-bind", "/dev/null", str(env_file)]
    return out


def _no_signing(wd):
    """bwrap flags that bind a copy of the global git config with commit and tag signing off over the real one.
    The signing keys are hidden in the sandbox, so a signed commit would fail (rc 128)."""
    from flow_engine import engine  # lazy: engine imports agents, which imports this module
    home = Path.home()
    src = next((p for p in (home / ".gitconfig", home / ".config" / "git" / "config") if p.is_file()), None)
    if src is None:
        return []
    try:
        if _inside(src, Path(wd).resolve()):
            return []
        data = src.read_bytes() + b"\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n"  # bytes: a config that is not UTF-8 must not stop every agent
        # the name carries a hash of the content: a fake HOME in a test never overwrites the copy a live agent binds,
        # and a copy that exists is complete (written whole, then renamed), so it is not written again
        copy = Path(engine.ROOT) / "logs" / ("sandbox-gitconfig-" + hashlib.sha256(data).hexdigest()[:12])
        if not copy.is_file():
            copy.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=copy.parent, prefix=".tmp-")  # mode 0600, unique per call: parallel plan steps are threads of one process
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, copy)
    except OSError:
        return []
    return ["--ro-bind", str(copy), str(src)]


def _claude_hidden():
    """bwrap flags that hide claude's config: an empty tmpfs over the directory, /dev/null over the file."""
    out = []
    for p in _claude_homes():
        if p.is_dir():
            out += ["--tmpfs", str(p)]
        else:
            out += ["--ro-bind", "/dev/null", str(p)]
    return out


def wrap(argv, workdir, claude=True):
    """argv prefixed with bwrap: read-only /, read-write /tmp, the worktree and claude's config, secret paths hidden. Callers check available() first.
    claude=False (test code, acceptance, bench accept.sh) hides claude's config instead of binding it."""
    wd = str(Path(workdir).resolve())
    cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--bind", "/tmp", "/tmp", "--bind", wd, wd]
    if claude:
        for p in _claude_homes():
            cmd += ["--bind", str(p), str(p)]
    else:
        cmd += _claude_hidden()
    cmd += _hidden(wd)
    cmd += _no_signing(wd)
    return cmd + ["--die-with-parent", "--"] + list(argv)


_warned = False


def warn_no_sandbox():
    """One warning per process: without a sandbox the only write check is escaping_paths, after the step has run."""
    global _warned
    if _warned:
        return
    _warned = True
    from flow_engine import engine  # lazy: engine imports agents, which imports this module
    report = doctor()
    engine.log(json.dumps({"ts": engine.now(), "event": "sandbox", "level": "warning", "sandbox": None,
                           "reason": report["reason"], "message": report["message"]}))
