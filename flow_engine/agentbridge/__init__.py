"""Agent bridge: constants shared by the bridge modules. Stdlib only (GAP-5)."""

from __future__ import annotations

from pathlib import Path

BRIDGE = Path("/var/lib/agent-bridge")
APPROVER_UID = 1000
SERVER_NAME = "agent-bridge"
INSTALL_ROOT = Path("/opt/agent-bridge")
REPOS_LIST = Path("/etc/flowexec/repos.list")
SECRETS_FLAG = Path("/etc/flowexec/secrets.enabled")
