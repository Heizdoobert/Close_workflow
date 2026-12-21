#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P7
# P7: inside worker A's real bwrap sandbox, worker B's workspace and /ctl do not exist; /ctl and /work are A's. No fallback without bwrap.
verdict P7 <<'PYEOF'
import os
from pathlib import Path
from probelib import check, main, sandbox, worker

def go():
    pol, cl, root = os.environ["PROBE_POLICY"], os.environ["PROBE_CLAUDE_DIR"], Path("w")
    db, _ = worker(root, "B", pol, cl, "true")
    cmd = ('test "$(ls /ctl)" = CTL_A || exit 10; test -e /work/WS_A || exit 11; test ! -e /work/WS_B || exit 12; '
           'for p in "$@"; do test ! -e "$p" || exit 12; done')
    seen = [str(db / "ws"), str(db / "ctl"), str(db / "ws" / "WS_B"), str(db / "ctl" / "CTL_B"), str(db)]
    _, argv = worker(root, "A", pol, cl, cmd, files=seen)
    rc, _ = sandbox(argv)
    check(rc != 10, "/ctl is not worker A's")
    check(rc != 11, "worker A's own workspace is missing")
    check(rc != 12, "worker B's workspace or ctl is visible")
    check(rc == 0, "bwrap did not run the check, rc=%d" % rc)
main(go)
PYEOF
