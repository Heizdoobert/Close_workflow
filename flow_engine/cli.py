"""flow-task CLI.  flow-task "<message>"  | enqueue | status | listen | gate | doctor | exec | route"""

import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from flow_engine import (
    __version__,
    agents,
    auditlog,
    bench,
    bridge,
    doctor_api,
    engine,
    gate,
    human,
    intake,
    interview,
    orchestrator,
    plan,
    sandbox,
    selftest,
)
from flow_engine.resp import RedisError

USAGE = ('usage: flow-task "<task message>"      store a task (with FLOW_EXEC=1 also run it)\n'
         '       flow-task enqueue "<message>" [--model <your model id>] [--confirm]   store + queue for the listener, prints the id\n'
         "       flow-task import-history <exec-log>   import terminal records for the current namespace\n"
         "       flow-task status <id> | listen | gate [dir] | doctor | exec <id> <message>\n"
         '       flow-task plan "<goal>" [--model <your model id>] [--brief FILE --confirmed] [--candidate COMMIT_SHA] [--task TASK_ID]   draft a plan (nothing runs until approve)\n'
         '       flow-task selftest [--model ID] [--keep] [--confirm]   run the whole plan flow once in a throwaway repo (real agents, about 0.03 USD) and print OK/FAIL per check\n'
         '       flow-task interview "<goal>" [--model ID]   ask what you really want (one question at a time), then draft the plan from the confirmed brief\n'
         '       flow-task interview-step "<goal>" [--qa FILE] [--model ID]   one interview round as JSON, for agents without a terminal\n'
         "       flow-task where [<plan>]   where a plan stands and the next action (default: newest plan of this repo)\n"
         "       flow-task show <plan> | approve <plan> [--hash REVIEW_HASH] [--wait] [--allow-dirty] [--confirm] | retry <plan> [--confirm] | reject <plan> | cancel <plan> | reopen <plan> | report <plan> | run <plan> | plans\n"
         "       flow-task expire   mark awaiting_approval plans older than FLOW_PLAN_EXPIRE_DAYS (default 14) as expired\n"
         "       flow-task audit [N]   show the last N audit-log lines (logs/audit.log)\n"
         "       flow-task triage [--apply]   classify failed tasks and optionally requeue eligible tasks\n"
         "       flow-task cleanup [--older-than DAYS] [--apply]   archive old logs and plans\n"
         "       flow-task recover   resume plans whose runner died (no listener needed) and kill their orphan agent groups\n"
         "       flow-task diagnose <task_id>   find why a task is blocked (budget, CI, stale runner) and the next action\n"
         "       flow-task budget <task_id> [--raise USD --reason \"why\"]   show or raise the per-task spend pool (BR-4)\n"
         "       flow-task notify <status> [detail]   test the Telegram/SMTP notification channels\n"
         "       flow-task backup [--verify SNAP]   snapshot the durable stores to the backup root (every N tasks, listener does it)\n"
         "       flow-task clean [--older-than DAYS] [--result-branches]   remove finished plans' worktrees and flowstep/* branches (never a running plan)\n"
         '       flow-task bench run | compare | analyze | change   harness: run the bench tasks, diff runs, group failures, record a change\n'
         "       flow-task doctor also reports the sandbox (bwrap) and gitleaks lines: a missing one is a warning, not a failure\n"
         '       flow-task route "<task description>"   analyze and recommend model routing (prints shell exports)')


VALUE_FLAGS = ("--model", "--brief", "--qa", "--candidate", "--task", "--hash")
BOOL_FLAGS = ("--confirmed", "--confirm", "--wait", "--allow-dirty")


def _opt(rest, flag):
    """The value after `flag`, or None."""
    return rest[rest.index(flag) + 1] if flag in rest[:-1] else None


def _goal(rest):
    """The words of a command that are not flags or flag values."""
    return " ".join(r for i, r in enumerate(rest) if r not in VALUE_FLAGS and r not in BOOL_FLAGS and (i == 0 or rest[i - 1] not in VALUE_FLAGS))


def doctor_checks():
    """The health checks as (name, ok, detail, required) tuples; doctor() prints them."""
    checks = []

    def add(name, ok, detail, required=True):
        checks.append((name, ok, detail, required))

    add("python", sys.version_info >= (3, 10), sys.version.split()[0])
    add("env", bool(os.environ.get("REDIS_PASSWORD")), str(engine.ROOT / ".env") if os.environ.get("REDIS_PASSWORD") else "no REDIS_PASSWORD (python install.py creates .env)")
    try:
        add("redis", engine.redis().call("PING") == "PONG", f"{os.environ.get('REDIS_HOST', 'localhost')}:{os.environ.get('REDIS_PORT', 6379)}")
    except (OSError, RedisError) as e:
        add("redis", False, f"{type(e).__name__}: {e}"[:150])
    up = engine.listener_running()
    add("listener", up, "running" if up else "stopped (flow-task listen, or install.py --service)", required=False)
    add("claude", bool(agents.claude_bin()), agents.claude_bin() or "not found (set FLOW_CLAUDE)")
    ollama_ok, ollama_detail = agents.ollama_check()
    add("ollama", ollama_ok, ollama_detail, required=False)
    sb = sandbox.doctor()
    add("sandbox", sb["ok"], sb["sandbox"] if sb["ok"] else f"{sb['reason']}: {sb['message']}", required=False)
    gl = shutil.which("gitleaks")
    add("gitleaks", bool(gl), "found" if gl else "missing: secrets gate uses the built-in regex scan only", required=False)
    exe = bridge.agent_system()
    add("agent-system", bool(exe), exe or "not found: memory recall/learn disabled", required=False)
    if exe:
        p = bridge.run_agent("doctor", "--json")
        try:
            rep = json.loads(p.stdout)
            bad = [c["name"] for c in rep["checks"] if not c["ok"] and c["required"]]
            add("agent doctor", rep["ok"], "ok" if rep["ok"] else "failing: " + ",".join(bad), required=False)
        except Exception:
            add("agent doctor", False, "no report", required=False)
    return checks


def doctor():
    checks = doctor_checks()
    for name, ok, detail, req in checks:
        print(f"{'OK  ' if ok else ('FAIL' if req else 'warn')}  {name:<13} {detail}")
    for line in doctor_api.report():
        print(line)
    env = os.environ.get
    print(f"models task={env('FLOW_MODEL') or '-'} default={env('FLOW_DEFAULT_BACKEND') or '-'} bench={env('FLOW_BENCH_BACKENDS') or '-'}"
          f" backends={env('FLOW_BACKENDS') or '-'} parent={env('FLOW_PARENT_MODEL') or '-'} (config.toml: {'yes' if (engine.ROOT / 'config.toml').is_file() else 'no'})")
    print(f"models code={env('FLOW_CODE_MODEL') or agents.code_model()} general={env('FLOW_GENERAL_MODEL') or agents.general_model()} agy={env('FLOW_AGY_MODEL') or agents.agy_default_model()}"
          f" policy={'off' if (env('FLOW_POLICY') or '').strip().lower() in ('off', '0', 'false') else 'on'} ask_user=ignored (a human must always confirm)")
    return 0 if all(ok for _, ok, _, req in checks if req) else 1


def _caller_dir():
    """The folder a task runs in: FLOW_WORKDIR, else where flow-task was called (never the engine's own copy)."""
    return os.environ.get("FLOW_WORKDIR") or os.getcwd()


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if a else 1
    if a[0] == "--version":
        print(f"flow-task {__version__}")
        return 0
    cmd, rest = a[0], a[1:]
    try:
        if cmd == "bench":
            return bench.main(rest)
        if cmd == "doctor":
            return doctor()
        if cmd == "route" and rest:
            request = _goal(rest)
            decisions, exports = orchestrator.route_and_export(request)
            # BR-8 (SRS v3.0): the routing table is this machine's policy — the owner must confirm
            # which models the orchestrator may use before any work runs on them.
            models = sorted({d.model for d in decisions})
            agents.require_confirm(f"route ({', '.join(models)})", rest)
            with intake.transaction(engine.ROOT) as db:
                intake.record_approval(db, engine.user(), "route_confirm", reason=f"approved route models: {', '.join(models)}", actor=engine.user())
            auditlog.audit("orchestrator.route", request[:80], result=",".join(models))
            print(orchestrator.format_routing_decisions(decisions))
            print()
            print(orchestrator.print_shell_exports(exports))
            return 0
        if cmd == "route":
            print("usage: flow-task route \"<task description>\"", file=sys.stderr)
            return 1
        if cmd == "listen":
            return engine.listen()
        if cmd == "gate":
            res = gate.run_gates(rest[0] if rest else ".")
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res["ok"] else 1
        if cmd == "plan" and rest:
            model, goal, brief = _opt(rest, "--model"), _goal(rest), None
            agents.require_model(model)
            if _opt(rest, "--brief"):
                brief = json.loads(open(_opt(rest, "--brief"), encoding="utf-8").read())
                brief["confirmed"] = "--confirmed" in rest  # only the user's yes may set this
            candidate = _opt(rest, "--candidate")
            if "--candidate" in rest and not candidate:
                raise plan.PlanError("--candidate needs a full commit SHA")
            task_id = _opt(rest, "--task")
            if "--task" in rest and (not task_id or not task_id.isdecimal()):
                raise plan.PlanError("--task needs a numeric task ID")
            pid = plan.create(goal, model, brief, candidate=candidate, task_id=task_id)
            print(plan.show(pid))
            return 0
        if cmd == "selftest" and all(r.startswith("--") or rest[i - 1] == "--model" for i, r in enumerate(rest)):
            agents.require_confirm("selftest", rest)
            with human.grant():
                return selftest.run(_opt(rest, "--model"), "--keep" in rest)
        if cmd == "interview" and rest:
            if not interview.tty():
                raise plan.PlanError("interview needs a terminal; an agent uses `flow-task interview-step` and asks the user itself")
            pid = interview.run_cli(_goal(rest), _opt(rest, "--model"))
            print(plan.show(pid))
            return 0
        if cmd == "interview-step" and rest:
            return interview.main_step(_goal(rest), _opt(rest, "--qa"), _opt(rest, "--model"))
        if cmd == "where" and len(rest) <= 1:  # more words would be a task message ("where is the bug"): falls through to submit
            print(plan.where(rest[0] if rest else None))
            return 0
        if cmd == "show" and rest:
            print(plan.show(rest[0]))
            return 0
        if cmd == "approve" and rest:
            agents.require_confirm("approve", rest)
            approval = {"review_hash": _opt(rest, "--hash")} if "--hash" in rest else {}
            with human.grant():
                out = plan.approve(rest[0], "--wait" in rest, allow_dirty="--allow-dirty" in rest, **approval)
            auditlog.audit("plan.approve", rest[0], result=out if isinstance(out, str) else "started")
            for o in plan.load(rest[0])[2].get("overlap", []):
                print(f"warning: plan {rest[0]} shares files with plan {o['plan']}: {', '.join(o['files'])} (merging both may conflict)", file=sys.stderr)
            print(out if out != "started" else f"approved: running in the background. Check: flow-task status {rest[0]}")
            return 0 if out in ("started", "done") else 1
        if cmd == "retry" and rest:
            agents.require_confirm("retry", rest)
            with human.grant():
                plan.retry(rest[0])
            print(f"retrying the failed steps in the background. Check: flow-task status {rest[0]}")
            return 0
        if cmd == "reject" and rest:
            plan.reject(rest[0])
            auditlog.audit("plan.reject", rest[0], result="rejected")
            return 0
        if cmd == "cancel" and rest:
            agents.require_confirm("cancel", rest)
            plan.cancel(rest[0])
            print(f"cancelled: {rest[0]} (branch flow/{rest[0]} kept)")
            return 0
        if cmd == "reopen" and rest:
            agents.require_confirm("reopen", rest)
            if plan.reopen(rest[0]) == "awaiting_approval":
                print(f"reopened: {rest[0]} — no approval on record, so nothing runs until you approve it")
                print(plan.show(rest[0]))
                return 0
            print(f"reopened: {rest[0]} — running in the background. Check: flow-task status {rest[0]}")
            return 0
        if cmd == "expire" and not rest:
            expired = plan.expire_stale_awaiting()
            revised = plan.auto_revise_awaiting()
            for old, new in revised:
                print(f"auto-revised: {old} -> {new} (owner choice: reopen {old} keeps its hash, or approve {new})")
            print("\n".join(expired) if expired else ("nothing expired" if not revised else ""))
            return 0
        if cmd == "notify" and rest:
            from flow_engine import notify
            status = rest[0] if rest else "info"
            detail = " ".join(rest[1:])
            outcomes = notify.notify(status, "manual", detail=detail)
            print(json.dumps(outcomes if outcomes else {"note": "no channel configured"}) )
            return 0 if all(v.get("ok") for v in outcomes.values()) or not outcomes else 1
        if cmd == "budget" and rest:
            tid = rest[0] if rest and not rest[0].startswith("-") else ""
            if not tid.strip():
                raise ValueError("usage: flow-task budget <task_id> [--raise USD --reason \"why\"]")
            if "--raise" in rest:
                try:
                    amount = float(rest[rest.index("--raise") + 1])
                except (IndexError, ValueError):
                    raise ValueError("--raise needs a positive number of USD")
                reason = _opt(rest, "--reason")
                if amount <= 0 or not (reason or "").strip():
                    raise ValueError("a budget raise needs a positive amount AND a reason: "
                                     "flow-task budget <task_id> --raise <USD> --reason \"why\"")
                with intake.transaction(engine.ROOT) as db:
                    approval_id = intake.raise_budget(db, engine.user(), tid, reason, amount)
                auditlog.audit("task.budget_raise", tid, result=f"raised to ${amount}", detail=reason)
                print(json.dumps({"task_id": tid, "budget_usd": amount, "approval_id": approval_id, "reason": reason}))
                return 0
            with intake.transaction(engine.ROOT) as db:
                cap = intake.task_budget(db, engine.user(), tid)
                spend = intake.settled_spend(db, engine.user(), tid)
                raises = intake.budget_raises(db, engine.user(), tid)
            print(json.dumps({"task_id": tid, "budget_usd": cap, "spent_usd": round(spend, 6),
                             "remaining_usd": round(max(cap - spend, 0), 6), "raises": raises}))
            return 0
        if cmd == "audit" and rest:
            for line in auditlog.tail(int(rest[0]) if rest[0].isdigit() else 20):
                print(line)
            return 0
        if cmd == "run" and rest:
            out = plan.run(rest[0])
            print(out)
            return 0 if out in ("done", "already running") else 1
        if cmd == "report" and rest:
            print(plan.report(rest[0]).read_text(encoding="utf-8"))
            return 0
        if cmd == "clean":
            older = None
            if "--older-than" in rest:
                try:
                    older = float(rest[rest.index("--older-than") + 1])
                except (IndexError, ValueError):
                    raise plan.PlanError("usage: flow-task clean [--older-than DAYS] [--result-branches]")
            done = plan.clean(older, "--result-branches" in rest)
            print("\n".join(done) if done else "nothing to clean")
            return 0
        if cmd == "triage":
            from flow_engine import triage
            rows = triage.scan()
            print(triage.report(rows))
            if "--apply" in rest:
                counts = triage.apply(rows)
                print(f"applied: requeued={counts['requeued']} dead_letter={counts['dead_letter']} report-only={counts['reported']}")
            return 0
        if cmd == "cleanup":
            from flow_engine import cleanup
            older = cleanup.PLAN_AGE_DAYS
            if "--older-than" in rest:
                try:
                    older = float(rest[rest.index("--older-than") + 1])
                except (IndexError, ValueError):
                    raise plan.PlanError("usage: flow-task cleanup [--older-than DAYS] [--apply]")
            print("\n".join(cleanup.run(apply="--apply" in rest, plan_age_days=older)))
            return 0
        if cmd == "backup" and rest:
            from flow_engine import backup
            if "--verify" in rest and len(rest) >= 2:
                ok, problems = backup.verify(Path(rest[rest.index("--verify") + 1]))
                print("OK" if ok else "FAIL: " + "; ".join(problems))
                return 0 if ok else 1
            snap = backup.snapshot()
            print(str(snap) if snap else "nothing to back up")
            removed = backup.prune()
            if removed:
                print(f"pruned {len(removed)} old snapshot(s)")
            return 0
        if cmd == "diagnose" and rest:
            for line in plan.diagnose(rest[0]):
                print(line)
            return 0
        if cmd == "recover":
            lines = plan.recover()
            print("\n".join(lines) if lines else "nothing to recover")
            return 0
        if cmd == "plans":
            want_status = _opt(rest, "--status")
            as_json = "--json" in rest
            limit_raw = _opt(rest, "--limit")
            limit = None
            if limit_raw is not None:
                try:
                    limit = int(limit_raw)
                except ValueError:
                    raise ValueError("usage: flow-task plans [--status <status>] [--json] [--limit N] (N must be a positive integer)")
                if limit <= 0:
                    raise ValueError("--limit must be a positive integer")
            known = {"--status", "--json", "--limit"}
            unknown = [r for i, r in enumerate(rest)
                       if r.startswith("--") and r.split("=")[0] not in known
                       and not (rest[i - 1:i] and rest[i - 1] in ("--status", "--limit"))]
            if unknown:
                raise ValueError(f"unknown flag(s) for plans: {', '.join(sorted(set(unknown)))}")
            rows = []
            for sf in sorted(plan.plans_dir().glob("*/state.json")):
                st = json.loads(sf.read_text(encoding="utf-8"))
                if st.get("task_id"):
                    try:
                        st = plan.load(sf.parent.name)[2]
                    except plan.PlanError:
                        continue  # Unpublished or owned by another namespace.
                if want_status is not None and st.get("status") != want_status:
                    continue
                rows.append(st)
            rows.sort(key=lambda s: s["id"])
            if limit is not None:
                rows = rows[:limit]
            if as_json:
                print(json.dumps([{"id": s["id"], "status": s.get("status", ""), "goal": s.get("goal", "")} for s in rows]))
                return 0
            for st in rows:
                print(f"{st['id']}  {st['status']:<18} {st['goal'][:70]}")
            return 0
        if cmd == "import-history":
            if len(rest) != 1:
                raise ValueError("usage: flow-task import-history <exec-log>")
            try:
                matched, skipped = intake.import_log(engine.ROOT, engine.user(), Path(rest[0]))
            except OSError as e:
                print(f"history import failed: {e}", file=sys.stderr)
                return 1
            print(json.dumps({"matched": matched, "skipped": skipped}))
            return 0
        if cmd == "status" and rest:
            if (plan.plans_dir() / rest[0] / "state.json").is_file():
                print(json.dumps(plan.status(rest[0]), ensure_ascii=False))
                return 0
            print(json.dumps(engine.status(rest[0]), ensure_ascii=False))
            return 0
        if cmd == "enqueue" and rest:
            agents.require_model(_opt(rest, "--model"))
            agents.require_confirm("enqueue", rest)
            if not auditlog.rate_limit():
                raise plan.PlanError("rate limit: too many tasks for this user (FLOW_RATE_LIMIT per FLOW_RATE_WINDOW seconds)")
            auditlog.audit("task.enqueue", _goal(rest)[:80], result="queued")
            with human.grant():
                tid = engine.enqueue(_goal(rest), _opt(rest, "--model"), _caller_dir())
            print(tid)
            return 0
        if cmd == "exec":
            if len(rest) != 2 and not (len(rest) == 3 and rest[2] == "--confirm"):
                raise ValueError("usage: flow-task exec <id> <message> [--confirm]")
            agents.require_confirm("exec", rest)
            ok, rec = engine.execute(rest[0], rest[1])
            print(f"{'done' if ok else 'failed'} task {rest[0]} ({rec['attempts']} attempt(s), ${rec['cost_usd']})")
            return 0 if ok else 1
        agents.require_confirm("submit", a)
        tid = engine.submit(a[0], workdir=_caller_dir())  # anything else is the task message
    except (plan.PlanError, interview.InterviewError, ValueError) as e:
        print(f"plan error: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        print(f"Task storage unavailable: {e}", file=sys.stderr)
        return 1
    except (OSError, RedisError) as e:
        print(f"Failed to reach Redis: {e}", file=sys.stderr)
        return 1
    print(f"Task stored in Redis with ID {tid}")
    if os.environ.get("FLOW_EXEC") == "1":  # only the listener sets this: an interactive agent is already doing the task
        ok, rec = engine.execute(tid, a[0])
        return 0 if ok else 1
    return 0
