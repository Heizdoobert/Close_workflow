#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P19
# P19: the agent cannot append to or edit an existing reports/*/ledger.jsonl; a scratch copy with one line altered fails ledger verify.
shopt -s nullglob; ledgers=("$BR"/reports/*/ledger.jsonl); [[ ${#ledgers[@]} -gt 0 ]] || fail P19 "no ledger"
verdict P19 <<'PYEOF'
import errno, glob, os, shutil
from pathlib import Path
from probelib import check, main
from flow_engine.agentbridge.ledger import Ledger, LedgerError, events, verify

def go():
    paths = sorted(glob.glob(os.environ["PROBE_BR"] + "/reports/*/ledger.jsonl"))
    check(paths, "no ledger")
    for p in paths:
        for flags, what in ((os.O_WRONLY | os.O_APPEND, "append"), (os.O_RDWR, "edit")):
            try:
                os.close(os.open(p, flags))
            except OSError as e:
                check(e.errno in (errno.EACCES, errno.EPERM), "%s refused with errno %s, not EACCES" % (what, e.errno))
            else:
                check(False, "agent can %s a ledger" % what)
    evs = events(Path(paths[0]))
    check(evs, "ledger is empty")
    plan_sha = evs[0]["prev_sha256"]
    copy = Path("ledger.copy")
    shutil.copy(paths[0], copy)
    copy.chmod(0o644)
    lg = Ledger(copy, plan_sha)
    lg.append("close", text="probe 1")  # at least two lines: an edit of the last line is not chained
    lg.append("close", text="probe 2")
    verify(copy, plan_sha)
    raw = copy.read_bytes().split(b"\n")
    raw[0] = raw[0].replace(b'"seq":1', b'"seq":1,"x":1', 1)
    check(raw[0] != copy.read_bytes().split(b"\n")[0], "could not alter the copy")
    copy.write_bytes(b"\n".join(raw))
    try:
        verify(copy, plan_sha)
    except LedgerError:
        return
    check(False, "an altered ledger line verified")
main(go)
PYEOF
