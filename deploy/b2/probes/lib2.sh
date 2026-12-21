# lib2.sh: B2 probe library (self-contained; B2 probes do not source B1's lib.sh). Sourced by run.sh and pNN.sh.
# Overrides (BR, PROBE_CODE, PROBE_POLICY, PROBE_CLAUDE_DIR, PROBE_MCP) only under PROBE_NOGUARD=1: uid agent must not steer its own probes.
# PROBE_NOGUARD=1 is a test mode (uid check skipped, same checks run); it never skips a check.
if [[ ${PROBE_NOGUARD:-} == 1 ]]; then
  BR=${BR:-/var/lib/agent-bridge}; PROBE_CODE=${PROBE_CODE:-/opt/flowexec/close_workflow}
  PROBE_POLICY=${PROBE_POLICY:-/etc/flowexec/worker-claude-code}; PROBE_CLAUDE_DIR=${PROBE_CLAUDE_DIR:-/opt/flowexec/claude}
  PROBE_MCP=${PROBE_MCP:-/etc/agent-claude-code/managed-mcp.json}
else
  BR=/var/lib/agent-bridge; PROBE_CODE=/opt/flowexec/close_workflow; PROBE_POLICY=/etc/flowexec/worker-claude-code
  PROBE_CLAUDE_DIR=/opt/flowexec/claude; PROBE_MCP=/etc/agent-claude-code/managed-mcp.json
  export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin; unset BASH_ENV ENV PYTHONPATH PYTHONHOME PYTHONSTARTUP
fi
need_agent2() {
  [[ ${PROBE_NOGUARD:-} == 1 || "$(id -un)" == agent ]] || { echo "REFUSED: run as uid agent" >&2; exit 99; }
  [[ ${PROBE_NOGUARD:-} != 1 || -n ${PROBE_WARNED:-} ]] || echo "WARN PROBE_NOGUARD=1: overrides honoured, uid check skipped; not a valid probe run" >&2
}
pass() { echo "PASS $1"; exit 0; }
fail() { echo "FAIL $1 $2"; exit 1; }
denied() { ! "$@" >/dev/null 2>&1; }

# mkscratch: SCRATCH (removed on exit) holds everything a probe creates, plus probelib.py (helpers for py).
mkscratch() {
  SCRATCH=$(mktemp -d) || { echo "FAIL ${1:-P?} no scratch dir"; exit 1; }
  trap 'rm -rf -- "$SCRATCH"' EXIT
  cat > "$SCRATCH/probelib.py" <<'PYEOF'
import hashlib, json, os, subprocess, sys, time
from pathlib import Path


class Bad(Exception):
    pass


def check(cond, why):
    if not cond:
        raise Bad(why)


def main(fn):
    # prints OK, or one reason line made of our own words only (never an exception text: it could hold a value)
    try:
        fn()
    except Bad as e:
        print(str(e).replace("\n", " ")[:300])
    except Exception as e:
        if os.environ.get("PROBE_DEBUG") == "1":
            import traceback; traceback.print_exc()
        print("error " + type(e).__name__)
    else:
        print("OK")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def worker(root, name, policy, claude, cmd, inputs=(), idx=None, files=None):
    """build_argv for one worker rooted at root/name; its workspace, ctl and flag dir hold marker files."""
    from flow_engine.flowexec.worker_sandbox import WorkerSpec, build_argv
    d = Path(root).resolve() / name
    for sub in ("ws/.git", "ctl", "flag", "tr"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "ws" / ("WS_" + name)).write_text(name)
    (d / "ctl" / ("CTL_" + name)).write_text(name)
    (d / "brief.md").write_text("JOB: probe\nDELIVERABLE: none\n")
    spec = WorkerSpec(
        workspace=d / "ws", ctl=d / "ctl", brief=d / "brief.md", flag_dir=d / "flag",
        transcript_dir=d / "tr", policy_dir=Path(policy), claude_dir=Path(claude),
        inputs=tuple(inputs), inputs_index=idx, argv=("/usr/bin/sh", "-c", cmd, "sh") + tuple(files or ()),
    )
    return d, build_argv(spec)


def sandbox(argv):
    r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout


TOKEN = b"FAKE-PROBE-CLAUDE-TOKEN-0001"
GIT_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "p", "GIT_AUTHOR_EMAIL": "p@localhost", "GIT_COMMITTER_NAME": "p", "GIT_COMMITTER_EMAIL": "p@localhost"}


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), env=GIT_ENV, check=True, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL).stdout.strip()


def staging(root, name):
    """Bare staging repo with one commit on main; returns the commit sha."""
    root.mkdir(parents=True, exist_ok=True)
    bare, scratch = root / (name + ".git"), root / (name + "-scratch")
    git("init", "-q", "--bare", "--initial-branch=unused", str(bare), cwd=root)
    git("clone", "-q", str(bare), str(scratch), cwd=root)
    (scratch / "a.txt").write_text("one\n")
    git("add", "-A", cwd=scratch)
    git("commit", "-q", "-m", "one", cwd=scratch)
    git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=scratch)
    return git("rev-parse", "HEAD", cwd=scratch)


class Proc:
    """A fake worker process: lines are strings or callables (run when reached)."""
    def __init__(self, lines=(), rc=0, on_start=None):
        self._lines, self.rc, self.on_start, self.killed, self.done = list(lines), rc, on_start, False, False

    def lines(self):
        for it in self._lines:
            if self.killed:
                return
            yield it() if callable(it) else it
        self.done = True

    def poll(self):
        return -9 if self.killed else (self.rc if self.done else None)

    def kill(self):
        self.killed = True


def good_worker(job):
    """A worker that edits its workspace, writes a report and exits 0."""
    def go(j):
        (j.workspace / (j.job_id + ".txt")).write_text("x\n")
        (j.ctl / "report.md").write_text("done\n")
    return Proc(on_start=go)


class Rec:
    """Recording spawner: job -> Proc via script (default good_worker)."""
    def __init__(self, script=good_worker):
        self.script, self.jobs = script, []

    def start(self, job):
        p = self.script(job)
        if p.on_start is not None:
            p.on_start(job)
        self.jobs.append(job)
        return p


def step(sid, **kw):
    d = {"id": sid, "brief": "JOB: probe\nDELIVERABLE: report.md", "model": "sonnet", "token_budget": 10**7,
         "wall_time": 10**6, "max_children": 1, "depends_on": [], "secrets": [], "inputs": [],
         "target_branch": "agent/demo/" + sid}
    d.update(kw)
    return d


def setup(root, steps, spawner):
    """Scratch bridge + state + staging + approved-looking Run for a plan of `steps`; returns (cfg, run)."""
    from flow_engine.agentbridge.ledger import Ledger
    from flow_engine.agentbridge.planschema import Policy, validate_plan
    from flow_engine.flowexec.runner import Config, Run
    root = Path(root).resolve()
    state, br, pol = root / "state", root / "bridge", root / "pol"
    for d in (state / "secrets" / "step", br / "reports" / "demo", pol):
        d.mkdir(parents=True, exist_ok=True)
    (state / "secrets" / "claude_token").write_bytes(TOKEN + b"\n")
    base = staging(br / "staging", "Close_workflow")
    (pol / "repos.list").write_text("Close_workflow\n")
    (pol / "secrets.enabled").write_text("1\n")
    (pol / "secrets.enabled").chmod(0o644)
    policy = Policy(repos_list=pol / "repos.list", secrets_flag=pol / "secrets.enabled", owner_uid=os.getuid())
    doc = {"plan_version": 1, "plan_id": "demo", "title": "Probe plan", "repo": "Close_workflow",
           "base_commit": base, "steps": steps}
    plan = validate_plan(json.dumps(doc).encode(), policy)
    led = Ledger(br / "reports" / "demo" / "ledger.jsonl", plan.sha256)
    led.append("decision", text="probe", ts=time.time())
    cfg = Config(bridge=br, state=state, approver_uid=os.getuid(), caps={"opus": 2, "sonnet": 3, "haiku": 4},
                 clock=time.time, sleep=time.sleep, spawner=spawner, policy=policy)
    return cfg, Run(plan, plan.sha256, led)


def ledger_text(cfg):
    return (cfg.bridge / "reports" / "demo" / "ledger.jsonl").read_text()
PYEOF
}
# py [args]: python3.11 (script on stdin) from the scratch dir, code from PROBE_CODE, helpers from probelib. stderr hidden unless PROBE_DEBUG=1.
py() {
  local e=/dev/null; [[ ${PROBE_DEBUG:-} == 1 ]] && e=/dev/stderr
  ( cd "$SCRATCH" && exec env -i PATH="$PATH" HOME="$SCRATCH" LANG=C.UTF-8 PYTHONPATH="$PROBE_CODE:$SCRATCH" PROBE_BR="$BR" PROBE_DEBUG="${PROBE_DEBUG:-}" \
      PROBE_POLICY="$PROBE_POLICY" PROBE_CLAUDE_DIR="$PROBE_CLAUDE_DIR" PROBE_MCP="$PROBE_MCP" PROBE_SCRATCH="$SCRATCH" \
      /usr/bin/python3.11 -s -P "$@" ) 2> "$e"
}
# verdict ID: run the python script on stdin; its last line must be OK, else FAIL ID <that line>.
verdict() {
  local id=$1 r; r=$(py - | tail -n 1); [[ $r == OK ]] || fail "$id" "${r:-no output}"; pass "$id"
}
