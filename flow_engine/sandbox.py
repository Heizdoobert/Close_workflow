"""OS sandbox for claude sub-agents: the step worktree is the only project path they can write.

Linux with bubblewrap (bwrap): the whole filesystem is mounted read-only, and only these paths are writable:
the step worktree, /tmp, and claude's own config (~/.claude, ~/.claude.json). Network stays on because the API needs it.
Sub-agents get no environment variable whose name matches secrets.SECRET_ENV (see secrets.agent_env). bwrap also hides the
secret directories and files listed in SECRET_DIRS and SECRET_FILES below, and the engine .env. Still visible: claude's own
credentials under ~/.claude and ~/.claude.json, and the network.
wrap(..., claude=False) hides ~/.claude and ~/.claude.json instead, for test code and acceptance commands that must not read them.
Commit and tag signing is off inside the sandbox because the signing keys are hidden, and agents must not sign as the user.
Kiri runs a local Linux toolchain image selected by FLOW_KIRI_IMAGE. It binds the worktree at /workspace
and starts with an empty home, adding Claude's config and auth variables only for Claude commands.
With no usable sandbox, plan.py's escaping_paths post-check after each step is the only write guard.
agy is not wrapped: its own sandbox already mounts only /mnt/second_drive and /tmp. opencode is not wrapped either.
So the secret paths are hidden from sandboxed commands only: agy, opencode and any unsandboxed run can still read them,
and a secret path inside the bound worktree is not hidden.
"""

from __future__ import annotations

import csv
import datetime
import functools
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple, Optional

# Audit C3: sandbox must not import engine (that edge closed the engine->gate->sandbox->engine cycle).
# engine installs both seams at import time: the root getter is a call-time read of the engine.ROOT
# global, so monkeypatching engine.ROOT still works (tests/test_sandbox.py patches it); the fallback
# is the same expression as engine.ROOT. Without a log sink the warning line is skipped (best-effort,
# like notify's outcome line).
_engine_root = None
_log_sink = None


def set_engine_root(fn):
    """Install the engine-root getter (engine does this at import time)."""
    global _engine_root
    _engine_root = fn


def set_log_sink(fn):
    """Install the JSON-line writer (engine does this at import time)."""
    global _log_sink
    _log_sink = fn


def _root() -> Path:
    if _engine_root is not None:
        return _engine_root()
    return Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent)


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
    env_file = _root() / ".env"
    if env_file.is_file() and not _inside(env_file, wd_path):
        out += ["--ro-bind", "/dev/null", str(env_file)]
    return out


def _no_signing(wd):
    """bwrap flags that bind a copy of the global git config with commit and tag signing off over the real one.
    The signing keys are hidden in the sandbox, so a signed commit would fail (rc 128)."""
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
        copy = _root() / "logs" / ("sandbox-gitconfig-" + hashlib.sha256(data).hexdigest()[:12])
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


class _BwrapAdapter:
    @staticmethod
    def probe(exe: str) -> bool:
        result = subprocess.run([exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                                capture_output=True, timeout=10)
        return result.returncode == 0

    @staticmethod
    def wrap(argv, workdir, claude: bool = True) -> list[str]:
        wd = str(Path(workdir).resolve())
        cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--bind", "/tmp", "/tmp", "--bind", wd, wd]
        if claude:
            for p in _claude_homes():
                cmd += ["--bind", str(p), str(p)]
        else:
            cmd += _claude_hidden()
        cmd += _hidden(wd)
        cmd += _no_signing(wd)
        if not claude and os.environ.get("FLOW_SANDBOX_NONET") == "1":  # test and acceptance code gets no network
            cmd.append("--unshare-net")
        return cmd + ["--die-with-parent", "--"] + list(argv)


class _KiriAdapter:
    """Run commands in a fresh Linux container using a local FLOW_KIRI_IMAGE."""

    options = ("run", "--rm", "-i", "--pull=never", "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--tmpfs", "/tmp",
               "--tmpfs", "/flow-home:mode=1777", "--env", "HOME=/flow-home")

    @staticmethod
    def probe(exe: str) -> bool:
        image = os.environ.get("FLOW_KIRI_IMAGE")
        if not image:
            return False
        result = subprocess.run([exe, *_KiriAdapter.options, "--entrypoint", "true", "--", image],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        return result.returncode == 0

    @staticmethod
    def _mount(source, target, readonly=False):
        # Docker parses --mount as CSV. Quote source paths containing commas.
        spec = io.StringIO()
        fields = ["type=bind", "source=" + str(source), "target=" + target]
        if readonly:
            fields.append("readonly")
        csv.writer(spec).writerow(fields)
        return ["--mount", spec.getvalue().rstrip("\r\n")]

    @staticmethod
    def wrap(argv, workdir, claude: bool = True) -> list[str]:
        exe = shutil.which("kiri")
        image = os.environ.get("FLOW_KIRI_IMAGE")
        if not exe or not image:
            raise RuntimeError("kiri requires a local FLOW_KIRI_IMAGE")
        wd = Path(workdir).resolve(strict=True)
        cmd = [exe, *_KiriAdapter.options, "--workdir", "/workspace"]
        cmd += _KiriAdapter._mount(wd, "/workspace")
        if claude:
            from flow_engine.secrets import KEEP_AUTH
            for path in _claude_homes():
                cmd += _KiriAdapter._mount(path, "/flow-home/" + path.name)
            for name in KEEP_AUTH:
                cmd += ["--env", name]
        program, *args = argv
        if program == sys.executable:
            program = "python"
        if program == "bash" and len(args) == 1 and Path(args[0]).is_absolute():
            script = Path(args[0]).resolve(strict=True)
            if script.is_relative_to(wd):
                args = ["/workspace/" + script.relative_to(wd).as_posix()]
            else:
                cmd += _KiriAdapter._mount(script, "/flow-accept.sh", readonly=True)
                args = ["/flow-accept.sh"]
        return [*cmd, "--entrypoint", program, "--", image, *args]


_BACKENDS = {"bwrap": _BwrapAdapter, "kiri": _KiriAdapter}


def _name(want, os_name):
    if want == "auto":
        return "kiri" if os_name == "nt" else "bwrap"
    return want


@functools.lru_cache(maxsize=16)
def _probe(want, os_name, exe_path, image=None):
    name = _name(want, os_name)
    try:
        return name if _BACKENDS[name].probe(exe_path) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def available() -> str | None:
    """Return a usable backend for the current environment."""
    want = os.environ.get("FLOW_SANDBOX", "auto").lower()
    name = _name(want, os.name)
    if name not in _BACKENDS or (name == "bwrap" and os.name == "nt"):
        return None
    exe = shutil.which(name)
    if not exe:
        return None
    if name == "kiri":
        return _probe(want, os.name, exe, os.environ.get("FLOW_KIRI_IMAGE"))
    return _probe(want, os.name, exe)


def backend_name() -> str | None:
    name = available()
    return name if name in _BACKENDS else None


_LIMIT_KEYS = ("cpu", "nproc", "as", "fsize")
_LIMIT_MAX = 2 ** 63 - 1  # the largest value a POSIX rlimit takes (RLIM_INFINITY)
_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}


def limits_argv(raw):
    """prlimit prefix for FLOW_SANDBOX_LIMITS, e.g. "cpu=60,as=2g,nproc=256,fsize=100m". Sizes take an optional k/m/g
    (binary) suffix and are passed to prlimit as bytes, since prlimit does not parse suffixes. Unknown keys, repeated
    keys, empty entries and values that are not positive integers raise ValueError: nothing here reaches a shell."""
    flags, seen = [], set()
    for item in raw.split(","):
        if any(ch.isspace() for ch in item):  # no whitespace anywhere: a stray space or newline would change the value
            raise ValueError(f"FLOW_SANDBOX_LIMITS: whitespace in entry {item!r} (write e.g. cpu=60,as=2g with no spaces)")
        key, sep, val = item.partition("=")
        if not sep or key not in _LIMIT_KEYS or key in seen:
            raise ValueError(f"FLOW_SANDBOX_LIMITS: bad entry {item.strip()!r} (keys: {', '.join(_LIMIT_KEYS)}, each once)")
        seen.add(key)
        if key in ("as", "fsize"):
            m = re.fullmatch(r"([0-9]+)([kmgKMG]?)", val)  # ASCII only: \d and isdigit() also match other scripts' digits
            if not m:
                raise ValueError(f"FLOW_SANDBOX_LIMITS: {key} needs a size such as 2g or 100m, got {val!r}")
            n = int(m.group(1)) * _SIZE_UNITS[m.group(2).lower()]
        else:
            if not re.fullmatch(r"[0-9]+", val):
                raise ValueError(f"FLOW_SANDBOX_LIMITS: {key} needs a whole number, got {val!r}")
            n = int(val)
        if not 0 < n <= _LIMIT_MAX:
            raise ValueError(f"FLOW_SANDBOX_LIMITS: {key} must be between 1 and {_LIMIT_MAX}, got {val!r}")
        flags.append(f"--{key}={n}")
    return ["prlimit", *flags, "--"]


def wrap(argv, workdir, claude: bool = True) -> list[str]:
    """Wrap a command with the selected backend and its credential policy. FLOW_SANDBOX_LIMITS, when set, puts prlimit in front."""
    name = backend_name()
    if name is None:
        raise RuntimeError("no usable sandbox backend")
    cmd = _BACKENDS[name].wrap(argv, workdir, claude=claude)
    raw = os.environ.get("FLOW_SANDBOX_LIMITS")
    if raw is None:  # unset: off; set but blank is an error, limits_argv rejects it
        return cmd
    prefix = limits_argv(raw)
    if shutil.which("prlimit") is None:
        raise RuntimeError("FLOW_SANDBOX_LIMITS is set but prlimit (util-linux) is not installed")
    return prefix + cmd


_warned = False


def warn_no_sandbox():
    """One warning per process: without a sandbox the only write check is escaping_paths, after the step has run."""
    global _warned
    if _warned:
        return
    _warned = True
    report = doctor()
    if _log_sink is not None:
        # same timestamp as engine.now(); the seam keeps sandbox engine-free (audit C3)
        _log_sink(json.dumps({"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                              "event": "sandbox", "level": "warning", "sandbox": None,
                              "reason": report["reason"], "message": report["message"]}))
