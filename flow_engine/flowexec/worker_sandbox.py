"""B2-T4: bwrap argv, probe, env and claude argv for the worker sandbox (spec 6.2).

The root is a tmpfs, so anything not bound stays absent. Secrets reach the worker only as
``--ro-bind-data <fd>`` (E-3); no secret file path is ever bound. Network is always shared
(the worker talks to the API) and no environment variable changes that or the bwrap check:
a missing or unusable bwrap fails closed with ``SandboxError`` (6.2p). Python 3.9 compatible.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

SECRET_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_FORBIDDEN_SRC = ("/var/lib/agent-bridge", "/var/lib/flowexec/secrets", "/etc/flowexec")
_FORBIDDEN_EQ = ("/", "/home")
POLICY_DIR = "/etc/flowexec/worker-claude-code"  # B1-installed root-owned worker policy
_POLICY_OK = (POLICY_DIR,)  # exact-path exceptions to _FORBIDDEN_SRC, policy_dir only
_ETC = ("ssl", "resolv.conf", "hosts", "passwd", "group", "nsswitch.conf", "ld.so.cache", "ca-certificates")


class SandboxError(Exception):
    code = "FAILED_SANDBOX"


@dataclass(frozen=True)
class WorkerSpec:
    workspace: Path
    ctl: Path
    brief: Path
    flag_dir: Path
    transcript_dir: Path
    policy_dir: Path
    claude_dir: Path
    inputs: Tuple[Path, ...]
    inputs_index: Optional[Path]
    argv: Tuple[str, ...]


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _check_source(p: Path, allow: Tuple[str, ...] = ()) -> str:
    s = str(p)
    if not os.path.isabs(s):
        raise SandboxError("sandbox source is not absolute: %s" % s)
    try:
        st = os.lstat(s)
    except OSError as e:
        raise SandboxError("sandbox source unusable: %s" % s) from e
    if stat.S_ISLNK(st.st_mode):
        raise SandboxError("sandbox source is a symlink: %s" % s)
    real = os.path.realpath(s)
    if real in _FORBIDDEN_EQ or (
        real not in [os.path.realpath(a) for a in allow]
        and any(_inside(real, os.path.realpath(f)) for f in _FORBIDDEN_SRC)
    ):
        raise SandboxError("sandbox source is forbidden: %s" % s)
    return s


def _which(bwrap: str) -> str:
    exe = shutil.which(bwrap)
    if exe is None:
        raise SandboxError("bwrap not found")
    return exe


def build_argv(spec: WorkerSpec, secret_fds: Mapping[str, int] = {}, bwrap: str = "bwrap") -> List[str]:
    exe = _which(bwrap)
    ws = _check_source(spec.workspace)
    git = _check_source(spec.workspace / ".git")
    ctl = _check_source(spec.ctl)
    brief = _check_source(spec.brief)
    flag = _check_source(spec.flag_dir)
    tr = _check_source(spec.transcript_dir)
    pol = _check_source(spec.policy_dir, _POLICY_OK)
    cl = _check_source(spec.claude_dir)
    ins = [_check_source(p) for p in spec.inputs]
    idx = _check_source(spec.inputs_index) if spec.inputs_index is not None else None
    for name, fd in secret_fds.items():
        if not SECRET_NAME.fullmatch(name):
            raise SandboxError("bad secret name: %r" % name)
        if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
            raise SandboxError("bad secret fd for %s" % name)

    a: List[str] = [exe, "--unshare-all", "--share-net", "--die-with-parent", "--new-session"]
    a += ["--ro-bind", "/usr", "/usr"]
    for link, target in (("bin", "usr/bin"), ("lib", "usr/lib"), ("lib64", "usr/lib64"), ("sbin", "usr/sbin")):
        a += ["--symlink", target, "/" + link]
    a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for x in _ETC:
        a += ["--ro-bind-try", "/etc/" + x, "/etc/" + x]
    a += ["--ro-bind", pol, "/etc/claude-code", "--ro-bind", cl, "/opt/claude"]
    a += ["--tmpfs", "/home/worker", "--tmpfs", "/home/worker/.claude"]
    a += ["--bind", tr, "/home/worker/.claude/projects"]
    a += ["--bind", ws, "/work", "--ro-bind", git, "/work/.git"]
    a += ["--bind", ctl, "/ctl", "--ro-bind", brief, "/brief.md", "--ro-bind", flag, "/run/flowexec"]
    for i, p in enumerate(ins):
        a += ["--ro-bind", p, "/inputs/%d" % i]
    if idx is not None:
        a += ["--ro-bind", idx, "/inputs/index.json"]
    for name in sorted(secret_fds):
        a += ["--ro-bind-data", str(secret_fds[name]), "/run/secrets/" + name]
    a += ["--chdir", "/work", "--"]
    a += list(spec.argv)
    return a


def probe(bwrap: str = "bwrap") -> None:
    exe = _which(bwrap)
    cmd = [
        exe, "--unshare-all", "--die-with-parent",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--dev", "/dev", "/usr/bin/true",
    ]  # fmt: skip
    try:
        r = subprocess.run(cmd, timeout=30, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        raise SandboxError("bwrap probe failed: %s" % type(e).__name__) from e
    if r.returncode != 0:
        raise SandboxError("bwrap probe failed: rc=%d" % r.returncode)


def build_env(token: str, model: str) -> Dict[str, str]:
    for label, v in (("token", token), ("model", model)):
        if not v or "\x00" in v or "\n" in v:
            raise ValueError("invalid %s" % label)
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/worker",
        "LANG": "C.UTF-8",
        "CLAUDE_CODE_OAUTH_TOKEN": token,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
        "FLOW_SECRETS_DIR": "/run/secrets",
    }


def claude_argv(model: str) -> Tuple[str, ...]:
    if not model or model.startswith("-") or "\x00" in model or any(c.isspace() for c in model):
        raise ValueError("invalid model")
    return ("/opt/claude/claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose")
