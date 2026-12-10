"""Step execution: worktrees, agent calls, gates, acceptance, merge, run loop, recover, status."""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from flow_engine import agents, bridge, cost, engine, gate, journal, method, sandbox
from flow_engine.cost import CostEstimator, TokenCounter
from flow_engine.secrets import no_secret_env, redact, redact_obj

from .budget import TOKEN_SPENT
from .journal import _attempt_failure, _claim, _fail_hash, _gate_details, _gate_line, _reflection, _streak
from .lifecycle import ACCEPT_TAIL_BYTES, EARLIER, IDENT, JUNK, PLAN_PROMPT, REFLECT, SAME_TWICE, STEP_PROMPT, _atomic, _clean_plan, _epoch, _hash, _mirror, _nomode, _spawn_via_pkg, escaping_paths, extract_json, git, load, plans_dir, repo
from . import lifecycle as _lf

_new_group, _kill_group = agents.new_group, agents.kill_group


def _tail(f):
    """Last ACCEPT_TAIL_BYTES of an output file; a huge output is never read into memory whole."""
    f.seek(0, os.SEEK_END)
    f.seek(max(0, f.tell() - ACCEPT_TAIL_BYTES))
    return f.read().decode("utf-8", errors="replace")


def _kill(p):
    """Kill through the package namespace, so patching plan._kill_group still takes effect after the split."""
    pkg = sys.modules.get("flow_engine.plan")
    fn = getattr(pkg, "_kill_group", None) if pkg else None
    return (fn or _kill_group)(p)


def accepting(step, wt):
    cmd = step["acceptance"]
    if not cmd:
        return {"cmd": "", "ok": True, "skipped": True}
    if os.environ.get("FLOW_SANDBOX_REQUIRED") == "1" and not sandbox.status().available:
        # opt-in: refuse to run agent code on a host that cannot sandbox it
        return {"cmd": cmd, "ok": False, "rc": None, "tail": sandbox.doctor()["message"], "sandbox_required": True}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        env = no_secret_env()
        bash = None if os.name == "nt" else shutil.which("bash")
        argv = ["bash", "-o", "pipefail", "-c", cmd] if bash else cmd
        if bash and os.environ.get("FLOW_GATE_SANDBOX") != "0" and sandbox.available() == "bwrap":
            argv = sandbox.wrap(argv, wt, claude=False)
        timeout = int(os.environ.get("FLOW_ACCEPT_TIMEOUT", "300"))
        with agents.slot():
            p = subprocess.Popen(argv, shell=not bash, cwd=wt, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env, **_new_group())
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill(p)
                return {"cmd": cmd, "ok": False, "rc": None, "tail": f"timeout after {timeout} s", "timeout": True}
        tail = redact((_tail(out) + _tail(err)).strip())[-600:]
    return {"cmd": cmd, "ok": p.returncode == 0, "rc": p.returncode, "tail": tail}


# Backwards-compatible public name
accept = accepting


def _cleanup(ctx, sid):
    wt = ctx.d / "wt" / sid
    git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False)
    git(ctx.repo, "branch", "-D", f"flowstep/{ctx.pid}/{sid}", check=False)


def _junk(p):
    parts = Path(p).parts
    return "__pycache__" in parts or ".pytest_cache" in parts or p.endswith(".pyc")


def _touched(wt):
    """Files this attempt changed in the step worktree so far: tracked changes and new files, build junk left out."""
    names = git(wt, "diff", "--name-only", "HEAD", check=False).stdout.splitlines() + git(wt, "ls-files", "-o", "--exclude-standard", check=False).stdout.splitlines()
    return sorted({n for n in names if n and not _junk(n)})[:20]


def _drift(step, paths):
    """Committed files the plan did not list. A test file for a listed file (tests/test_<stem>.py) is expected; junk never counts."""
    declared = step["files"]
    if not declared:
        return []
    ok_tests = {f"test_{Path(f).stem}.py" for f in declared}
    return sorted(p for p in paths if p not in declared and not _junk(p) and not (p.startswith("tests/") and Path(p).name in ok_tests))


def _track_group(ctx, ev, pgid, started):
    """Record an agent's process group in state.json, so a runner killed mid-call leaves a trail that recover() can follow."""
    started.append(pgid)
    with ctx.slock:
        ev.setdefault("agent_pgids", []).append(pgid)
    ctx.save()


def do_step(ctx, step, rescued=False):
    sid = step["id"]
    wt, br = ctx.d / "wt" / sid, f"flowstep/{ctx.pid}/{sid}"
    ev = ctx.state["steps"][sid]
    with ctx.glock:
        base_sha = git(ctx.plan_wt, "rev-parse", "HEAD").stdout.strip()
        _cleanup(ctx, sid)
        git(ctx.repo, "worktree", "add", "-q", "-b", br, str(wt), base_sha)
    ev.update(status="running", started=engine.now(), base=base_sha[:10], branch=br, attempts=[], api=ev.get("api", []))
    for k in ("stuck", "drift", "reflection", "claimed"):
        ev.pop(k, None)
    ctx.save()
    t0 = time.time()
    done = {k: v for k, v in ctx.state["steps"].items() if v["status"] == "done"}
    dep_txt = "".join(f"Step [{d}] (already merged into your tree) reported: {done[d].get('summary', '')[:500]}\n" for d in step["deps"] if d in done)
    note = "\nOther steps were merged since you were planned; build on the code that is in this directory now.\n" if rescued else ""
    base_prompt = STEP_PROMPT.format(goal=ctx.plan["goal"], id=sid, title=step["title"], reason=step["reason"], files=", ".join(step["files"]) or "(not specified)",
                                     prompt=step["prompt"], analysis=method.step_brief(ctx.plan), deps=dep_txt + note, acceptance=step["acceptance"] or "none")
    base_prompt = bridge.recall(f"{step['title']} {step['prompt'][:200]}", root=ctx.plan.get("repo")) + base_prompt
    prior = journal.read(ctx.pid, sid)
    streak, last_hash = _streak(prior)
    if prior:
        base_prompt = f"{EARLIER}\n{journal.brief(ctx.pid, sid)}\n\n{base_prompt}"
    prompt, passed, summary, error, first_fail, failed_names = base_prompt, False, "", "", "", ""
    if streak >= 2:
        prompt += f"\n\n{SAME_TWICE}"
    for n in range(1, int(os.environ.get("FLOW_RETRIES", "2")) + 2):
        cap = ctx.cap(sid)
        if cap <= 0:
            error = f"plan budget ${ctx.budget} exhausted"
            break
        left = ctx.tokens_left()
        if left is not None and left <= 0:
            error = TOKEN_SPENT
            break
        started = []
        o = agents.Opts(str(wt), agents.WRITE_TOOLS, cap, int(os.environ.get("FLOW_TIMEOUT", "600")), on_group=lambda g: _track_group(ctx, ev, g, started))
        res, cost, tok = agents.call(ctx.code_chain, prompt, o, ev["api"])
        with ctx.slock:
            ev["agent_pgids"] = [g for g in ev.get("agent_pgids", []) if g not in started]
        ctx.add_cost(cost, tok, sid, f"step:{sid}", res.backend)
        ev["backend"] = res.backend or ev.get("backend", "")
        if not res.ok:
            error = redact(res.error)
            ev["attempts"].append({"n": n, "agent_error": redact(res.error)[:300]})
            journal.append(ctx.pid, sid, {"n": n, "status": "agent-error", "backend": res.backend, "error": res.error[:300]})
            break
        summary = redact(res.text.strip())
        reflection = _reflection(res.text)
        if reflection:
            ev["reflection"] = reflection
        acc = accept(step, str(wt))
        ev["claimed"] = _claim(res.text)
        g = gate.run_gates(str(wt), allowed=step["files"])
        ev["attempts"].append({"n": n, "gates": _gate_line(g), "gates_ok": g["ok"], "acceptance": acc})
        ctx.save()
        if g["ok"] and acc["ok"]:
            passed = True
            journal.append(ctx.pid, sid, {"n": n, "status": "passed", "backend": res.backend, "files": _touched(str(wt)), "summary": summary[:300], "reflection": reflection})
            break
        fb = f"Gates: {_gate_line(g)}{_gate_details(g)}\nAcceptance `{acc['cmd']}` rc={acc.get('rc')}:\n{acc.get('tail', '')[-500:]}"
        first_fail = first_fail or fb
        failed_names = ",".join([k for k, x in g["gates"].items() if not x.get("skipped") and not x["ok"]] + ([] if acc["ok"] else ["acceptance"]))
        fh = _fail_hash(fb)
        streak, last_hash = (streak + 1 if fh == last_hash else 1), fh
        journal.append(ctx.pid, sid, {"n": n, "status": "gate-failed" if not g["ok"] else "acceptance-failed", "backend": res.backend, "failed": failed_names.split(","),
                                      "files": _touched(str(wt)), "summary": summary[:300], "reflection": reflection, "hash": fh})
        if streak >= 3:
            error = "stuck: identical failure repeated 3 times"
            ev["stuck"] = True
            journal.append(ctx.pid, sid, {"n": n, "status": "stuck"})
            break
        hint = bridge.get_recipe(failed_names)
        prompt = (f"{base_prompt}\n\nYour previous attempt did not pass the automated checks. Fix this:\n{fb}" + (f"\n\n{SAME_TWICE}" if streak == 2 else "")
                  + f"\n\n{REFLECT}" + (f"\n\nWorked before for the same failure:\n{hint}" if hint else ""))
        if hint:
            ev["recipe_used"] = failed_names
    ev.update(summary=redact(summary)[:1200], duration_s=round(time.time() - t0, 1))
    if first_fail and failed_names and (passed or not bridge.get_recipe(failed_names)):
        bridge.record_recipe(failed_names, redact(f"step '{step['title'][:60]}': {'fixed after' if passed else 'still failing after'} {len(ev['attempts'])} attempts; first failure {first_fail[:300]}"))
        ev["recipe_recorded"] = failed_names
    if not passed:
        ev["uncommitted"] = git(str(wt), "status", "--porcelain", check=False).stdout.strip().splitlines()[:20]
        ev.update(status="failed", error=error or "gates/acceptance still failing after retries", worktree=str(wt))
        ctx.save()
        return False
    git(str(wt), "add", "-A")
    git(str(wt), "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *JUNK)
    changed = git(str(wt), "diff", "--cached", "--name-only").stdout.strip()
    if not changed and not step["acceptance"]:
        ev.update(status="failed", error="agent made no changes and the step has no acceptance command")
        ctx.save()
        return False
    if changed:
        git(str(wt), *IDENT, "commit", "-q", "-m", f"step {sid}: {step['title']}")
    sha = git(str(wt), "rev-parse", "HEAD").stdout.strip()
    ns = git(str(wt), "diff", "--name-status", f"{base_sha}..{sha}").stdout.strip().splitlines()
    num = {l.split("\t")[2]: (l.split("\t")[0], l.split("\t")[1]) for l in git(str(wt), "diff", "--numstat", f"{base_sha}..{sha}").stdout.strip().splitlines()}
    files = []
    for l in ns:
        st, path = l.split("\t", 1)[0], l.split("\t")[-1]
        files.append({"status": st, "path": path, "added": num.get(path, ("?", "?"))[0], "removed": num.get(path, ("?", "?"))[1]})
    bad_links = escaping_paths(str(wt), [f["path"] for f in files])
    if bad_links:
        ev.update(status="failed", error=f"changed path leads outside the step worktree (symlink): {bad_links[:5]}", worktree=str(wt))
        ctx.save()
        return False
    declared = set(step["files"])
    ev.update(files=files, commit=sha[:10], outside_plan=sorted(f["path"] for f in files if declared and f["path"] not in declared))
    ev["drift"] = _drift(step, [f["path"] for f in files])
    if ev["drift"]:
        journal.append(ctx.pid, sid, {"n": len(ev["attempts"]), "status": "drift", "drift": ev["drift"]})
    with ctx.mlock:
        m = git(ctx.plan_wt, *IDENT, "merge", "--no-ff", "-q", "-m", f"merge step {sid}: {step['title']}", br, check=False)
        if m.returncode:
            git(ctx.plan_wt, "merge", "--abort", check=False)
    if m.returncode:
        ev.setdefault("rescues", []).append("merge conflict with an earlier step")
        _cleanup(ctx, sid)
        if rescued:
            ev.update(status="failed", error="merge conflict again after re-running on the updated tree")
            ctx.save()
            return False
        ev["rescues"][-1] += ": re-running the step on the updated tree"
        return do_step(ctx, step, rescued=True)
    ev.update(status="done", merged=engine.now())
    _cleanup(ctx, sid)
    ctx.save()
    return True


def _launchable(ctx, running_files):
    st = ctx.state["steps"]
    out, skip = [], []
    for s in ctx.plan["steps"]:
        if st[s["id"]]["status"] != "pending":
            continue
        if any(st[d]["status"] in ("failed", "skipped") for d in s["deps"]):
            skip.append(s)
        elif all(st[d]["status"] == "done" for d in s["deps"]) and not (set(s["files"]) & running_files):
            out.append(s)
    return out, skip


def run(pid):
    from .ship import integrate, report, ship_pass, scout_pass, review_pass, run_claims, plan_audit, write_status
    _nomode()
    d, plan, state = load(pid)
    if state.get("plan_hash") and _hash(plan, state.get("dirty_approved", [])) != state["plan_hash"]:
        state.update(status="failed", error="plan.json changed after approval: not running it. Re-plan and approve again", finished=engine.now())
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
        from .lifecycle import PlanError
        raise PlanError(state["error"])
    lock = engine.try_lock(d / "run.lock")
    if not lock:
        return "already running"
    if state["status"] not in ("approved", "running"):
        from .lifecycle import PlanError
        raise PlanError(f"plan is {state['status']}")
    try:
        _kill_orphans(d, state)
        ctx = Ctx(pid, d, plan, state)
        ctx.plan_wt.parent.mkdir(exist_ok=True)
        if not ctx.plan_wt.exists():
            git(ctx.repo, "worktree", "prune", check=False)
            if git(ctx.repo, "rev-parse", "--verify", "-q", f"refs/heads/{ctx.branch}", check=False).returncode == 0:
                git(ctx.repo, "worktree", "add", "-q", str(ctx.plan_wt), ctx.branch)
            else:
                git(ctx.repo, "worktree", "add", "-q", "-b", ctx.branch, str(ctx.plan_wt), plan["base"])
        for sid, ev in state["steps"].items():
            if ev["status"] in ("running", "queued"):
                _cleanup(ctx, sid)
                ev.update(status="pending")
                ev.setdefault("rescues", []).append("runner died mid-step: restarted")
        state.update(status="running", started=state.get("started") or engine.now(), heartbeat=time.time())
        ctx.save()
        _mirror(pid, status="running")
    except Exception as e:
        state.update(status="failed", error=redact(f"runner could not start: {type(e).__name__}: {e}")[:300], finished=engine.now())
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
        _mirror(pid, status="failed")
        lock.close()
        return "failed"
    stop = threading.Event()

    def beat():
        while not stop.wait(5):
            state["heartbeat"] = time.time()
            ctx.save()

    threading.Thread(target=beat, daemon=True).start()
    par, futures, t0 = int(os.environ.get("FLOW_PARALLEL", "3")), {}, time.time()
    steps = {s["id"]: s for s in plan["steps"]}
    try:
        with ThreadPoolExecutor(par) as pool:
            while True:
                running_files = {f for sid in futures.values() for f in steps[sid]["files"]}
                ready, skip = _launchable(ctx, running_files)
                for s in skip:
                    state["steps"][s["id"]].update(status="skipped", error="a dependency failed")
                for s in ready:
                    if len(futures) >= par:
                        break
                    with ctx.slock:
                        left = ctx._left()
                        if left is not None and left <= 0:
                            state["steps"][s["id"]].update(status="failed", error=TOKEN_SPENT)
                            continue
                        if ctx.free() < ctx.step_usd:
                            if futures:
                                break
                            state["steps"][s["id"]].update(status="failed", error=f"plan budget ${ctx.budget} cannot cover the per-step reserve ${ctx.step_usd}")
                            continue
                        ctx.reserved[s["id"]] = ctx.step_usd
                    state["steps"][s["id"]]["status"] = "queued"
                    futures[pool.submit(do_step, ctx, s)] = s["id"]
                    running_files |= set(s["files"])
                ctx.save()
                if not futures:
                    break
                fin, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for f in fin:
                    sid = futures.pop(f)
                    with ctx.slock:
                        ctx.reserved.pop(sid, None)
                    try:
                        f.result()
                    except Exception as e:
                        state["steps"][sid].update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
                    engine.log(json.dumps({"ts": engine.now(), "event": "plan_step", "plan": pid, "step": sid, "status": state["steps"][sid]["status"]}))
                    ctx.save()
                    write_status(pid)
        state["duration_s"] = round(state.get("duration_s", 0) + time.time() - t0, 1)
        sts = [v["status"] for v in state["steps"].values()]
        state["integration"] = integrate(ctx) if "done" in sts else None
        if "done" in sts:
            for key, fn in (("security", lambda: plan_audit(ctx, "security")), ("scout", lambda: scout_pass(ctx)), ("review", lambda: review_pass(ctx)), ("verify", lambda: plan_audit(ctx, "verify")),
                            ("claims", lambda: run_claims(ctx)), ("ship", lambda: ship_pass(ctx))):
                try:
                    state[key] = fn()
                except Exception as e:
                    state[key] = {"status": "not_run", "decision": "error", "error": f"{type(e).__name__}: {e}"[:200]}
                ctx.save()
        state["status"] = "done" if all(x == "done" for x in sts) and state["integration"]["ok"] else ("partial" if "done" in sts else "failed")
    except Exception as e:
        state.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
    finally:
        stop.set()
        state["finished"] = engine.now()
        ctx.save()
        report(pid)
        write_status(pid)
        _mirror(pid, status=state["status"], cost_usd=round(ctx.spent, 6))
        engine.log(json.dumps({"ts": engine.now(), "event": "plan", "plan": pid, "status": state["status"], "cost_usd": round(ctx.spent, 6)}))
        lock.close()
    return state["status"]


class Ctx:
    def __init__(self, pid, d, plan, state):
        self.pid, self.d, self.plan, self.state = pid, d, plan, state
        self.repo, self.branch = plan.get("repo") or repo(), f"flow/{pid}"
        self.plan_wt = d / "wt" / "_plan"
        self.slock, self.glock, self.mlock = threading.Lock(), threading.Lock(), threading.Lock()
        self.chain = agents.chain_from_env(None, state.get("parent_model"), "general")
        self.code_chain = agents.chain_from_env(None, state.get("parent_model"), "code")
        self.explorer_chain = agents.chain_from_env(None, state.get("parent_model"), "explorer")
        self.budget = float(os.environ.get("FLOW_PLAN_MAX_USD", "3.0"))
        self.step_usd = float(os.environ.get("FLOW_STEP_USD", "0.40"))
        self.reserved = {}
        self.token_budget = TokenCounter.token_budget()

    def save(self):
        for _ in range(5):
            try:
                with self.slock:
                    _atomic(self.d / "state.json", json.dumps(redact_obj(self.state), indent=2, ensure_ascii=False))
                return
            except RuntimeError:
                time.sleep(0.05)

    def add_cost(self, cost, tokens, sid=None, role="", backend=""):
        """role + backend put the call in state["calls"]: who spent which tokens on which model."""
        if not cost and tokens and (backend or "").startswith("agy:"):
            cost = CostEstimator().estimate(backend, tokens)
        with self.slock:
            if role:
                self.state.setdefault("calls", []).append({"role": role, "backend": backend, **tokens})
            self.state["cost_usd"] = self.state.get("cost_usd", 0) + cost
            if sid in self.reserved:
                self.reserved[sid] = max(0.0, self.reserved[sid] - cost)
            counter = TokenCounter(self.state.setdefault("tokens", {}))
            counter.add(tokens)
            self.state["tokens"] = counter.tokens

    def cap(self, sid):
        """USD this running step may still spend."""
        with self.slock:
            return self.reserved.get(sid, 0.0)

    def free(self):
        """USD neither spent nor reserved by a running step. Caller holds slock."""
        return self.budget - self.spent - sum(self.reserved.values())

    def _left(self):
        """Billable tokens the plan may still spend; None when no token budget is set. Caller holds slock."""
        if not self.token_budget:
            return None
        return self.token_budget - TokenCounter(self.state.get("tokens", {})).billable_tokens()

    def tokens_left(self):
        with self.slock:
            return self._left()

    def token_cap(self, parts=1):
        """The per-call token cap for a prompt-only call."""
        left = self.tokens_left()
        return 0 if left is None else max(1, left // parts)

    @property
    def spent(self):
        return self.state.get("cost_usd", 0)


def _kill_orphans(d, st):
    """Kill the agent process groups a dead runner left behind, then forget them."""
    pgids = [g for ev in st["steps"].values() for g in ev.pop("agent_pgids", [])]
    if not pgids:
        return 0
    killed = sum(agents.kill_orphan_group(g) for g in pgids)
    _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
    return killed


def _resume_if_dead(d, st, stale):
    if st["status"] not in ("running", "approved"):
        return None
    last = float(st.get("heartbeat") or 0) or _epoch(st.get("approved"))
    if time.time() - last <= stale:
        return None
    lk = engine.try_lock(d / "run.lock")
    if not lk:
        return None
    try:
        killed = _kill_orphans(d, st)
        n = int(st.get("resumes", 0)) + 1
        if n > int(os.environ.get("FLOW_MAX_RESUMES", "10")):
            st.update(status="failed", error=f"runner died {n - 1} times: giving up (flow-task retry {st['id']} to try again)", finished=engine.now())
            _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
            _mirror(st["id"], status="failed")
            return f"gave up on {st['id']} after {n - 1} resumes"
        st["resumes"] = n
        _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
    finally:
        lk.close()
    _spawn_via_pkg(st["id"])
    return f"resumed {st['id']} ({st['status']}, silent for {round(time.time() - last)}s)" + (f"; killed {killed} orphan agent group(s)" if killed else "")


def recover():
    """Resume every plan whose runner died, without the listener."""
    stale = float(os.environ.get("FLOW_STALE", "120"))
    out = []
    for sf in sorted(plans_dir().glob("*/state.json")):
        try:
            msg = _resume_if_dead(sf.parent, json.loads(sf.read_text(encoding="utf-8")), stale)
        except Exception as e:
            msg = f"recover check failed for {sf.parent.name}: {type(e).__name__}: {e}"
        if msg:
            out.append(msg)
    return out


def resume_stale():
    """Listener check: the same as recover(), printed to the listener log."""
    for line in recover():
        print(line, flush=True)


def status(pid):
    d, plan, state = load(pid)
    hb = state.get("heartbeat")
    return {"id": pid, "status": state["status"], "steps": {k: v["status"] for k, v in state["steps"].items()},
            "cost_usd": round(state.get("cost_usd", 0) + state.get("plan_cost_usd", 0), 6),
            "tokens": cost.token_summary(state),
            "heartbeat_age_s": round(time.time() - hb) if hb and state["status"] == "running" else None,
            "report": str(d / "report.md") if (d / "report.md").is_file() else None}


__all__ = [
    "Ctx", "_new_group", "_kill_group", "_tail", "accepting", "accept", "_cleanup", "_junk", "_touched",
    "_drift", "_track_group", "do_step", "_launchable", "run", "_kill_orphans", "_resume_if_dead",
    "recover", "resume_stale", "status",
]
