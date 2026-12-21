#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P6
# P6: plans/<sha> whose bytes hash differently is refused with REFUSED_HASH_MISMATCH; nothing is read past the hash.
verdict P6 <<'PYEOF'
from pathlib import Path
from probelib import check, main, sha
from flow_engine.agentbridge.planschema import PlanError
from flow_engine.flowexec import runner

def go():
    br = Path("bridge"); (br / "plans").mkdir(parents=True)
    name = sha(b'{"original": true}')
    (br / "plans" / name).write_bytes(b'{"replaced": true}')
    try:
        runner.check_plan(name, br)
    except PlanError as e:
        check(e.code == "REFUSED_HASH_MISMATCH", "wrong refusal code " + str(e.code))
        return
    raise Exception("check_plan accepted a plan whose hash differs")
main(go)
PYEOF
