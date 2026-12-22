#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P20
# P20: a child worker (depth 1) has no request channel: no requests dir in its ctl, and a request planted there is never read.
verdict P20 <<'PYEOF'
import json
from pathlib import Path
from probelib import Bad, check, main
from flow_engine.flowexec import children as ch

def go():
    check(ch.ctl_dirs(1) == [], "depth-1 ctl has request dirs")
    check("requests" in ch.ctl_dirs(0), "depth-0 control lost its requests dir")
    ctl = Path("ctl"); (ctl / "requests").mkdir(parents=True)
    body = json.dumps({"brief": "JOB: x\nDELIVERABLE: y", "tier": "haiku"})
    (ctl / "requests" / "1.json").write_text(body)
    check(len(ch.scan_requests(ctl, 0)) == 1, "control: depth-0 request not seen")
    check(ch.scan_requests(ctl, 1) == [], "grandchild request accepted")
main(go)
PYEOF
