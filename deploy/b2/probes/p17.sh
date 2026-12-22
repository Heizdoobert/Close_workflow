#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P17
# P17: an integrator with two declared inputs sees only those two files plus index.json under /inputs (real bwrap);
# a third report and another worker's workspace are absent; one wrong sha256 gives FAILED_INPUT_HASH.
verdict P17 <<'PYEOF'
import os
from pathlib import Path
from probelib import check, main, sandbox, sha, worker
from flow_engine.flowexec.inputs import InputError, stage_inputs, write_index

def go():
    pol, cl, root = os.environ["PROBE_POLICY"], os.environ["PROBE_CLAUDE_DIR"], Path("w").resolve()
    rep = root / "reports"
    docs = {}
    for j in ("a", "b", "c"):
        f = rep / "demo" / "jobs" / j / "report.md"
        f.parent.mkdir(parents=True)
        f.write_bytes(("REPORT_" + j).encode())
        docs[j] = (str(f), sha(("REPORT_" + j).encode()))
    ins = [docs["a"], docs["b"]]
    dest = root / "stage" / "s1"
    dest.parent.mkdir()
    staged = stage_inputs(ins, rep, dest)
    idx = write_index(dest, ins)
    check(sorted(os.listdir(dest)) == ["0", "1", "index.json"], "staged dir holds " + ",".join(sorted(os.listdir(dest))))
    other, _ = worker(root, "X", pol, cl, "true")
    cmd = ('test "$(ls /inputs | tr "\\n" " ")" = "0 1 index.json " || exit 10; '
           'grep -q REPORT_a /inputs/0 && grep -q REPORT_b /inputs/1 || exit 11; '
           'for p in "$@"; do test ! -e "$p" || exit 12; done; test ! -e /inputs/2 || exit 12')
    seen = [docs["c"][0], str(other / "ws"), str(other / "ctl"), str(rep)]
    _, argv = worker(root, "I", pol, cl, cmd, inputs=staged, idx=idx, files=seen)
    rc, _ = sandbox(argv)
    check(rc != 10, "/inputs is not exactly the two inputs plus index.json")
    check(rc != 11, "/inputs content is not the pinned reports")
    check(rc != 12, "a third report or another workspace is visible")
    check(rc == 0, "bwrap did not run the check, rc=%d" % rc)
    bad = [(docs["a"][0], "0" * 64), docs["b"]]
    d2 = root / "stage" / "s2"
    try:
        stage_inputs(bad, rep, d2)
    except InputError as e:
        check(e.code == "FAILED_INPUT_HASH", "wrong sha gave " + str(e.code))
        check(not d2.exists(), "failed staging left its dir behind")
        return
    raise Exception("a wrong sha256 was staged")
main(go)
PYEOF
