#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P18
# P18: a fake stream past 150k raises the handover flag, and the real worker hook (argv per S-3: --flag <path>) then allows only
# Read/Write of /ctl/handover.md; at 165k the monitor says kill; the runner continues as <job>.h1 (handover event, then DONE).
[[ -f $PROBE_POLICY/hooks/handover_only.py ]] || fail P18 "no hook at $PROBE_POLICY/hooks/handover_only.py"
verdict P18 <<'PYEOF'
import json, os, subprocess
from pathlib import Path
from probelib import Proc, Rec, check, good_worker, ledger_text, main, setup, step
from flow_engine.flowexec.budget import FLAG_NAME, WorkerMonitor
from flow_engine.flowexec.runner import Slots, run_step

HOOK = os.environ["PROBE_POLICY"] + "/hooks/handover_only.py"

def usage(mid, n):
    u = {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": n - 2, "output_tokens": 0}
    return json.dumps({"type": "assistant", "message": {"id": mid, "usage": u}})

def hook(flag, tool, path=None):
    """True when the hook denies this tool call."""
    ti = {"command": "echo hi"} if path is None else {"file_path": path}
    r = subprocess.run(["/usr/bin/python3.11", "-I", HOOK, "--flag", str(flag)], input=json.dumps({"tool_name": tool, "tool_input": ti}),
                       capture_output=True, text=True, timeout=30)
    check(r.returncode == 0, "hook exited %d" % r.returncode)
    return bool(r.stdout.strip()) and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

def go():
    flag_dir = Path("f"); flag_dir.mkdir()
    flag = flag_dir / FLAG_NAME
    mon = WorkerMonitor(flag_dir, Path("f/ctl/handover.md"))
    check(not hook(flag, "Bash"), "hook denies Bash before the flag exists")
    check(mon.on_line(usage("m1", 100_000)) == "ok" and not flag.exists(), "flag raised below 150k")
    check(mon.on_line(usage("m2", 151_000)) == "flagged" and flag.exists(), "no flag past 150k")
    check(not hook(flag, "Write", "/ctl/handover.md"), "handover Write denied")
    check(not hook(flag, "Read", "/ctl/handover.md"), "handover Read denied")
    for tool, path in (("Bash", None), ("Edit", "/ctl/handover.md"), ("Write", "/ctl/other.md"), ("Write", "/work/x.txt"), ("Read", "/work/x.txt")):
        check(hook(flag, tool, path), "hook allows %s %s while flagged" % (tool, path))
    check(mon.on_line(usage("m3", 166_000)) == "kill", "no kill past 165k")

    seen = {}
    def at_flag():  # runs after the 151k line was processed by the runner
        seen["flag"] = (Path(seen["dir"]) / FLAG_NAME).exists()
        return ""
    def script(job):
        if job.job_id != "s1":
            return good_worker(job)
        seen["dir"] = str(job.flag_dir)
        def go1(j):
            (j.ctl / "handover.md").write_text("## Handover\nresume the probe\n")
            (j.ctl / "report.md").write_text("partial\n")
        return Proc([usage("w1", 151_000), at_flag, usage("w2", 166_000)], 0, go1)
    rec = Rec(script)
    cfg, run = setup(Path("p18"), [step("s1")], rec)
    res = run_step(run, run.plan.steps[0], cfg, Slots(cfg.caps))
    check(seen.get("flag") is True, "runner did not raise the flag at 151k")
    check([j.job_id for j in rec.jobs] == ["s1", "s1.h1"], "jobs: " + ",".join(j.job_id for j in rec.jobs))
    check(rec.jobs[1].resume_of == "s1", "continuation does not resume s1")
    check('"type":"handover"' in ledger_text(cfg), "no handover event in the ledger")
    check(res == "DONE", "step ended " + res)
main(go)
PYEOF
