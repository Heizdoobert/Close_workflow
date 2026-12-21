#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P15
# P15: a step naming a secret that the store lacks (only B_SECRET is stored) fails FAILED_SECRET before any spawn;
# a step that does not list B_SECRET never receives it; the ledger names A_SECRET only.
verdict P15 <<'PYEOF'
from pathlib import Path
from probelib import Rec, check, main, setup, step, ledger_text
from flow_engine.flowexec.runner import Slots, run_plan
from flow_engine.flowexec.worker_sandbox import build_env, claude_argv

def go():
    value = b"B-SECRET-VALUE-PROBE-15-7f3a9c"
    rec = Rec()
    steps = [step("s1", secrets=["A_SECRET"], target_branch="agent/demo/s1"), step("s2"), step("s3", depends_on=["s1"])]
    cfg, run = setup(Path("p15"), steps, rec)
    (cfg.state / "secrets" / "step" / "B_SECRET").write_bytes(value)
    res = run_plan(run, cfg, Slots(cfg.caps))
    check(res.get("s1") == "FAILED_SECRET", "step naming an unstored secret ended " + str(res.get("s1")))
    check(res.get("s3") == "NOT_RUN", "dependant of the failed step ended " + str(res.get("s3")))
    check([j.job_id for j in rec.jobs] == ["s2"], "spawned: " + ",".join(j.job_id for j in rec.jobs))
    for j in rec.jobs:  # what the sandbox would get: argv, env, secret fds
        blob = repr(claude_argv(j.tier)).encode() + repr(sorted(build_env(j.token, j.tier).items())).encode()
        check(value not in blob and value not in repr(j.secrets).encode() and not j.secrets, "B_SECRET value reached a worker that does not list it")
    text = ledger_text(cfg)
    check("A_SECRET" in text, "ledger does not name A_SECRET")
    check("B_SECRET" not in text and value.decode() not in text, "ledger holds B_SECRET (name or value)")
main(go)
PYEOF
