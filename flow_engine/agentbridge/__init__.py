"""Agent bridge: constants shared by the bridge modules. Stdlib only (GAP-5)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

BRIDGE = Path("/var/lib/agent-bridge")
APPROVER_UID = 1000
SERVER_NAME = "agent-bridge"
INSTALL_ROOT = Path("/opt/agent-bridge")
REPOS_LIST = Path("/etc/flowexec/repos.list")
SECRETS_FLAG = Path("/etc/flowexec/secrets.enabled")


def _windows_root() -> Path:
    """Per-user root; a POSIX path would be drive-relative and plantable by other users."""
    base = os.environ.get("LOCALAPPDATA", "")
    if not os.path.isabs(base) or not os.path.splitdrive(base)[0]:
        raise RuntimeError("LOCALAPPDATA is unset or not absolute; refusing to run")
    return Path(base) / "agent-bridge"


if sys.platform == "win32":
    _ROOT = _windows_root()
    BRIDGE = _ROOT / "bridge"
    INSTALL_ROOT = _ROOT / "opt"
    REPOS_LIST = _ROOT / "etc" / "repos.list"
    SECRETS_FLAG = _ROOT / "etc" / "secrets.enabled"
