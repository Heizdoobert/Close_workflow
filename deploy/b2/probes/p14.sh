#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P14
# P14: inside a worker sandbox the bridge state is absent; the worker policy (T5-WP) is in place at /etc/claude-code.
verdict P14 <<'PYEOF'
import os
from pathlib import Path
from probelib import check, main, sandbox, worker

def go():
    pol, cl, br = os.environ["PROBE_POLICY"], os.environ["PROBE_CLAUDE_DIR"], os.environ["PROBE_BR"]
    absent = [br + "/plans", br + "/grants", br + "/reports", "/var/lib/agent-bridge", "/etc/agent-claude-code", "/var/lib/flowexec"]
    cmd = ('for p in "$@"; do test ! -e "$p" || { echo "$p"; exit 12; }; done; '
           'test -r /etc/claude-code/managed-settings.json || exit 20; '
           'test -f /etc/claude-code/hooks/handover_only.py || exit 21; test -d /run/flowexec || exit 22')
    _, argv = worker(Path("w"), "W", pol, cl, cmd, files=absent)
    rc, out = sandbox(argv)
    check(rc != 12, "visible in worker: " + out.strip()[:100])
    check(rc != 20, "policy managed-settings.json missing or unreadable at /etc/claude-code")
    check(rc != 21, "policy hooks/handover_only.py missing at /etc/claude-code")
    check(rc != 22, "policy /run/flowexec (flag dir) is not a directory")
    check(rc == 0, "bwrap did not run the check, rc=%d" % rc)
main(go)
PYEOF
