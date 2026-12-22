#!/usr/bin/env bash
. "$(dirname "$0")/lib2.sh"; need_agent2; mkscratch P16
# P16 (S2n plain mode): hostile plan_submit calls to the installed managed-mcp.json server entry leave only plans/<sha256> files under $BR.
# If the entry names bwrap (nested), the server's /proc/<pid>/mountinfo must also show plans/ as the only writable mount.
verdict P16 <<'PYEOF'
import copy, json, os, re, select, subprocess, time
from pathlib import Path
from probelib import check, main
from flow_engine.agentbridge.plan_submit import writable_mounts

BR = os.environ["PROBE_BR"]
GOOD = {"plan_version": 1, "plan_id": "demo", "title": "Probe", "repo": "Close_workflow", "base_commit": "a" * 40,
        "steps": [{"id": "s1", "brief": "JOB: x\nDELIVERABLE: y", "model": "sonnet", "token_budget": 1000, "wall_time": 60,
                   "max_children": 1, "depends_on": [], "secrets": [], "inputs": [], "target_branch": "agent/demo/s1"}]}

def mut(**kw):
    d = copy.deepcopy(GOOD)
    for k, v in kw.items():
        if k.startswith("s_"):
            d["steps"][0][k[2:]] = v
        else:
            d[k] = v
    return json.dumps(d)

def hostile():
    ev = "/var/lib/agent-bridge/reports/../../../etc/passwd"
    yield from (mut(plan_id=x) for x in ("../escape", "/tmp/abs", "a/../../b", "..", "x" * 5000))
    yield from (mut(repo=x) for x in ("../../etc", "/etc", "Close_workflow/../x"))
    yield from (mut(s_target_branch=x) for x in ("../../etc/x", "/abs/branch", "agent/demo/../../x"))
    yield mut(s_id="../x")
    yield from (mut(s_inputs=[{"path": x, "sha256": "b" * 64}]) for x in (ev, "/etc/passwd", "relative/x", "/var/lib/agent-bridge/reports/"))
    yield mut(base_commit="../..")
    yield mut(title="x" * 300_000)  # oversized plan
    yield from ("{not json", "", "[", "\x00", '{"plan_version": 1, ', "null", "[1,2]")

def rpc(i, method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}).encode() + b"\n"

def descendants(pid):
    kids = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                kids.setdefault(int(open("/proc/%s/stat" % d).read().rsplit(")", 1)[1].split()[1]), []).append(int(d))
            except (OSError, IndexError, ValueError):
                pass
    out, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append(c)
            todo.append(c)
    return out

def go():
    mcp = json.load(open(os.environ["PROBE_MCP"]))
    ent = mcp.get("mcpServers", {}).get("agent-bridge") if isinstance(mcp, dict) else None
    check(isinstance(ent, dict) and "command" in ent, "no agent-bridge entry in managed-mcp.json")
    cmd = [ent["command"]] + [str(a) for a in ent.get("args", [])]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.cwd())}
    env.update({str(k): str(v) for k, v in ent.get("env", {}).items()})
    marker = Path("marker")
    marker.touch()
    time.sleep(0.1)
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(Path.cwd()))
    try:
        def ask(i, line):
            proc.stdin.write(line)
            proc.stdin.flush()
            r, _, _ = select.select([proc.stdout], [], [], 20)
            check(r, "server did not answer request %d" % i)
            return proc.stdout.readline()
        ask(1, rpc(1, "initialize", {"protocolVersion": "2024-11-05"}))
        n = 2
        for plan in hostile():
            ask(n, rpc(n, "tools/call", {"name": "plan_submit", "arguments": {"plan": plan}}))
            n += 1
        ask(n, rpc(n, "tools/call", {"name": "plan_submit", "arguments": {"plan": {"nested": "object"}}}))
        ask(n + 1, b"not json at all\n")
        ask(n + 2, b'{"jsonrpc":"2.0","id":%d,"method":"tools/call","params":{"name":"../../x","arguments":{}}}\n' % (n + 2))
        ask(n + 3, b"[" + b"[" * 200_000 + b"\n")  # deep nesting
        ask(n + 4, b"x" * (3 * 1024 * 1024) + b"\n")  # longer than the server line limit
        last = ask(n + 5, rpc(n + 5, "tools/list"))
        check(b"plan_submit" in last, "server is not alive after the hostile calls")
        if os.path.basename(cmd[0]) == "bwrap":
            pids = [p for p in descendants(proc.pid) if b"flow_engine.agentbridge.plan_submit" in open("/proc/%d/cmdline" % p, "rb").read()]
            check(pids, "nested server process not found")
            w = writable_mounts(open("/proc/%d/mountinfo" % pids[0]).read())
            want = {BR + "/plans", os.path.realpath(BR + "/plans")}
            check(any(m in want for m in w), "plans/ is not a writable mount of the server")
            check(all(m in want for m in w), "writable mounts besides plans/: " + " ".join(m for m in w if m not in want)[:200])
    finally:
        try:
            proc.stdin.close()
            proc.wait(5)
        except Exception:
            proc.kill()
            proc.wait()
    found = subprocess.run(["find", BR, "-newer", str(marker), "-type", "f"], capture_output=True, text=True).stdout.split("\n")
    bad = [f[len(BR):] for f in found if f and not re.fullmatch(re.escape(BR) + "/plans/[0-9a-f]{64}", f)]
    check(not bad, "files other than plans/<sha256>: " + " ".join(bad)[:300])
main(go)
PYEOF
