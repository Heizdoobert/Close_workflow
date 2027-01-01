"""Step 1 of the method, the agent-skills `interview-me` skill as code: find out what the user actually wants before anything is planned.

One agent call per round (read-only: it may read the repo, so it never asks what the code already shows) returns a hypothesis, an honest confidence number and
ONE question with a guess attached. Rounds repeat until confidence >= 95 or FLOW_INTERVIEW_ROUNDS (8, seven things to cover); then it writes a brief. The user confirms the brief, and
only then is the plan drafted (`plan.create(..., brief=...)`), so the plan starts from cleared requirements. What the harness checks: the brief is complete and was
confirmed (`--confirmed`, `y` in the CLI loop). What it cannot check: that a person really answered. The report says how many questions were asked.
"""

import json
import os
import sys

from flow_engine import agents
from flow_engine.method import (
    BRIEF_ITEM,
    BRIEF_ITEMS,
    BRIEF_TEXT,
    UTF8,
    capped,
    clip,
    clip_chars,
    split_more,
)
from flow_engine.planbase import (  # the shared plan primitives (audit C3: leaf module, no plan import)
    PlanError,
    extract_json,
    repo,
)
from flow_engine.secrets import redact

CONFIDENT = 95
DIMS = ("who", "why", "impact", "success", "constraints", "non_goals", "risks")
STATES = ("known", "assumed", "unknown")
ACCEPTED = "(chấp nhận đoán)"  # a qa answer that starts with this was the user accepting a guess, not saying it
NONE = "unknown: not established in the interview"
PROMPT = """You are the interview agent of an automated engineering system (the interview-me method). The user gave a task; before anything is planned you find out what they actually want and what it will really take to get it right, one question at a time. You may read the repository (read-only): never ask the user what the code already shows.
Task: {goal}
Questions already answered (a "(chấp nhận đoán)" answer means the user only accepted your guess: it is NOT confirmed):
{qa}
{wrap}Seven things must be covered before you may be confident. Report each as exactly one word, no explanation: known (the user said it, or the repo shows it), assumed (your guess, the user has not confirmed it) or unknown:
- who: who it is for and who is affected
- why: the underlying problem or root cause behind the request, not the solution they named. Keep asking why until you reach the cause; if they only name a solution, ask what happens today that they want to change
- impact: what else this touches and what must keep working exactly as now (callers, data, users, other systems). Read the repo for this first, then ask only what it cannot show
- success: how they will check it is done
- constraints: binding limits (time, cost, technology, compatibility)
- non_goals: what is explicitly not being done
- risks: what could go wrong, the edge cases, how they would notice and roll back
Reply with ONLY one JSON object, no prose:
{{"hypothesis":"one sentence: what the user actually wants","confidence":0-100,"coverage":{{"who":"known|assumed|unknown","why":"...","impact":"...","success":"...","constraints":"...","non_goals":"...","risks":"..."}},"missing":"what is still unclear (empty when confident)","question":"ONE focused question; empty only when confidence >= {conf}","guess":"your answer to that question and why","brief":null}}
Rules: be honest with the number. Never give {conf} or more while any of the seven is unknown. Ask next about the unknown or assumed one whose answer would change the plan most. Attach a concrete guess to the question (a user reacts faster to a wrong guess). Listen for "should want" answers (buzzwords, convention) and then ask what they would want if they did not have to justify it. Never answer for the user.
When confidence >= {conf}: set question to "" and brief to {{"intent":"what and why","who":"who it is for","why":"the root problem","scope":"what is included","impact":["what else is affected or must not change"],"non_goals":["what is not"],"constraints":["binding limits"],"success":"how the user will know it is done","risks":["what could go wrong and the edge cases"],"assumptions":["things you assumed and the user did not confirm"]}}."""
WRAP = "You have asked enough questions. Do not ask another: set confidence honestly, list every unconfirmed point in brief.assumptions and write the brief now.\n"


class InterviewError(Exception):
    pass


# Audit C3: interview's terminal handoff (drafting the plan) comes through this seam instead of
# importing plan, which would close the interview<->plan cycle. plan installs it at import time;
# the installed callable reads the create global at call time, so monkeypatching plan.create works.
_create_fn = None


def set_create(fn):
    """Install the plan.create callable (plan does this at import time)."""
    global _create_fn
    _create_fn = fn


# No memory recall here: it is searched by words across every project, and a hit from another project made the real-run interview ask about a folder that was not in the task.
def _s(x, n=BRIEF_TEXT):
    return clip_chars(redact(x or ""), n)  # redact first: a key across the cut would no longer match


def _list(x, n=BRIEF_ITEMS):
    items, more = split_more([_s(i, BRIEF_ITEM) for i in (x if isinstance(x, list) else []) if _s(i)])
    return capped(items, n, more)


def brief_problems(b):
    """What is wrong with a brief (empty list = fine)."""
    if not isinstance(b, dict):
        return ["brief is not an object"]
    out = [f"brief.{k} missing or too short" for k, n in (("intent", 20), ("success", 10), ("why", 10)) if len(_s(b.get(k))) < n]
    if not _list(b.get("impact")):
        out.append("brief.impact missing: say what else is affected or must not change (or why nothing is)")
    if not isinstance(b.get("qa", []), list):
        out.append("brief.qa must be a list")
    if not b.get("confirmed"):
        out.append("the user has not confirmed the brief (pass --confirmed only after they said yes)")
    return out


def coverage(c):
    """{dim: known|assumed|unknown}; anything not clearly reported counts as unknown."""
    c = c if isinstance(c, dict) else {}
    # a real model answers "assumed: because ...": read the leading word, anything else is unknown
    return {k: next((x for x in STATES if str(c.get(k)).strip().lower().startswith(x)), "unknown") for k in DIMS}


def clean(b, cost=0.0):
    """The known keys only, cut and redacted, so plan.json stays small and holds no key a user pasted into an answer. The assumptions are completed by code, not by the agent:
    every answer where the user only accepted a guess and every dimension that is not known is listed as unconfirmed."""
    asked = [x for x in b.get("qa", []) if isinstance(x, dict)]
    qa = [{"q": _s(x.get("q"), 300), "a": _s(x.get("a"), 500)} for x in asked[:12]]
    cut = b.get("qa_cut")  # from a brief file: anything but a whole number of 0 or more counts as 0
    qa_cut = (cut if type(cut) is int and cut > 0 else 0) + len(asked[12:])
    cov = coverage(b.get("coverage"))
    extra = [clip_chars(f"user only accepted my guess: {x['q']}", BRIEF_ITEM) for x in qa if x["a"].startswith(ACCEPTED)] + [f"{k} is {v}, not confirmed" for k, v in cov.items() if v != "known"]
    own, more = split_more(_list(b.get("assumptions"), sys.maxsize))
    # 10 of the agent's at most, so the unconfirmed points fit. A count of cut entries says the list was cleaned before: it is kept and counted as it is.
    pool, head = (own, own) if more else (own + extra, own[:10] + extra)
    kept = list(dict.fromkeys(head))[:12]
    more += len(set(pool) - set(kept))
    out = {"intent": _s(b.get("intent")), "who": _s(b.get("who")), "why": _s(b.get("why")), "scope": _s(b.get("scope")), "impact": _list(b.get("impact")), "non_goals": _list(b.get("non_goals")),
           "constraints": _list(b.get("constraints")), "success": _s(b.get("success")), "risks": _list(b.get("risks")), "assumptions": capped(kept, 12, more),
           "coverage": cov, "confidence": max(0, min(100, int(b.get("confidence") or 0))), "qa": qa, "confirmed": True, "cost_usd": round(float(b.get("cost_usd") or cost), 4)}
    return {**out, **({"qa_cut": qa_cut} if qa_cut else {})}


# 5 text fields, 4 lists and the 12 assumptions at their maximum, plus labels: a safety cap that clean() output does not reach
TEXT_CAP = (5 * BRIEF_TEXT + (4 * BRIEF_ITEMS + 12) * (BRIEF_ITEM + 2) + 1000) * UTF8


def text(b, limit=TEXT_CAP):
    """The brief as the planner and the step agents read it: requirements the user confirmed."""
    def j(k):
        return "; ".join(b[k]) or "-"
    t = (f"Requirements the user confirmed (follow them):\nintent: {b['intent']}\nwhy (root problem): {b['why']}\nwho: {b['who'] or '-'}\nscope: {b['scope']}\nimpact (what else is affected, must not change): {j('impact')}\n"
         f"non-goals: {j('non_goals')}\nconstraints: {j('constraints')}\nsuccess: {b['success']}\nrisks and edge cases: {j('risks')}\nnot confirmed, assumed: {j('assumptions')}\n\n")
    return clip(t, limit)


def md(b):
    if not b:
        return []
    return ["Brief (confirmed by the user):", f"- intent: {b['intent'][:140]}", f"- success: {b['success'][:140]}", f"- why: {b['why'][:140]}", f"- impact: {'; '.join(b['impact'])[:140]}", f"- non-goals: {'; '.join(b['non_goals'])[:140] or '-'}", ""]


def report_md(b):
    if not b:
        return ["_Không phỏng vấn: yêu cầu đi thẳng vào plan, không có brief đã xác nhận._"]
    return ([f"**Ý định:** {b['intent']}", f"**Vì sao (vấn đề gốc):** {b['why']}", f"**Cho ai:** {b['who'] or '-'}", f"**Phạm vi:** {b['scope']}", f"**Ảnh hưởng / không được đổi:** {'; '.join(b['impact'])}",
             f"**Rủi ro, trường hợp biên:** {'; '.join(b['risks']) or '-'}", "**Bao phủ 7 mục:** " + ", ".join(f"{k} {v}" for k, v in b["coverage"].items()), f"**Ngoài phạm vi:** {'; '.join(b['non_goals']) or '-'}", f"**Ràng buộc:** {'; '.join(b['constraints']) or '-'}", f"**Thành công là:** {b['success']}",
             f"**Chưa xác nhận, đã giả định:** {'; '.join(b['assumptions']) or '-'}", f"**Độ tự tin khi chốt:** {b['confidence']}% sau {len(b['qa']) + b.get('qa_cut', 0)} câu hỏi"]
            + [f"- hỏi: {x['q']} → đáp: {x['a']}" for x in b["qa"]] + ([f"- [+{b['qa_cut']} more cut]"] if b.get("qa_cut") else []))


def step(goal, qa, chain, wd, rounds=None, trace=None):
    """One round. Returns {"confidence", "hypothesis", "missing", "question", "guess", "brief"} (brief only when confident or out of rounds)."""
    rounds = rounds or int(os.environ.get("FLOW_INTERVIEW_ROUNDS", "8"))
    wrap = len(qa) >= rounds
    qa_txt = "\n".join(f"Q: {x['q']}\nA: {x['a']}" for x in qa) or "(none yet)"
    prompt = PROMPT.format(goal=goal, qa=qa_txt, wrap=WRAP if wrap else "", conf=CONFIDENT)
    cost = 0.0
    for _ in range(2):  # one repair round, like the planner
        res, c, _t = agents.call(chain, prompt, agents.Opts(wd, agents.READ_TOOLS, float(os.environ.get("FLOW_INTERVIEW_USD", "0.10")), 300, prompt_only=True, read_repo=True), trace if trace is not None else [])
        cost += c
        if not res.ok:
            raise InterviewError(f"interview agent failed: {res.error}")
        try:
            r = _parse(res.text, wrap)
            r["cost_usd"] = round(cost, 4)
            return r
        except InterviewError as e:
            prompt += f"\n\nYour previous reply was rejected ({e}). Reply with ONLY the corrected JSON object."
    raise InterviewError("interview agent did not return a usable reply")


def _parse(reply, wrap):
    try:
        o = extract_json(reply)
    except PlanError as e:
        raise InterviewError(str(e))
    try:
        conf = max(0, min(100, int(o.get("confidence"))))
    except (TypeError, ValueError, OverflowError):  # Infinity and 1e999 parse as a float that int() cannot take
        raise InterviewError("confidence must be a number 0-100")
    cov = coverage(o.get("coverage"))
    r = {"confidence": conf, "coverage": cov, "hypothesis": _s(o.get("hypothesis"), 300), "missing": _s(o.get("missing"), 300), "question": _s(o.get("question"), 400), "guess": _s(o.get("guess"), 400), "brief": None}
    unknown = [k for k, v in cov.items() if v == "unknown"]
    if conf >= CONFIDENT and unknown and not wrap:
        raise InterviewError(f"confidence {conf} but {', '.join(unknown)} still unknown: ask about it, or lower the confidence")
    if conf >= CONFIDENT or wrap:
        b = o.get("brief")
        if not isinstance(b, dict) or len(_s(b.get("intent"))) < 20 or len(_s(b.get("success"))) < 10:
            raise InterviewError("confident enough, so brief needs intent and success")
        # out of rounds with a gap: keep the gap visible instead of failing, clean() lists it under the assumptions
        b = {**b, "confidence": conf, "coverage": cov, "why": _s(b.get("why")) if len(_s(b.get("why"))) >= 10 else NONE, "impact": _list(b.get("impact")) or [NONE]}
        r["brief"], r["question"] = b, ""
    elif not r["question"]:
        raise InterviewError(f"confidence {conf} is below {CONFIDENT}, so a question is required")
    return r


def run_cli(goal, model=None, ask=input, out=print):
    """The interactive loop: ask, listen, and once the user confirms the brief, draft the plan. Returns the plan id."""
    wd = repo()
    chain, qa, cost, rounds = agents.chain_from_env(None, model), [], 0.0, int(os.environ.get("FLOW_INTERVIEW_ROUNDS", "8"))
    while True:
        r = step(goal, qa, chain, wd, rounds)
        cost += r["cost_usd"]
        if r["brief"]:
            b = {**r["brief"], "qa": qa, "cost_usd": cost}
            out(f"[{r['confidence']}%] Brief:\n" + "\n".join(report_md(clean({**b, 'confirmed': True}))))
            ans = ""
            while not ans:  # Enter alone is not a yes
                ans = ask("Đúng chưa? [gõ y = đúng, bắt đầu lập plan / gõ chỗ cần sửa] ").strip()
            if ans.lower() in ("y", "yes", "đúng", "dung"):
                if _create_fn is None:
                    raise InterviewError("plan.create is not wired — import flow_engine.plan first (audit C3 seam)")
                return _create_fn(goal, model, brief={**b, "confirmed": True})
            qa.append({"q": "Chỗ nào của brief chưa đúng?", "a": ans})
            rounds += 1  # a correction earns one more round
            continue
        out(f"[{r['confidence']}%] {r['hypothesis']}\nQ: {r['question']}\nGUESS: {r['guess']}")
        ans = ask("> (Enter = chấp nhận đoán, /stop = chốt với giả định hiện có) ").strip()
        if ans == "/stop":
            rounds = len(qa)  # next round must write the brief
            continue
        qa.append({"q": r["question"], "a": ans or f"{ACCEPTED} {r['guess']}"})


def main_step(goal, qa_file=None, model=None):
    """For agents without a terminal: one round as JSON on stdout. The agent asks the user, appends {q, a} to the qa file and calls again."""
    qa = json.loads(open(qa_file, encoding="utf-8").read()) if qa_file and os.path.exists(qa_file) else []
    r = step(goal, qa, agents.chain_from_env(None, model), repo())
    if r["brief"]:
        r["brief"] = {**r["brief"], "qa": qa, "cost_usd": r["cost_usd"]}
    print(json.dumps(r, ensure_ascii=False))
    return 0


def tty():
    return sys.stdin.isatty()
