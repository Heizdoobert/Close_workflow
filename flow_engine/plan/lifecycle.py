"""Plan lifecycle: drafting, approval, retry, reject, clean, listing, validation, rendering."""

import datetime
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

from flow_engine import agents, bridge, claims, cost, engine, human, interview, method
from flow_engine.cost import TokenCounter
from flow_engine.secrets import redact, redact_obj

ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
IDENT = ["-c", "user.name=flow-engine", "-c", "user.email=flow@localhost"]
JUNK = [":(glob)**/__pycache__/**", ":(glob)**/*.pyc", ":(glob).pytest_cache/**"]
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
WIN_BAD_CHARS = re.compile(r'[<>:"|?*]')
ACCEPT_TAIL_BYTES = 64 * 1024
WHERE_LIMIT = 1500

PLAN_PROMPT = """You are the planning agent of an automated engineering system. Explore the repository read-only, then reply with ONLY one JSON object, no prose, no code fences:
{{{shape},"steps":[{{"id":"s1","title":"short imperative","reason":"why this step is needed for the goal","deps":[],"files":["relative/paths/this/step/creates/or/edits"],"acceptance":"ONE shell command that exits 0 only if this step is really done (e.g. python3 -m pytest -q tests/test_x.py; always `python3 -m pytest`, never a bare `pytest`), run from the repo root","prompt":"self-contained instructions for the engineer doing this step"}}]}}
Rules: at most {max} steps. Steps that do not depend on each other run in parallel in separate git worktrees, so give them disjoint files. "deps" lists step ids that must finish first. The acceptance command must verify behaviour, not just that a file exists. Stay inside the repo. Every step is done by a cheap hands-on model (searching, reading, writing code and tests, wiring files together); you, the planner, do all the thinking. So each "prompt" must spell out every file, signature, algorithm step and edge case, as many small mechanical operations, never a design choice left open.
{rules}
{ctx}Goal: {goal}"""

STEP_PROMPT = """You are a sub-agent doing ONE step of a larger plan, inside an isolated git worktree (your current directory). Do only this step.
Overall goal: {goal}
{analysis}
Your step [{id}] {title}
Why: {reason}
Files you are expected to touch: {files}
Instructions: {prompt}
Do not rename, move or delete a path, or remove a public function/class other code uses, unless it is in your files list (check callers with Grep first).
Finish the work: no stubs (a function that only passes), no TODO or debug leftovers, no swallowed exceptions, no eval or shell injection or SQL built from strings.
{deps}Acceptance check (it will be run for you afterwards): {acceptance}
When finished, verify your own work, then reply in 2-4 sentences: what you changed and what the check showed. Do not commit. Do not touch anything outside this directory.
End your reply with one line that is exactly 'CLAIM: PASS' if the acceptance check passes in this directory now, or 'CLAIM: FAIL' if it does not."""

EARLIER = "Earlier attempts at this step (do not repeat what failed):"
REFLECT = "First, open your reply with one line 'REFLECTION: <what failed>, <why>, <what I change>'. Then make the fix."
SAME_TWICE = "The same failure happened twice: change your approach, do not repeat the last edit."


class PlanError(Exception):
    pass


def plans_dir():
    return engine.ROOT / "plans"


def repo():
    """The project a plan targets: $FLOW_WORKDIR, else the git repo of the caller's cwd (never silently FLOW_SKILL itself)."""
    if os.environ.get("FLOW_WORKDIR"):
        return os.environ["FLOW_WORKDIR"]
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    except OSError:
        top = ""
    if not top:
        raise PlanError("run inside the project's git repo (or set FLOW_WORKDIR)")
    return top


def _mode_lost(path):
    """True when the filesystem under `path` shows every file as executable (NTFS/FAT/exFAT through FUSE): git then sees a mode change in every worktree file."""
    import tempfile
    path.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path) as f:
        os.chmod(f.name, 0o644)
        return bool(os.stat(f.name).st_mode & 0o111)


def _nomode():
    """Worktrees live under plans/, which can be on another filesystem than the repo. If that one cannot keep file modes, every checked-out file reads as `old mode 100644 new mode 100755`: the plan
    worktree turns dirty, `git merge` refuses and every step fails. Real run: repo on ext4, FLOW_SKILL on NTFS. The env var reaches every git call here, the gates and the agents. Cost: a mode change
    (chmod +x) made by a step is not committed on such a filesystem, which could not keep it anyway."""
    n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    pkg = sys.modules.get("flow_engine.plan")
    mode_lost = getattr(pkg, "_mode_lost", None) or _mode_lost  # a patched plan._mode_lost must still be seen after the split
    if any(os.environ.get(f"GIT_CONFIG_KEY_{i}") == "core.fileMode" for i in range(n)) or not mode_lost(plans_dir()):
        return
    os.environ.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "core.fileMode", f"GIT_CONFIG_VALUE_{n}": "false"})


def git(cwd, *a, check=True):
    pkg = sys.modules.get("flow_engine.plan")
    fn = getattr(pkg, "git", None) if pkg else None
    if fn is not None and fn is not git:
        return fn(cwd, *a, check=check)
    p = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and p.returncode:
        raise PlanError(f"git {' '.join(a[:3])}: {(p.stderr or p.stdout).strip()[:300]}")
    return p


def _atomic(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def extract_json(text):
    t = re.sub(r"^```[\w-]*\n|\n```\s*$", "", text.strip())
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise PlanError("reply contains no JSON object")
    try:
        return json.loads(t[i:j + 1], strict=False)  # strict=False: models put raw newlines/tabs inside strings
    except ValueError as e:
        raise PlanError(f"invalid JSON: {e}")


def unsafe_path_reason(f):
    """Why a step file path is unsafe, or None. Checks escape (absolute, '..') and Windows-unsafe names, since a plan made on Linux may be merged on Windows."""
    if not f.strip():
        return "empty path"
    if Path(f).is_absolute() or f.startswith(("/", "\\")):
        return "absolute path"
    parts = [p for p in re.split(r"[\\/]+", f) if p not in ("", ".")]
    if ".." in parts:
        return "escapes the worktree"
    for p in parts:
        if WIN_BAD_CHARS.search(p):
            return f"Windows-invalid character in {p!r}"
        if p.endswith((".", " ")):
            return f"Windows-invalid name {p!r} (ends with dot or space)"
        if p.split(".", 1)[0].upper() in WIN_RESERVED:
            return f"Windows reserved device name {p!r}"
    return None


def escaping_paths(wt, rels):
    """Paths whose real location (symlinks followed) is outside the worktree wt."""
    root = os.path.realpath(wt)
    bad = []
    for r in rels:
        real = os.path.realpath(os.path.join(wt, r))
        if real != root and not real.startswith(root + os.sep):
            bad.append(r)
    return bad


TRIVIAL_SEGMENT = re.compile(r"(true|:|exit(\s+\d+)?|(echo|printf)(\s.*)?)")
SWALLOWS = re.compile(r"(true|:|exit\s+0|(echo|printf)(\s.*)?)")


def trivial_acceptance_reason(cmd):
    """Why an acceptance command proves nothing ('' when it can really fail): empty, or every segment is true, :, exit N, echo or printf."""
    segments = [s.strip() for s in re.split(r"&&|\|\||;|\|", cmd or "")]
    segments = [s for s in segments if s]
    if not segments:
        return "empty acceptance command"
    if all(TRIVIAL_SEGMENT.fullmatch(s) for s in segments):
        return f"trivial acceptance command {cmd.strip()!r} proves nothing"
    parts = [p.strip() for p in re.split(r"(&&|\|\||;|\|)", cmd)]
    ops = [(parts[i - 1], parts[i]) for i in range(2, len(parts), 2) if parts[i]]
    if any(op == "||" and SWALLOWS.fullmatch(seg) for op, seg in ops) or (ops and ops[-1][0] == ";" and SWALLOWS.fullmatch(ops[-1][1])):
        return f"acceptance command {cmd.strip()!r} ends in a step that always succeeds, so it cannot fail"
    return ""


def validate(plan, max_steps=None):
    """Normalise and check a plan: ids, required text, safe relative paths, existing deps, no cycles, real acceptance."""
    max_steps = max_steps or int(os.environ.get("FLOW_MAX_STEPS", "8"))
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not 1 <= len(steps) <= max_steps:
        raise PlanError(f"plan needs 1..{max_steps} steps")
    ids = []
    for s in steps:
        if not isinstance(s, dict):
            raise PlanError("step is not an object")
        sid = str(s.get("id", ""))
        if not sid.strip() or not ID.match(sid) or sid in ids:
            raise PlanError(f"bad or duplicate step id {sid!r}")
        ids.append(sid)
        s["id"] = sid
        for k in ("title", "reason", "prompt"):
            if not isinstance(s.get(k), str) or not s[k].strip():
                raise PlanError(f"step {sid}: missing {k}")
        for k in ("deps", "files"):
            if not isinstance(s.get(k) or [], list):
                raise PlanError(f"step {sid}: {k} must be a list")
        if not all(isinstance(f, str) for f in s.get("files") or []):
            raise PlanError(f"step {sid}: files must be paths (strings)")
        s["deps"] = [str(d) for d in (s.get("deps") or [])]
        s["files"] = list(s.get("files") or [])
        for f in s["files"]:
            why = unsafe_path_reason(f)
            if why:
                raise PlanError(f"step {sid}: unsafe path {f!r} ({why})")
        s["kind"] = "general" if s.get("kind") == "general" else "code"
        s["acceptance"] = str(s.get("acceptance") or "").strip()
        why = trivial_acceptance_reason(s["acceptance"])
        if why:
            raise PlanError(f"step {sid}: {why}")
    for s in steps:
        for d in s["deps"]:
            if d not in ids or d == s["id"]:
                raise PlanError(f"step {s['id']}: bad dependency {d!r}")
    left, done = {s["id"]: set(s["deps"]) for s in steps}, set()
    while left:
        ready = [i for i, d in left.items() if d <= done]
        if not ready:
            raise PlanError("dependency cycle")
        for i in ready:
            done.add(i)
            del left[i]
    return plan


def render_md(pid, plan, state):
    out = [f"# Plan {pid}", f"Goal: {plan['goal']}", f"Status: {state['status']}  | base {plan['base'][:8]}  | model: {state.get('parent_model') or 'default'}", ""]
    out += interview.md(plan.get("brief")) + method.md(plan.get("analysis"))
    if state.get("dirty_files"):
        out += ["WARNING: the repo has uncommitted changes. Steps start from the base commit, so these are NOT part of the plan:"]
        out += [f"  {line}" for line in state["dirty_files"]] + [""]
    for s in plan["steps"]:
        out += [f"## [{s['id']}] {s['title']}", f"- why: {s['reason']}", f"- deps: {', '.join(s['deps']) or '-'}",
                f"- files: {', '.join(s['files']) or '-'}", f"- kind: {s.get('kind', 'code')}", f"- acceptance: `{s['acceptance'] or 'none'}`", ""]
    out.append(f"Approve: flow-task approve {pid}   (edit plans/{pid}/plan.json first if you want changes)")
    return "\n".join(out)


def load(pid):
    d = plans_dir() / pid
    if not (d / "state.json").is_file():
        raise PlanError(f"no such plan {pid}")
    return d, json.loads((d / "plan.json").read_text(encoding="utf-8")), json.loads((d / "state.json").read_text(encoding="utf-8"))


def _mirror(pid, **kv):
    try:
        r = engine.redis()
        r.call("HSET", f"plan:{pid}", *[x for k, v in kv.items() for x in (k, v)])
        r.call("EXPIRE", f"plan:{pid}", engine.TTL)
    except Exception as e:
        engine.log(json.dumps({"ts": engine.now(), "event": "plan_mirror_failed", "plan": pid, "error": f"{type(e).__name__}: {e}"[:300]}))


def _sum_tokens(calls):
    """Per-counter total of the ledger rows. state["tokens"] starts from the planning calls (map, planner) so it agrees with state["calls"]."""
    return cost.sum_tokens(calls)


def create(goal, parent_model=None, brief=None):
    """Ask the planner agent for a plan, validate it, store it awaiting approval. Returns the plan id.
    `brief` = what the interview step (flow_engine/interview.py) cleared with the user; it must be complete and confirmed."""
    if brief is not None:
        bad = interview.brief_problems(brief)
        if bad:
            raise PlanError("; ".join(bad))
        brief = interview.clean(brief)
    wd = repo()
    git(wd, "rev-parse", "--git-dir")
    if git(wd, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode:
        raise PlanError("repo has no commits: make an initial commit first")
    dirty = git(wd, "status", "--porcelain", check=False).stdout.splitlines()
    pid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    d = plans_dir() / pid
    d.mkdir(parents=True)
    chain = agents.chain_from_env(None, parent_model, "general")
    ctx = (interview.text(brief) if brief else "") + bridge.recall(goal)
    trace, cost_usd, calls = [], 0.0, []
    code_chain = agents.chain_from_env(None, parent_model, "code")
    if os.environ.get("FLOW_MAP", "1") == "1" and code_chain[:1] != chain[:1]:
        res, c, tok = agents.call(code_chain, method.map_prompt(goal), agents.Opts(wd, agents.READ_TOOLS, float(os.environ.get("FLOW_MAP_USD", "0.10")), 300), trace)
        cost_usd += c
        calls.append({"role": "map", "backend": res.backend, **tok})
        if not res.ok:
            raise PlanError(f"GPT-OSS map call failed: {redact(res.error)[:200]}")
        try:
            ctx += method.scout_text(method.parse_scout(extract_json(res.text), wd).get("facts"), 5000).replace("read the merged result", "searched the repository for this goal")
        except PlanError:
            pass
    base, trace, cost_usd, plan_obj, why, calls = PLAN_PROMPT.format(max=os.environ.get("FLOW_MAX_STEPS", "8"), shape=method.SHAPE, rules=method.RULES, ctx=ctx, goal=goal), trace, cost_usd, None, "", calls
    for _ in range(max(1, int(os.environ.get("FLOW_PLAN_ROUNDS", "4")))):
        prompt = base + (f"\n\nYour previous reply was rejected ({why}). Reply with ONLY the corrected JSON object." if why else "")
        res, c, tok = agents.call(chain, prompt, agents.Opts(wd, agents.READ_TOOLS, float(os.environ.get("FLOW_PLAN_USD", "0.30")), 300), trace)
        cost_usd += c
        calls.append({"role": "planner", "backend": res.backend, **tok})
        if not res.ok:
            raise PlanError(f"planner failed: {res.error}")
        try:
            cand = validate(extract_json(res.text))
            bad = method.problems(cand.get("analysis"), lambda f: git(wd, "cat-file", "-e", f"HEAD:{f}", check=False).returncode == 0)
            if bad:
                raise PlanError("; ".join(bad))
            plan_obj = cand
            break
        except PlanError as e:
            why = str(e)
    if plan_obj is None:
        raise PlanError(f"planner did not produce a valid plan: {why}")
    plan_obj = {"goal": goal, "repo": wd, "base": git(wd, "rev-parse", "HEAD").stdout.strip(), **({"brief": brief} if brief else {}), "analysis": method.clean(plan_obj["analysis"]), "steps": plan_obj["steps"]}
    if dirty:
        plan_obj["dirty_files"] = dirty[:20]
    state = {"id": pid, "status": "awaiting_approval", "goal": goal, "created": engine.now(), "parent_model": parent_model or os.environ.get("FLOW_PARENT_MODEL", ""),
             "plan_cost_usd": round(cost_usd + (brief or {}).get("cost_usd", 0), 6), "plan_trace": trace, "calls": calls, "tokens": _sum_tokens(calls), "steps": {s["id"]: {"status": "pending"} for s in plan_obj["steps"]}}
    if dirty:
        state["dirty_files"] = dirty[:20]
    for e in trace:
        e["error"] = redact(e.get("error", ""))
    _atomic(d / "plan.json", json.dumps(plan_obj, indent=2, ensure_ascii=False))
    claims.write_analysis(d, plan_obj.get("analysis"))
    state["analysis_sha"] = claims.file_sha(d / "analysis.md")
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    (d / "plan.md").write_text(render_md(pid, plan_obj, state), encoding="utf-8")
    _mirror(pid, status="awaiting_approval", goal=goal[:200])
    return pid


def show(pid, limit=2800):
    d, plan, state = load(pid)
    md = render_md(pid, plan, state)
    return md if len(md.encode()) <= limit else md.encode()[:limit].decode(errors="ignore") + f"\n... (full: {d / 'plan.md'})"


def spawn(pid):
    d = plans_dir() / pid
    kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000008 | 0x00000200}
    # this file is flow_engine/plan/lifecycle.py, so the repo root (the dir holding the flow_engine package) is parents[2]
    root = str(Path(__file__).resolve().parents[2])
    with open(d / "run.log", "ab") as log:
        subprocess.Popen([sys.executable, "-m", "flow_engine", "run", pid], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         cwd=str(engine.ROOT), env={**os.environ, "FLOW_HOME": str(engine.ROOT),
                         "PYTHONPATH": os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))}, **kw)


def _spawn_via_pkg(pid):
    """Call spawn through the package namespace so test monkeypatching of plan.spawn works."""
    pkg = sys.modules.get("flow_engine.plan")
    fn = getattr(pkg, "spawn", None) if pkg else None
    (fn or spawn)(pid)


def _hash(plan, dirty=()):
    """Approval hash. Dirty files that were accepted at approve are part of it: the approval covers what the user saw."""
    payload = {"plan": plan, "dirty": list(dirty)} if dirty else plan
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def overlaps(pid, plan):
    """Other approved or running plans on the same repo that list any of this plan's files. Only a warning: both still run,
    and the conflict shows up when the branches are merged."""
    mine = {Path(f).as_posix() for s in plan["steps"] for f in s["files"]}
    out = []
    for pf in sorted(plans_dir().glob("*/plan.json")):
        other = pf.parent.name
        if other == pid:
            continue
        try:
            op = json.loads(pf.read_text(encoding="utf-8"))
            ost = json.loads((pf.parent / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if op.get("repo") != plan.get("repo") or ost.get("status") not in ("approved", "running"):
            continue
        shared = sorted(mine & {Path(f).as_posix() for s in op.get("steps", []) for f in s.get("files", [])})
        if shared:
            out.append({"plan": other, "files": shared})
    return out


def approve(pid, wait_for=False, allow_dirty=False):
    """Freeze the (possibly hand-edited) plan by hash and start the runner in the background."""
    human.require("approve")
    from .execute import run
    d, plan, state = load(pid)
    if state["status"] not in ("awaiting_approval",):
        raise PlanError(f"plan is {state['status']}, not awaiting approval")
    validate(plan)
    dirty = git(plan["repo"], "status", "--porcelain", check=False).stdout.splitlines()[:20]
    if dirty and not allow_dirty:
        raise PlanError("repo has uncommitted changes the steps will not see (they run from the commit): " + ", ".join(dirty)
                        + ". Commit them, or approve with --allow-dirty to run from the commit anyway")
    state.update(status="approved", approved=engine.now(), plan_hash=_hash(plan, dirty), overlap=overlaps(pid, plan))
    if dirty:
        state["dirty_approved"] = dirty
    state["steps"] = {s["id"]: state["steps"].get(s["id"], {"status": "pending"}) for s in plan["steps"]}
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="approved")
    if wait_for:
        return run(pid)
    _spawn_via_pkg(pid)
    return "started"


def retry(pid):
    """Re-run a failed/partial plan: steps already merged stay, every other step starts again in a fresh worktree."""
    human.require("retry")
    d, plan, state = load(pid)
    if state["status"] not in ("failed", "partial"):
        raise PlanError(f"plan is {state['status']}; only a failed or partial plan can be retried")
    for ev in state["steps"].values():
        if ev["status"] != "done":
            old = {k: ev[k] for k in ("status", "error") if ev.get(k)}
            ev.clear()
            ev.update(status="pending", previous=old)
    for k in ("integration", "error", "finished"):
        state.pop(k, None)
    state.update(status="approved", retries=state.get("retries", 0) + 1, resumes=0)
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="approved")
    _spawn_via_pkg(pid)


def reject(pid):
    d, plan, state = load(pid)
    if state["status"] != "awaiting_approval":
        raise PlanError(f"plan is {state['status']}; only a plan awaiting approval can be rejected")
    state["status"] = "rejected"
    _atomic(d / "state.json", json.dumps(state, indent=2))
    _mirror(pid, status="rejected")


CLEANABLE = ("done", "failed", "partial", "rejected")


def _clean_plan(d, plan_, result_branches):
    """Remove one finished plan's worktrees and branches. Returns one line per item actually removed."""
    pid, rp = d.name, plan_.get("repo")
    if not rp or not Path(rp).is_dir():
        return []
    out = []

    def drop(args, what):
        if git(rp, *args, check=False).returncode == 0:
            out.append(f"{pid}: {what}")

    wt_dir = d / "wt"
    names = sorted(p.name for p in wt_dir.iterdir()) if wt_dir.is_dir() else []
    for name in names:
        drop(["worktree", "remove", "--force", str(wt_dir / name)], f"worktree wt/{name}")
    step_ids = {s["id"] for s in plan_["steps"]} | (set(names) - {"_plan"})
    for sid in sorted(step_ids):
        drop(["branch", "-D", f"flowstep/{pid}/{sid}"], f"branch flowstep/{pid}/{sid}")
    if result_branches:
        status = json.loads((d / "state.json").read_text(encoding="utf-8")).get("status") if (d / "state.json").is_file() else ""
        if status == "done":
            drop(["branch", "-D", f"flow/{pid}"], f"branch flow/{pid}")
        else:
            out.append(f"{pid}: kept branch flow/{pid} (plan is {status or 'unknown'}, not done)")
    try:
        wt_dir.rmdir()
    except OSError:
        pass
    return out


def clean(older_than_days=None, result_branches=False):
    """Remove finished plans' step worktrees and flowstep/* branches."""
    cutoff = time.time() - older_than_days * 86400 if older_than_days is not None else None
    out, repos = [], set()
    for sf in sorted(plans_dir().glob("*/state.json")):
        d = sf.parent
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
            if st.get("status") not in CLEANABLE:
                continue
            if cutoff is not None and (not st.get("finished") or _epoch(st["finished"]) > cutoff):
                continue
            plan_ = json.loads((d / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        lk = engine.try_lock(d / "run.lock")
        if not lk:
            continue
        try:
            out += _clean_plan(d, plan_, result_branches)
            if plan_.get("repo"):
                repos.add(plan_["repo"])
        finally:
            lk.close()
    for rp in sorted(repos):
        if Path(rp).is_dir():
            git(rp, "worktree", "prune", check=False)
    return out


def _epoch(iso):
    return datetime.datetime.fromisoformat(iso).timestamp() if iso else 0.0
