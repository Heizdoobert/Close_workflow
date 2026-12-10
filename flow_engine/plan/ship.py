"""Integration, audit passes, SHIP verdict, report.md/json, STATUS.md."""

import json
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flow_engine import agents, audit, claims, claims_llm, cost, gate, interview, method
from flow_engine.cost import TokenCounter
from flow_engine.secrets import redact, redact_obj, redact_shapes

from .budget import TOKEN_SPENT
from .execute import accept
from .journal import _attempt_failure, _gate_line
from .lifecycle import WHERE_LIMIT, PlanError, _atomic, extract_json, git, load, plans_dir
from . import execute as _ex


def _accept(step, wt):
    """Call accept through the package namespace, so patching plan.accept (tests, callers) still takes effect."""
    pkg = sys.modules.get("flow_engine.plan")
    fn = getattr(pkg, "accept", None) if pkg else None
    return (fn or accept)(step, wt)


def integrate(ctx):
    """Re-run every merged step's acceptance on the merged tree."""
    checks = []
    for s in ctx.plan["steps"]:
        if ctx.state["steps"][s["id"]]["status"] == "done" and s["acceptance"]:
            checks.append({"step": s["id"], **_accept(s, str(ctx.plan_wt))})
    g = gate.run_gates(str(ctx.plan_wt))
    return {"ok": all(c["ok"] for c in checks) and g["ok"], "acceptance": checks, "gates": _gate_line(g), "head": git(ctx.plan_wt, "rev-parse", "--short", "HEAD").stdout.strip()}


def plan_audit(ctx, kind):
    """Steps security-hardening and code-verify over everything the plan changed (0 tokens)."""
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    added = gate._added_lines(wt, base)
    if kind == "security":
        r = audit.hardening(added, gate._changed_names(wt, base))
    else:
        r = audit.verify(wt, added, {f for s in ctx.plan["steps"] for f in s["files"]}, gate._deleted(wt, base))
    return {"status": "ok", "hard": r["hard"][:15], "soft": r["soft"][:15], "n_hard": len(r["hard"]), "n_soft": len(r["soft"])}


def _tokens_out(ctx):
    """True when a token budget is on and nothing is left of it."""
    left = ctx.tokens_left()
    return left is not None and left <= 0


def _json_call(ctx, chain, prompt, opts, role):
    """One agent call that must answer with a JSON object."""
    err = ""
    for attempt in (0, 1):
        res, cost, tok = agents.call(chain, prompt + ("\n\nYour previous reply was not a JSON object. Reply with the JSON object only, no prose, no code fence." if attempt else ""), opts, [])
        ctx.add_cost(cost, tok, role=role, backend=res.backend)
        if not res.ok:
            raise PlanError(redact(res.error)[:200])
        try:
            return extract_json(res.text)
        except PlanError as e:
            err = f"{e}; reply tail: {redact(res.text)[-300:]!r}"
    raise PlanError(err)


def _facts(ctx):
    return redact(method.scout_text((ctx.state.get("scout") or {}).get("facts") or []))


def scout_pass(ctx):
    """The hands for the head: one read-only pass gathering quoted facts for review and SHIP."""
    if os.environ.get("FLOW_SCOUT", "1") != "1" or ctx.explorer_chain[:1] == ctx.chain[:1]:
        return {"status": "off"}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_SCOUT_USD", "0.10")), ctx.free())
    if cap < 0.02:
        return {"status": "not_run", "error": "plan budget used up"}
    if _tokens_out(ctx):
        return {"status": "not_run", "error": TOKEN_SPENT}
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    changed = git(wt, "diff", "--name-only", f"{base}..HEAD").stdout.splitlines()
    res, cost, tok = agents.call(ctx.explorer_chain, method.scout_prompt(ctx.plan["goal"], (ctx.plan.get("analysis") or {}).get("spec", ""), changed), agents.Opts(wt, agents.READ_TOOLS, cap, 300), [])
    ctx.add_cost(cost, tok, role="scout", backend=res.backend)
    if not res.ok:
        return {"status": "not_run", "error": redact(res.error)[:200]}
    try:
        return method.parse_scout(extract_json(res.text), wt)
    except PlanError as e:
        return {"status": "not_run", "error": f"scout reply unusable: {e}"[:200]}


def review_pass(ctx):
    """Steps 10-11: one read-only agent call over the merged diff. Advisory."""
    if os.environ.get("FLOW_REVIEW", "1") != "1":
        return {"status": "off"}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_REVIEW_USD", "0.15")), ctx.free())
    if cap < 0.02:
        return {"status": "not_run", "error": "plan budget used up"}
    if _tokens_out(ctx):
        return {"status": "not_run", "error": TOKEN_SPENT}
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    changed = git(wt, "diff", "--name-only", f"{base}..HEAD").stdout.splitlines()
    diff = method.cap_diff(redact_shapes(git(wt, "diff", f"{base}..HEAD").stdout), int(os.environ.get("FLOW_REVIEW_BYTES", "30000")))
    try:
        data = _json_call(ctx, ctx.chain, method.review_prompt(ctx.plan["goal"], (ctx.plan.get("analysis") or {}).get("spec", ""), changed, diff, _facts(ctx)),
                          agents.Opts(wt, agents.READ_TOOLS, cap, 300, prompt_only=True, token_cap=ctx.token_cap()), "review")
        return method.parse_review(data, set(changed))
    except PlanError as e:
        return {"status": "not_run", "error": f"review reply unusable: {e}"[:500]}


def _claims_text(ctx):
    lines = [f"[{sid}] {ev.get('status')}: {ev.get('summary') or ev.get('error') or '(không chạy)'}" for sid, ev in ctx.state["steps"].items()]
    return redact("\n".join(lines + [f"integration: {'OK' if (ctx.state.get('integration') or {}).get('ok') else 'FAIL'}"]))


def _accept_at(ctx, step, sha):
    if not sha:
        return {"cmd": step["acceptance"], "ok": False, "rc": None, "tail": "no commit to check"}
    tmp = ctx.d / "claims-wt" / step["id"]
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with ctx.glock:
        git(ctx.repo, "worktree", "remove", "--force", str(tmp), check=False)
        git(ctx.repo, "worktree", "add", "-q", "--detach", str(tmp), sha)
    try:
        return _accept(step, str(tmp))
    finally:
        with ctx.glock:
            git(ctx.repo, "worktree", "remove", "--force", str(tmp), check=False)
        shutil.rmtree(tmp, ignore_errors=True)


def run_claims(ctx):
    """Claims check once after integration and before SHIP. Advisory."""
    if os.environ.get("FLOW_CLAIMS", "1") != "1":
        return {"status": "off"}
    analysis = ctx.plan.get("analysis")
    if not analysis or not (ctx.d / "analysis.md").exists():
        return {"status": "skipped", "reason": "plan không có analysis (plan cũ)"}
    wt = str(ctx.plan_wt)
    claimed = {sid: ev.get("claimed") for sid, ev in ctx.state["steps"].items()}
    mc = claims.machine_check(ctx.plan, ctx.state, lambda step, _wt: _accept_at(ctx, step, ctx.state["steps"][step["id"]].get("commit")), wt, claimed)
    mc["blockers"] += ["claims: " + p for p in claims.check_research(analysis, wt)] + claims.check_analysis(ctx.d, ctx.state, analysis)
    mc["ok"] = not mc["blockers"]
    if not (ctx.state.get("integration") or {}).get("ok"):
        return {"status": "partial", "machine": mc, "blockers": mc["blockers"]}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_CLAIMS_USD", "0.2")), ctx.free())
    if cap < 0.02:
        llm = {"status": "not_run", "error": "plan budget used up"}
    else:
        llm = claims_llm.review(ctx.chain, claims.analysis_text(analysis), _claims_text(ctx), mc["rows"], cap,
                                lambda chain, p, c: agents.call(chain, p, agents.Opts(wt, agents.READ_TOOLS, c, 300), []), wt=wt)
        ctx.add_cost(llm.get("cost", 0), llm.get("tokens") or {})
    return {"status": "ok", "machine": mc, "llm": llm, "blockers": mc["blockers"]}


def _claims_for_decide(st):
    c = st.get("claims")
    if not c or c.get("status") in ("off", "skipped"):
        return None
    if c.get("status") == "not_run":
        return {"blockers": [], "llm": {"status": "not_run", "error": c.get("error", "")}}
    return {"blockers": c.get("blockers") or [], "llm": c.get("llm") or {}}


def ship_pass(ctx):
    """Step 13 (the /ship command): three read-only personas, merged by code into GO/NO-GO. Advisory."""
    if os.environ.get("FLOW_SHIP", "1") != "1":
        return {"decision": "off"}
    wt, base, st = str(ctx.plan_wt), ctx.plan["base"], ctx.state
    changed = git(wt, "diff", "--name-only", "--no-renames", f"{base}..HEAD").stdout.splitlines()
    nums = [l.split("\t")[:2] for l in git(wt, "diff", "--numstat", "--no-renames", f"{base}..HEAD").stdout.splitlines()]
    lines = sum(int(a) + int(b) for a, b in nums if a.isdigit() and b.isdigit())
    full = git(wt, "diff", f"{base}..HEAD").stdout
    small = method.is_small(changed, lines, full)
    head = git(wt, "rev-parse", "--short", "HEAD").stdout.strip()
    healthy = all(e["status"] == "done" for e in st["steps"].values()) and bool((st.get("integration") or {}).get("ok"))
    personas = {}
    if healthy and not small:
        diff = method.cap_diff(redact_shapes(full), int(os.environ.get("FLOW_SHIP_BYTES", "20000")))
        with ctx.slock:
            cap = min(float(os.environ.get("FLOW_SHIP_USD", "0.08")), ctx.free() / 3)
        spec, facts = (ctx.plan.get("analysis") or {}).get("spec", ""), _facts(ctx)

        def one(name):
            if cap < 0.02:
                return {"status": "not_run", "error": "plan budget used up"}
            if _tokens_out(ctx):
                return {"status": "not_run", "error": TOKEN_SPENT}
            try:
                data = _json_call(ctx, ctx.chain, method.persona_prompt(name, ctx.plan["goal"], spec, changed, diff, facts),
                                  agents.Opts(wt, agents.READ_TOOLS, cap, 300, prompt_only=True, token_cap=ctx.token_cap(parts=len(method.PERSONAS))), f"ship:{name}")
                return method.parse_persona(name, data, set(changed))
            except Exception as e:
                return {"status": "not_run", "error": f"{type(e).__name__}: {e}"[:500]}
        with ThreadPoolExecutor(len(method.PERSONAS)) as pool:
            personas = dict(zip(method.PERSONAS, pool.map(one, method.PERSONAS)))
    verdict = method.decide(ctx.plan, st, personas, changed, small, st.get("review"), claims=_claims_for_decide(st))
    trig = (personas.get("code-reviewer") or {}).get("rollback_triggers", [])
    return {**verdict, "small": small, "personas": personas, "rollback": method.rollback(ctx.pid, base, head, changed, trig)}


def _token_md(st):
    s = cost.token_summary(st)
    per = {}
    for c in st.get("calls", []):
        b = c.get("backend") or "(không rõ)"
        per[b] = per.get(b, 0) + TokenCounter(c).billable_tokens()
    L = ["", "## Token tổng", "", f"- billable (input + ghi cache + output + suy nghĩ{' + đọc cache' if os.environ.get('FLOW_BUDGET_CACHE_READ') == '1' else ''}): {s['billable']}",
         f"- đọc cache: {s['cache_read']}"]
    L += [f"- backend `{b}`: {n}" for b, n in per.items()]
    if s["budget"]:
        L += [f"- ngân sách: {s['budget']} token, còn {s['left']}, đã dùng {100 * s['billable'] / s['budget']:.1f}%"]
    return L


def report(pid):
    """Write report.md/json: per step what was done, which files, why, and the evidence the harness itself collected."""
    d, plan, st = load(pid)
    steps = {s["id"]: s for s in plan["steps"]}
    L = [f"# Báo cáo kế hoạch {pid}: {st['status'].upper()}", "", f"- Mục tiêu: {plan['goal']}", f"- Branch để review: `flow/{pid}` (base `{plan['base'][:10]}`)",
         f"- Model/backend: {st.get('parent_model') or 'default'} | chain thực tế: {sorted({v.get('backend', '') for v in st['steps'].values() if v.get('backend')})}",
         f"- Chi phí: ${st.get('cost_usd', 0) + st.get('plan_cost_usd', 0):.4f} | thời gian: {st.get('duration_s', '?')}s | plan hash `{st.get('plan_hash', '')}`", ""]
    pt = [e for e in st.get("plan_trace", []) if e["action"] != "done"]
    L += [f"- Lập kế hoạch bởi: {[e['backend'] for e in st.get('plan_trace', []) if e['action'] == 'done']}"] + [f"  - API {e['backend']} lần {e['attempt']}: {e['error'][:120]} → {e['action']}" for e in pt]
    L += ["", "## Làm rõ yêu cầu (phỏng vấn)", ""] + interview.report_md(plan.get("brief"))
    L += ["", "## Phân tích (nghiên cứu, nguyên nhân gốc, cách làm, cách sửa, phạm vi ảnh hưởng, spec)", ""] + method.report_md(plan.get("analysis"))
    L += ["", "## Độ phủ 16 bước", "", "| # | Bước | Kết quả | Bằng chứng |", "|---|---|---|---|"] + [f"| {n} | {name} | {s} | {ev} |" for n, name, s, ev in method.coverage(plan, st)]
    L += ["", "| Bước | Trạng thái | File | Lần thử | Retry/fallback API |", "|---|---|---|---|---|"]
    for sid, ev in st["steps"].items():
        api = [e for e in ev.get("api", []) if e["action"] != "done"]
        L.append(f"| {sid} {steps[sid]['title']} | {ev['status']} | {len(ev.get('files', []))} | {len(ev.get('attempts', []))} | {len(api)} |")
    for sid, ev in st["steps"].items():
        s = steps[sid]
        L += ["", f"## [{sid}] {s['title']}: {ev['status']}", f"**Việc làm:** {ev.get('summary') or ev.get('error') or '(không chạy)'}", "", "**File:**"]
        L += [f"- `{f['status']}` {f['path']} (+{f['added']} -{f['removed']})" for f in ev.get("files", [])] or ["- (không có thay đổi đã merge)"]
        L += [f"- chưa commit trong worktree `{ev.get('worktree')}`: {u}" for u in ev.get("uncommitted", [])]
        if ev.get("outside_plan"):
            L.append(f"- CẢNH BÁO ngoài kế hoạch: {', '.join(ev['outside_plan'])}")
        L += ["", f"**Lý do:** {s['reason']}", "", "**Bằng chứng:**"]
        if ev.get("commit"):
            L.append(f"- commit `{ev['commit']}` merged vào `flow/{pid}`")
        for a in ev.get("attempts", []):
            if "agent_error" in a:
                L.append(f"- lần {a['n']}: agent lỗi: {a['agent_error']}")
            else:
                ac = a["acceptance"]
                L.append(f"- lần {a['n']}: gates [{a['gates']}]; acceptance `{ac['cmd'] or 'none'}` rc={ac.get('rc')} {'OK' if ac['ok'] else 'FAIL'}" + (f"\n  ```\n  {ac.get('tail', '')[-300:]}\n  ```" if ac.get("tail") else ""))
        for e in ev.get("api", []):
            if e["action"] != "done":
                L.append(f"- API {e['backend']} lần {e['attempt']}: {e['error'][:120]} → {e['action']}")
        for r in ev.get("rescues", []):
            L.append(f"- cứu: {r}")
        if ev.get("recipe_used"):
            L.append(f"- reflection: dùng recipe cũ `flow-gate:{ev['recipe_used']}` ở lần thử lại")
        if ev.get("recipe_recorded"):
            L.append(f"- reflection: đã ghi recipe `flow-gate:{ev['recipe_recorded']}`")
        if ev.get("attempts"):
            flags = [f"attempts {len(ev['attempts'])}"] + (["stuck"] if ev.get("stuck") else []) + ([f"drift: {', '.join(ev['drift'])}"] if ev.get("drift") else [])
            L.append("- reflection: " + " | ".join(flags))
        if ev.get("reflection"):
            L.append(f"- {ev['reflection']}")
        if ev.get("error"):
            L.append(f"- lỗi: {ev['error']}")
    integ = st.get("integration")
    if integ:
        L += ["", "## Kiểm tra tích hợp (chạy lại trên branch đã merge)", f"- kết quả: {'OK' if integ['ok'] else 'FAIL'}; gates [{integ['gates']}]; head `{integ['head']}`"]
        L += [f"- `{c['cmd']}` ({c['step']}) rc={c.get('rc')} {'OK' if c['ok'] else 'FAIL'}" for c in integ["acceptance"]]
    L += method.audit_md("Security hardening (quét mẫu code nguy hiểm trên toàn bộ diff)", st.get("security"))
    rv = st.get("review") or {}
    if rv.get("status") == "ok":
        L += ["", "## Review và tinh gọn (agent đọc diff đã merge; chỉ để tham khảo, không tự sửa)"]
        L += [f"- [{r['severity']}] `{r['file']}:{r['line']}` {r['problem']} → {r['fix']}" for r in rv["review"]] or ["- review: không có phát hiện"]
        L += [f"- tinh gọn: `{x['file']}` {x['what']}" for x in rv["simplify"]]
        L += [f"- edge case đã xét: {'; '.join(rv['edge_cases'])}"] if rv["edge_cases"] else []
        L += [f"- bỏ {rv['dropped']} phát hiện không trỏ vào file trong diff"] if rv.get("dropped") else []
    L += method.audit_md("Code verify (chống code ẩu trên toàn bộ diff)", st.get("verify"))
    cl = st.get("claims") or {}
    if cl and cl.get("status") != "off":
        L += ["", "## Kiểm tra đối chiếu (báo cáo agent so với analysis và chạy lại acceptance)"]
        if cl.get("status") in ("ok", "partial"):
            mc, llm = cl.get("machine") or {}, cl.get("llm") or {}
            L += [f"- bước {r['step']}: khai {r['claimed'] or 'không khai'}, chạy lại {'PASS' if r['actual'] else 'FAIL'}" for r in mc.get("rows", [])]
            L += [f"- chặn: {b}" for b in cl.get("blockers") or []] or ["- chặn: không có"]
            L += [f"- [{f['verdict']}] {f['item']} — {f['evidence']}" for f in llm.get("findings", [])]
            L += [f"- lượt LLM đối chiếu: {llm.get('status', 'không chạy (plan chưa tích hợp)')}" + (f" ({llm['error']})" if llm.get("error") else "")]
        else:
            L += [f"- {cl.get('status')}: {cl.get('reason') or cl.get('error') or ''}"]
    L += [""] + method.ship_md(st.get("ship") or {})
    agg = {}
    for c in st.get("calls", []):
        a = agg.setdefault((c["role"].split(":")[0], c["backend"]), [0, 0, 0, 0, 0])
        for i, v in enumerate((1, c.get("input_tokens", 0), c.get("cache_read", 0), c.get("output_tokens", 0), c.get("thinking", 0))):
            a[i] += v
    if agg:
        L += ["", "## Token theo vai trò", "", "| Vai trò | Backend | Lượt | Input | Cache đọc | Output | Suy nghĩ |", "|---|---|---|---|---|---|---|"]
        L += [f"| {r} | {b} | {a[0]} | {a[1]} | {a[2]} | {a[3]} | {a[4]} |" for (r, b), a in agg.items()]
    L += _token_md(st)
    L += ["", "## Cách review", f"- `git diff {plan['base'][:10]}..flow/{pid}` xem toàn bộ thay đổi", f"- `git merge flow/{pid}` khi đồng ý; `git worktree remove plans/{pid}/wt/_plan` để dọn"]
    (d / "report.md").write_text(redact("\n".join(L) + "\n"), encoding="utf-8")
    _atomic(d / "report.json", json.dumps(redact_obj({"plan": plan, "state": st}), indent=2, ensure_ascii=False))
    return d / "report.md"


def _next_action(pid, st, d):
    if st == "awaiting_approval":
        return f"flow-task approve {pid}  (or edit plans/{pid}/plan.json first)"
    if st in ("approved", "running"):
        return f"wait; check with flow-task status {pid}"
    if st in ("failed", "partial"):
        return f"flow-task retry {pid}  (merged steps stay, failed ones run again)"
    if st == "done":
        return f"review flow/{pid}; report: {d / 'report.md'} (ship: see its 'Quyết định SHIP')"
    return f"none (plan is {st})"


def where_text(pid, plan_, state, d, limit=WHERE_LIMIT):
    """Where a plan stands, one step per line and one Next action."""
    st = state["status"]
    head = [f"Plan {pid}: {st}  branch flow/{pid}", f"Goal: {' '.join(plan_['goal'].split())[:200]}"]
    steps = []
    for s in plan_["steps"]:
        ev = state["steps"].get(s["id"], {})
        why = ev.get("error", "") if ev.get("stuck") else (_attempt_failure(ev) or ev.get("error", ""))
        why = " ".join(why.split())[:80]
        steps.append(f"{s['id']} {ev.get('status', 'pending')} {len(ev.get('attempts', []))} {why}".rstrip())
    nxt = f"Next: {_next_action(pid, st, d)}"
    budget = limit - len(nxt.encode("utf-8")) - 8
    out, used = [], 0
    for line in head + steps:
        size = len(line.encode("utf-8")) + 1
        if used + size > budget:
            out.append("...")
            break
        out.append(line)
        used += size
    return "\n".join(out + [nxt])


def latest_here():
    """Newest plan of the caller's repo."""
    from .lifecycle import repo
    here = os.path.realpath(repo())
    for sf in sorted(plans_dir().glob("*/state.json"), reverse=True):
        try:
            p = json.loads((sf.parent / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if p.get("repo") and os.path.realpath(p["repo"]) == here:
            return sf.parent.name
    raise PlanError('no plan for this repo yet; start one with: flow-task plan "<goal>"')


def where(pid=None):
    """`flow-task where`: the given plan, else the newest plan of the caller's repo."""
    pid = pid or latest_here()
    d, plan_, state = load(pid)
    return where_text(pid, plan_, state, d)


def write_status(pid):
    """STATUS.md next to state.json: the `where` text."""
    d, plan_, state = load(pid)
    try:
        _atomic(d / "STATUS.md", where_text(pid, plan_, state, d))
    except OSError:
        pass


__all__ = [
    "integrate", "plan_audit", "_tokens_out", "_json_call", "_facts", "scout_pass", "review_pass",
    "_claims_text", "_accept_at", "run_claims", "_claims_for_decide", "ship_pass", "_token_md",
    "report", "_next_action", "where_text", "latest_here", "where", "write_status",
]
