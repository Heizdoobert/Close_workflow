"""The 16-step working method, as far as code can hold it.

 1 interview (interview.py)  -> `brief` of plan.json, confirmed by the user
 2 research  3 why (root cause)  4 how (approach + rejected alternatives)  5 fix  6 blast radius  7 spec  -> `analysis` block of plan.json
 8 plan  9 build  10 test            -> plan.py steps, gate.py, acceptance
 11 security hardening, 14 code-verify -> audit.py: per-step gates and one scan of the whole diff
 12 review, 13 simplify              -> one read-only agent call over the merged diff
 15 report                           -> report.md with a coverage table
 16 ship (the agent-skills /ship): three read-only personas in parallel (code-reviewer, security-auditor, test-engineer), merged by code into GO / NO-GO + rollback plan

What the harness checks itself: research cites files that exist at the base commit, every analysis field is present, a step may not delete, rename
or orphan anything it did not declare (gate.blast_radius), review findings must point at files that are in the diff. What it cannot check: that the
root cause or the spec is true. The coverage table says which is which.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from flow_engine.claims import inside_root, verified_line

TEXT_MIN = 20
SHAPE = ('"analysis":{"research":[{"file":"path of a tracked file in the repo (not under .git)","finding":"what you learned there"}],"root_cause":"why the problem or need exists",'
         '"approach":"how it can be done","alternatives":[{"option":"another way","rejected_because":"why not"}],"fix":"the chosen solution and why it is the best",'
         '"blast_radius":{"affected":["paths or modules that call or depend on what changes"],"risks":"what could break and how the plan avoids it"},'
         '"spec":"detailed technical spec: behaviour, interfaces, edge cases"}')
RULES = ("Work in this order: 1 research the repo (cite real files in analysis.research), 2 find the root cause, 3 how it can be done (approach, and at least one "
         "rejected alternative), 4 the chosen fix, 5 blast radius (what calls or depends on what you change: no existing path or public name may change unless a "
         "step lists it in its files), 6 spec. Then 7 plan the steps.")
SIMPLE = ("root_cause", "approach", "fix", "spec")
CUT = 1500
MARK = " [cut]"
UTF8 = 4  # most bytes one character takes (Vietnamese: up to 3); source limits count characters, clip() counts bytes
BRIEF_TEXT, BRIEF_ITEM, BRIEF_ITEMS = 600, 200, 6  # what interview.clean stores: characters of a text field, of a list item, items in a list
AFFECTED = 800  # bytes of the affected list in a step brief
MORE = re.compile(r"\[\+(\d+) more cut\]")  # the last entry of a list that was cut by count


def _more(n: int) -> str:
    return f"[+{n} more cut]"


def split_more(items: list[Any]) -> tuple[list[Any], int]:
    """(the entries, how many were cut) of a stored list."""
    m = MORE.fullmatch(str(items[-1])) if items else None
    return (items[:-1], int(m[1])) if m else (items, 0)


def capped(items: list[Any], n: int, more: int = 0) -> list[Any]:
    """The first n entries, then one that says how many are missing (`more` = already missing)."""
    more += max(0, len(items) - n)
    return items[:n] + ([_more(more)] if more else [])


def _s(x: Any, n: int = CUT) -> str:
    return str(x or "").strip()[:n]


def clip_chars(x: Any, n: int = CUT) -> str:
    """_s that says so: a longer value ends in MARK, within n characters."""
    s = str(x or "").strip()
    return s if len(s) <= n else s[:n - len(MARK)] + MARK


def research_path(x: Any) -> str:
    """The file part of a research entry: no leading ./ and no trailing :line (planners write file:line). clean() stores this form, so the SHIP check reads the same path."""
    return re.sub(r":\d+$", "", re.sub(r"^\./", "", _s(x)))


def _tracked(r: dict[str, Any], has_file: Callable[[str], bool]) -> bool:
    """A research entry cites a tracked file of the repo: not under .git (the worktree's .git is a file, and git keeps no .git path in a tree) and has_file says it exists at the base commit."""
    f = research_path(r.get("file"))
    return bool(f) and ".git" not in re.split(r"[/\\]", f) and has_file(f)


def problems(a: Any, has_file: Callable[[str], bool]) -> list[str]:
    """What is missing or weak in an analysis block (empty list = fine). has_file(path) says whether a cited file exists at the base commit."""
    if not isinstance(a, dict):
        return ["analysis block missing (research, root_cause, approach, alternatives, fix, blast_radius, spec)"]
    out = [f"analysis.{k} missing or shorter than {TEXT_MIN} chars" for k in SIMPLE if len(_s(a.get(k))) < TEXT_MIN]
    rs = [r for r in (a.get("research") or []) if isinstance(r, dict)]
    bad = [_s(r.get("file"), 80) for r in rs if not _tracked(r, has_file)]  # every entry counts: one bad path is a re-ask, not a silent pass
    if bad:
        out.append("analysis.research must cite tracked files of the repo (not under .git): " + ", ".join(bad[:3]))
    if not any(len(_s(r.get("finding"))) >= 10 and _tracked(r, has_file) for r in rs):
        out.append("analysis.research needs at least one {file, finding} where the file exists in the repo: " + (f"not found: {[_s(r.get('file'), 80) for r in rs][:3]}" if rs else "none given"))
    if not any(isinstance(x, dict) and _s(x.get("option")) and _s(x.get("rejected_because")) for x in (a.get("alternatives") or [])):
        out.append("analysis.alternatives needs at least one {option, rejected_because}")
    b = a.get("blast_radius")
    if not isinstance(b, dict) or not isinstance(b.get("affected"), list) or len(_s(b.get("risks"))) < 10:
        out.append("analysis.blast_radius needs affected (list, may be empty for brand-new files) and risks (text)")
    return out


def _note_cut(rows: list[dict[str, str]], total: int, key: str) -> list[dict[str, str]]:
    """Say on the text of the last kept row how many rows are missing: a row of its own would be read as a file or an option."""
    if total > len(rows):
        note = f" {_more(total - len(rows))}"
        rows[-1][key] = rows[-1][key][:300 - len(note)] + note
    return rows


def clean(a: Any) -> dict[str, Any]:
    """Only the known keys, strings cut, so plan.json stays small and predictable."""
    b = a["blast_radius"]
    rs, alts = ([x for x in a[k] if isinstance(x, dict)] for k in ("research", "alternatives"))
    hit = [clip_chars(x, 200) for x in b["affected"]]
    return {"research": _note_cut([{"file": research_path(_s(r.get("file"), 200)), "finding": _s(r.get("finding"), 300)} for r in rs[:8]], len(rs), "finding"),
            **{k: clip_chars(a.get(k)) for k in SIMPLE},
            "alternatives": _note_cut([{"option": _s(x.get("option"), 300), "rejected_because": _s(x.get("rejected_because"), 300)} for x in alts[:5]], len(alts), "rejected_because"),
            "blast_radius": {"affected": capped(hit, 12 if len(hit) <= 12 else 11), "risks": clip_chars(b.get("risks"), 500)}}


def _as_list(x: Any) -> list[Any]:
    """An optional list field: anything else (a number, a string) is ignored, never iterated."""
    return x if isinstance(x, list) else []


def _cut(text: str, n: int) -> str:
    return text.encode()[:n].decode(errors="ignore")


def clip(text: str, n: int) -> str:
    """_cut that says so: longer text ends in MARK, within n bytes."""
    return text if len(text.encode()) <= n else _cut(text, max(0, n - len(MARK))) + MARK


def brief(a: Any, limit: int = 2 * CUT * UTF8 + AFFECTED + 200) -> str:  # fix + spec + affected + labels
    """What each step agent is told of the analysis: the chosen approach, the blast radius and the spec, within `limit` bytes."""
    if not a:
        return ""
    affected, more = split_more(a["blast_radius"]["affected"])  # the count stays outside the byte cap
    t = (f"Plan analysis (follow it):\nfix: {clip(a['fix'], CUT * UTF8)}\naffected, must keep working: {clip('; '.join(affected) or 'nothing existing', AFFECTED)}{f'; {_more(more)}' if more else ''}\n"
         f"spec: {clip(a['spec'], CUT * UTF8)}\n")
    return clip(t, max(0, limit - 1)) + "\n"  # the newline is part of the limit


def md(a: Any, each: int = 120) -> list[str]:
    """Compact form for plan.md (the full text stays in plan.json)."""
    if not a:
        return []
    return ["Analysis (full text in plan.json):", f"- research: {', '.join(r['file'] for r in a['research'])}", f"- root cause: {_cut(a['root_cause'], each)}",
            f"- approach: {_cut(a['approach'], each)} | rejected: {_cut('; '.join(x['option'] for x in a['alternatives']), each)}", f"- fix: {_cut(a['fix'], each)}",
            f"- blast radius: {_cut('; '.join(a['blast_radius']['affected']) or '-', each)} | risks: {_cut(a['blast_radius']['risks'], each)}", f"- spec: {_cut(a['spec'], each)}", ""]


def report_md(a: Any) -> list[str]:
    """The analysis in full, for the top of report.md (Vietnamese labels like the rest of the report)."""
    if not a:
        return ["_Plan này không có khối analysis (plan cũ hoặc viết tay): bước 1-6 không được kiểm._"]
    return (["**1. Nghiên cứu (file có thật ở base commit):**"] + [f"- `{r['file']}`: {r['finding']}" for r in a["research"]]
            + [f"**2. Nguyên nhân gốc:** {a['root_cause']}", f"**3. Cách làm:** {a['approach']}", "Đã loại: " + "; ".join(f"{x['option']} ({x['rejected_because']})" for x in a["alternatives"]),
               f"**4. Cách sửa chọn:** {a['fix']}", f"**5. Phạm vi ảnh hưởng:** {'; '.join(a['blast_radius']['affected']) or '(chỉ file mới)'} | rủi ro: {a['blast_radius']['risks']}",
               f"**6. Spec:** {a['spec']}"])


FILE_CUT = "... (rest of this file not shown)\n"
NAME, NAMES = 120, 1000  # bytes of one file name, and of the list of cut files in the final note


def _file_name(part: str) -> str:
    """The path of one file's diff. An agent chose it: printable characters only, NAME bytes at most."""
    head = part.split("\n", 1)[0].removeprefix("diff --git ")
    m = re.search(r' "?b/(.*?)"?$', head)
    return clip("".join(c if c.isprintable() else "?" for c in (m.group(1) if m else head)), NAME)


def _fit(names: list[str], limit: int) -> list[str]:
    """The first names that fit in `limit` bytes, two bytes each for the separator."""
    out: list[str] = []
    for n in names:
        limit -= len(n.encode()) + 2
        if limit < 0:
            break
        out.append(n)
    return out


def _head_lines(text: str, limit: int) -> list[str]:
    """The leading whole lines of `text` within `limit` bytes."""
    out, size = [], 0
    for line in text.split("\n"):
        size += len(line.encode()) + 1
        if size > limit:
            break
        out.append(line)
    return out


def cap_diff(diff: str, limit: int) -> str:
    """Cut a diff at line boundaries under `limit` bytes, saying so. With several files, the small ones stay whole and the others share the rest,
    so none vanishes unnamed. The result is at most `limit` bytes plus a note of bounded size."""
    if len(diff.encode()) <= limit:
        return diff
    note = f"... (diff cut at {limit} bytes: judge only the part shown and say what is unseen"
    parts = [p for p in re.split(r"(?m)^(?=diff --git )", diff) if p]  # only at the start of a line: content lines begin with +, - or a space
    if len(parts) < 2:
        return "\n".join(_head_lines("\n".join(diff.splitlines()), limit)) + "\n" + note + ")"
    sizes = [len(p.encode()) for p in parts]
    order = sorted(range(len(parts)), key=sizes.__getitem__)
    left, share, cut = limit, 0, set[int]()
    for done, i in enumerate(order):  # smallest first: what a small file does not use of its share goes to the larger ones
        share = left // (len(parts) - done)
        if sizes[i] > share:
            cut = set(order[done:])
            break
        left -= sizes[i]
    names = [_file_name(p) for p in parts]
    if any(share < len(parts[i].split("\n", 1)[0].encode()) + 1 + len(FILE_CUT) for i in cut):  # not even the headers fit: list the files
        shown = _fit(names, limit)
        return "".join(n + "\n" for n in shown) + f"{note}; no diff of the {len(names)} changed files fits, {len(shown)} are named above, {len(names) - len(shown)} are not)"
    out = "".join("".join(line + "\n" for line in _head_lines(p, share - len(FILE_CUT))) + FILE_CUT if i in cut else p for i, p in enumerate(parts))
    lost = [n for i, n in enumerate(names) if i in cut]
    shown = _fit(lost, NAMES)
    more = f" and {len(lost) - len(shown)} more" if len(shown) < len(lost) else ""
    return out + ("" if out.endswith("\n") else "\n") + f"{note}; files cut: {', '.join(shown)}{more})"


def scout_prompt(goal: str, spec: str, changed: Iterable[str]) -> str:
    return ("You are the scout of an automated engineering system. Read-only: do not edit anything. The merged result of a plan is in your current directory.\n"
            "Reviewers who decide whether to ship will rely on what you gather, so they do not have to read the repository again. Gather facts, do not judge.\n"
            f"Goal: {goal}\nSpec: {clip(spec, CUT * UTF8)}\nChanged files: {', '.join(changed)}\n\n"
            "Read every changed file and its tests. Collect up to 12 facts: for each public function or branch that changed, where it is called from, which test "
            "exercises it (or that none does), how error paths and edge cases of the spec are handled, anything touching input validation, files, processes or secrets.\n"
            'Reply with ONLY one JSON object: {"facts":[{"file":"path","line":0,"quote":"one line copied exactly from that file","note":"what this line shows"}]}\n'
            "A fact whose quote is not found verbatim in the file is thrown away. To say something is missing, quote the line where it would be expected.")


def map_prompt(goal: str) -> str:
    return ("You are the scout of an automated engineering system. Read-only: do not edit anything. The repository is in your current directory.\n"
            "The planner who must plan this goal will rely on what you gather, so they do not have to search the repository. Gather facts, do not judge or design.\n"
            f"Goal: {goal}\n\n"
            "Find the files, functions and tests this goal touches, who calls them, what they import, how the code is laid out, the conventions to follow and how tests are run. Up to 12 facts.\n"
            'Reply with ONLY one JSON object: {"facts":[{"file":"path","line":0,"quote":"one line copied exactly from that file","note":"what this line shows"}]}\n'
            "A fact whose quote is not found verbatim in the file is thrown away.")


def parse_scout(obj: Any, wt: str) -> dict[str, Any]:
    """Keep a fact only when its quote is really a line of the file it names (inside the worktree); the line number is corrected to where the quote is."""
    facts, raw = [], [i for i in (obj.get("facts") if isinstance(obj.get("facts"), list) else []) if isinstance(i, dict)]
    cache: dict[str, list[str]] = {}
    for i in raw:
        f, quote = _s(i.get("file"), 300), _s(i.get("quote"), 200)
        line_hint = str(i.get("line", ""))
        want = int(line_hint) if line_hint.isascii() and line_hint.isdigit() and len(line_hint) < 19 else 0  # isdigit accepts '²', int() does not
        n = verified_line(wt, f, quote, want, cache)
        if n is not None:
            facts.append({"file": f, "line": n, "quote": quote, "note": _s(i.get("note"), 200)})
    return {"status": "ok", "facts": facts[:40], "dropped": len(raw) - len(facts)}


def scout_text(facts: list[dict[str, Any]], limit: int = 6000) -> str:
    """The block review and the SHIP personas get. Empty when there is no scout."""
    if not facts:
        return ""
    return ("Facts gathered by a scout that read the merged result (each quote was checked against the file by the harness; the notes are the scout's own reading, not checked). "
            "Decide from the diff and these facts; say what you could not check.\n"
            + _cut("\n".join(f"- {x['file']}:{x['line']} `{x['quote']}`: {x['note']}" for x in facts), limit) + "\n\n")


def review_prompt(goal: str, spec: str, changed: Iterable[str], diff: str, facts: str = "") -> str:
    return ("You are the review and simplification agent of an automated engineering system. You have no tools: judge only the goal, spec, diff and facts below, and say what you could not check.\n"
            f"Goal: {goal}\nSpec: {clip(spec, CUT * UTF8)}\nChanged files: {', '.join(changed)}\nDiff:\n{diff}\n\n{facts}"
            'Reply with ONLY one JSON object: {"review":[{"file":"","line":0,"severity":"high|medium|low","problem":"","fix":""}],"simplify":[{"file":"","what":""}],'
            '"edge_cases":["edge cases you checked"]}\n'
            "review = wrong logic, unhandled edge cases, callers or behaviour broken, lost behaviour. simplify = dead or duplicated code, needless abstraction, things to delete. "
            "Report only what you can point to in the diff; use empty lists when it is clean.")


def parse_review(obj: Any, changed: Iterable[str]) -> dict[str, Any]:
    """Keep only findings about files that are in the diff (anything else is a guess); count the rest as dropped.
    An answer whose `review` is not a list of objects is not the review schema: not_run, never a silent empty 'ok'. An unknown severity counts as high (fail closed)."""
    items = obj.get("review") if isinstance(obj, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return {"status": "not_run", "error": "the answer is not the review schema"}

    def keep(items: Any, fields: tuple[str, ...]) -> tuple[list[dict[str, str]], int]:
        ok = [i for i in (items if isinstance(items, list) else []) if isinstance(i, dict)]
        good = [{f: (_s(i.get(f), 300).removeprefix("./") if f == "file" else _s(i.get(f), 250)) for f in fields} for i in ok if _s(i.get("file"), 300).removeprefix("./") in changed][:10]
        return good, len(ok) - len([i for i in ok if _s(i.get("file"), 300).removeprefix("./") in changed])
    rev, d1 = keep(obj.get("review"), ("file", "line", "severity", "problem", "fix"))
    sim, d2 = keep(obj.get("simplify"), ("file", "what"))
    for r in rev:
        r["severity"] = r["severity"].lower() if r["severity"].lower() in ("high", "medium", "low") else "high"
    return {"status": "ok", "review": rev, "simplify": sim, "edge_cases": [_s(x, 150) for x in _as_list(obj.get("edge_cases")) if isinstance(x, str)][:8], "dropped": d1 + d2}


def _ship_row(sh: Any) -> tuple[str, str]:
    if sh.get("decision") not in ("GO", "NO-GO"):
        return "THIẾU", f"không chạy: {sh.get('decision') or 'không có'}"
    ps = sh.get("personas") or {}
    who = f"{sum(r['status'] == 'ok' for r in ps.values())}/{len(ps)} persona" if ps else ("bỏ fan-out (đổi nhỏ)" if sh.get("small") else "không gọi persona (plan chưa đạt)")
    return "OK", f"{sh['decision']}: {len(sh['blockers'])} chặn, {len(sh['recommended'])} nên sửa, có kế hoạch rollback; {who}"


def _scan_row(r: Any, gate_name: str, last: list[Any], done: list[Any], what: str, limit: str = "") -> tuple[str, str]:
    """Security and code-verify rows: ran or not, what it found, how many steps passed the same scan as a gate."""
    if not r or r.get("status") != "ok":
        return "THIẾU", f"không chạy: {(r or {}).get('error') or 'không có'}"
    ok = sum(f"{gate_name}:ok" in g for g in last)
    return ("MỘT PHẦN" if limit else "OK"), f"{what}: {r['n_hard']} chặn, {r['n_soft']} nên xem; gate qua ở {ok}/{len(done)} bước" + (f"; {limit}" if limit else "")


def step_brief(plan: Any) -> str:
    """What each step agent is told: what the user confirmed (not intent and why: the prompt has the goal), then the analysis."""
    b = plan.get("brief")
    text, items = BRIEF_TEXT * UTF8, BRIEF_ITEMS * (BRIEF_ITEM + 2) * UTF8  # + 2: the "; " between items
    req = (f"Requirements the user confirmed: success: {clip(b['success'], text)}; scope: {clip(b['scope'], text)}; constraints: {clip('; '.join(b['constraints']) or '-', items)}; must not change: {clip('; '.join(b['impact']), items)}; non-goals: {clip('; '.join(b['non_goals']) or '-', items)}; "
           f"edge cases: {clip('; '.join(b['risks']) or '-', items)}\n" if b else "")
    return req + brief(plan.get("analysis"))


def coverage(plan: Any, st: Any) -> list[tuple[Any, ...]]:
    """(number, name, status, evidence) for each of the 16 steps, from facts in plan.json / state.json. status: OK, MỘT PHẦN or THIẾU."""
    a, b, steps = plan.get("analysis"), plan.get("brief"), st["steps"]
    done = [e for e in steps.values() if e["status"] == "done"]
    last = [e["attempts"][-1].get("gates", "") for e in done if e.get("attempts")]
    blast = sum("blast_radius:ok" in g for g in last)
    integ, rv = st.get("integration"), st.get("review") or {}
    told = "LLM tự viết, harness chỉ kiểm có mặt"
    no_a = ("THIẾU", "plan không có khối analysis")

    def has(k: str) -> tuple[str, str]:
        return ("MỘT PHẦN", f"có, {told}") if a and a.get(k) else no_a
    rows = [("Interview (làm rõ yêu cầu)", *((("OK" if b["confidence"] >= 95 and all(v == "known" for v in b["coverage"].values()) else "MỘT PHẦN"),
                                                f"{len(b['qa']) + b.get('qa_cut', 0)} câu hỏi, {sum(v == 'known' for v in b['coverage'].values())}/{len(b['coverage'])} mục (ai, vì sao, ảnh hưởng, thành công, ràng buộc, ngoài phạm vi, rủi ro) đã rõ, độ tự tin {b['confidence']}% (agent tự báo), user xác nhận brief"
                                                + (f"; còn {sum((len(split_more(b['assumptions'])[0]), split_more(b['assumptions'])[1]))} giả định chưa xác nhận" if b["assumptions"] else "")) if b else ("THIẾU", "không phỏng vấn: yêu cầu đi thẳng vào plan"))),
            ("Research", *(("OK", f"{len(a['research'])} file dẫn chứng, đều tồn tại ở base") if a else no_a)), ("Thinking Why (nguyên nhân gốc)", *has("root_cause")),
            ("How can do that (cách làm)", *(("MỘT PHẦN", f"có + {len(a['alternatives'])} phương án bị loại, {told}") if a else no_a)), ("How can fix that (cách sửa)", *has("fix")),
            ("Did it effect anything (blast radius)", *(("OK", f"gate blast_radius qua ở {blast}/{len(done)} bước; cảnh báo: drift {sum(bool(e.get('drift')) for e in steps.values())}, "
                                                              f"trùng file {len(st.get('overlap') or [])}") if a and blast == len(done) and done else ("MỘT PHẦN", f"gate blast_radius qua {blast}/{len(done)} bước" + ("" if a else "; không có phân tích")))),
            ("Spec", *has("spec")), ("Plan", "OK", f"{len(steps)} bước, khoá bằng hash `{st.get('plan_hash', '')}` khi approve"),
            ("Build", *(("OK", f"{len(done)}/{len(steps)} bước đã merge") if len(done) == len(steps) else ("MỘT PHẦN", f"{len(done)}/{len(steps)} bước đã merge"))),
            ("Test", *(("OK", "gates + acceptance từng bước + chạy lại trên branch đã merge") if integ and integ["ok"] else ("MỘT PHẦN" if integ else "THIẾU", "kiểm tra tích hợp không đạt" if integ else "không chạy tích hợp"))),
            ("Security hardening", *_scan_row(st.get("security"), "security", last, done, "quét mẫu code nguy hiểm (eval, shell, SQL ghép chuỗi, pickle, TLS, XSS, cookie, chmod)",
                                              "auth, rate limit, SSRF, quyền sở hữu tài nguyên KHÔNG kiểm tự động; security-auditor ở Ship đọc thêm")),
            ("Review", *(("OK", f"{len(rv['review'])} phát hiện ({sum(r['severity'] == 'high' for r in rv['review'])} high), chỉ tính file có trong diff") if rv.get("status") == "ok"
                         else ("THIẾU", f"không chạy: {rv.get('error') or rv.get('status') or 'không có'}"))),
            ("Simply Code", *(("OK", f"{len(rv['simplify'])} đề xuất tinh gọn (không tự sửa)") if rv.get("status") == "ok" else ("THIẾU", "không chạy cùng lượt review"))),
            ("Code verify (chống code ẩu)", *_scan_row(st.get("verify"), "code_verify", last, done, "stub, debugger, except nuốt lỗi, test không assert, file khai báo rỗng, import thừa")),
            ("Report", "OK", "file này"), ("Ship (GO/NO-GO)", *_ship_row(st.get("ship") or {}))]
    return [(i, *r) for i, r in enumerate(rows, 1)]

# --- 13 SHIP: the /ship command of agent-skills, as code -----------------------------------------------------------------
PERSONAS = {
    "code-reviewer": "Five-axis review of the change: correctness, readability, architecture, security, performance. Severity: critical (breaks behaviour or data), important (should fix before ship), suggestion.",
    "security-auditor": "Vulnerability and threat-model pass: OWASP Top 10, input validation, secrets handling, auth/authz, injection, unsafe file or process use, dependency CVEs when a manifest changed. Severity: critical, high, medium, low.",
    "test-engineer": "Coverage analysis of the change: which happy paths, edge cases, error paths and concurrency cases have no test (you cannot read the existing tests: name the tests you would expect, from the diff and facts). `problem` = the gap, `fix` = the test to add. Severity: critical (core path untested), important, suggestion.",
}
SENSITIVE_PATH = re.compile(r"(?i)(auth|login|passw|session|token|secret|credential|payment|billing|checkout|invoice|migrat|schema|\.sql$|database|(^|/)db[/._]|models?[/.]|\.env|config|setting|docker|compose|\.ya?ml$|\.toml$|\.github/)")
SENSITIVE_TEXT = re.compile(r"(?i)\b(password|passwd|secret|token|credential|login_required|permission|authori[sz]|authenticat|csrf|select\s.+\sfrom|insert\s+into|delete\s+from|\.execute\()")
INFRA_PATH = re.compile(r"(?i)(\.env|config|setting|docker|compose|migrat|schema|\.sql$|\.ya?ml$|\.toml$|\.github/|requirements|package\.json|pyproject)")
UI_PATH = re.compile(r"(?i)\.(html?|css|scss|jsx|tsx|vue|svelte)$")
DOC_PATH = re.compile(r"(?i)(\.(md|rst)$|(^|/)docs?/|changelog)")
SEV = ("critical", "high", "important", "medium", "low", "suggestion")


def is_small(changed: Sequence[str], lines: int, diff: str) -> bool:
    """ship rule 5: the fan-out may be skipped only for <=2 files, <50 changed lines and nothing touching auth, payments, data access or config."""
    return len(changed) <= 2 and lines < 50 and not any(SENSITIVE_PATH.search(f) for f in changed) and not SENSITIVE_TEXT.search(
        "\n".join(line for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))))  # removed lines too: dropping a guard is a change to it


def persona_prompt(name: str, goal: str, spec: str, changed: Iterable[str], diff: str, facts: str = "") -> str:
    return (f"You are the {name} persona of an automated engineering system's ship check. You have no tools: judge only the goal, spec, diff and facts below, and say what you could not check.\n"
            f"{PERSONAS[name]}\nGoal: {goal}\nSpec: {clip(spec, CUT * UTF8)}\nChanged files: {', '.join(changed)}\nDiff:\n{diff}\n\n{facts}"
            'Reply with ONLY one JSON object: {"findings":[{"file":"","line":0,"severity":"","problem":"","fix":""}]'
            + (',"rollback_triggers":["observable signals that should make the team roll this change back"]' if name == "code-reviewer" else "")
            + '}. Report only what you can point to in the diff or in files it touches; an empty list when clean.')


def _persona_line(root: Path | None, file: str, raw: Any) -> str | None:
    """A persona line is kept only as an int in 1..len(file) of the file in the worktree; anything else is None (the finding is kept). No worktree = no check."""
    s = _s(raw, 10)
    if root is None:
        return s
    path = inside_root(root, file)
    if not (s.isascii() and s.isdigit()) or path is None:
        return None
    try:
        return s if 1 <= int(s) <= len(path.read_text(errors="ignore").splitlines()) else None
    except (OSError, ValueError):
        return None


def parse_persona(name: str, obj: Any, changed: Iterable[str], wt: str | None = None) -> dict[str, Any]:
    """Findings about files in the diff only (counted as dropped otherwise). An answer that is not the findings schema is not_run, never a silent GO;
    an unknown severity counts as critical (fail closed); the 12 kept are the most severe. wt = the worktree the line is checked against (see _persona_line)."""
    items = obj.get("findings") if isinstance(obj, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return {"status": "not_run", "error": "the answer is not the findings schema"}
    mine = [i for i in items if _s(i.get("file"), 300).removeprefix("./") in changed]
    out = []
    root = Path(wt).resolve() if wt else None
    for i in mine:
        sev = _s(i.get("severity"), 20).lower()
        f = _s(i.get("file"), 300).removeprefix("./")
        out.append({"file": f, "line": _persona_line(root, f, i.get("line")), "severity": sev if sev in SEV else "critical", "problem": _s(i.get("problem"), 250), "fix": _s(i.get("fix"), 250)})
    out.sort(key=lambda f: SEV.index(f["severity"]))
    trig = [_s(x, 150) for x in _as_list(obj.get("rollback_triggers")) if isinstance(x, str)][:5] if name == "code-reviewer" else []
    return {"status": "ok", "findings": out[:12], "dropped": len(items) - len(mine), "rollback_triggers": trig}


def rollback(pid: str, base: str, head: str, files: Iterable[str], triggers: Any) -> dict[str, Any]:
    """Mandatory before any GO: when to roll back, the exact commands, and an honest recovery estimate."""
    risky = [f for f in files if INFRA_PATH.search(f)]
    return {"triggers": (triggers or []) + ["test hoặc acceptance của plan fail sau khi merge", "lỗi mới trong logs/flow_engine.log liên quan tới file đã đổi"],
            "procedure": [f"chưa merge: `git branch -D flow/{pid}` (nhánh của bạn chưa bị đụng)", "đã merge bằng merge commit: `git revert -m 1 <merge-commit>`",
                          f"đã fast-forward: `git revert --no-edit {base[:10]}..{head or 'flow/' + pid}`"],
            "rto": "vài phút: chỉ cần lệnh git" if not risky else f"git không đủ: {', '.join(risky[:4])} là cấu hình, hạ tầng hoặc dữ liệu, phải hoàn tác tay thêm"}


def decide(plan: Any, st: Any, personas: Any, files: Iterable[str], small: bool, step_review: Any, claims: Any = None) -> dict[str, Any]:
    """The merge phase, in code: blockers, recommended fixes, acknowledged risks. Any blocker (critical finding, failed integration, unfinished steps,
    a persona that did not run) means NO-GO; GO always comes with a rollback plan. claims: the analysis-vs-report check, None when not run.
    An LLM mismatch blocks only when verifiable, and an LLM pass that did not run is a blocker."""
    blockers, rec, risks = [], [], []
    steps = st["steps"]
    if any(e["status"] != "done" for e in steps.values()):
        blockers.append("harness: chưa đủ bước done (" + ", ".join(f"{k}={e['status']}" for k, e in steps.items() if e["status"] != "done") + ")")
    if not files:
        blockers.append("harness: diff gộp rỗng, không có thay đổi nào để ship")
    integ = st.get("integration")
    if not integ or not integ["ok"]:
        blockers.append("harness: kiểm tra tích hợp không đạt" if integ else "harness: không có kiểm tra tích hợp")
    for name, r in personas.items():
        if r["status"] != "ok":
            blockers.append(f"{name}: không chạy ({r.get('error') or r['status']}), thiếu báo cáo nên không thể GO")
            continue
        for f in r["findings"]:
            line = f"{name}: [{f['severity']}] `{f['file']}:{f['line']}` {f['problem']} → {f['fix']}"
            if f["severity"] == "critical" or (name == "security-auditor" and f["severity"] == "high"):
                blockers.append(line)
            elif f["severity"] in ("high", "important", "medium"):
                rec.append(line)
    for key, label in (("security", "hardening"), ("verify", "code-verify")):
        r = st.get(key)
        if not r or r.get("status") != "ok":
            blockers.append(f"{label}: không chạy ({(r or {}).get('error') or 'không có'}), thiếu bằng chứng nên không thể GO")
            continue
        blockers += [f"{label}: {h}" for h in r["hard"][:6]] + ([f"{label}: còn {r['n_hard'] - 6} chặn nữa"] if r["n_hard"] > 6 else [])
        rec += [f"{label}: {h}" for h in r["soft"][:4]] + ([f"{label}: còn {r['n_soft'] - 4} mục nên xem nữa"] if r["n_soft"] > 4 else [])
    if (step_review or {}).get("status") == "not_run":  # advisory, but a review that did not run must not read as a clean one
        rec.append(f"review: không chạy ({step_review.get('error') or 'không rõ lý do'})")
    for r in (step_review or {}).get("review", []):
        if r["severity"] == "high":  # parse_review kept only files of the diff: a high finding that points at a line is a blocker
            (blockers if str(r.get("line", "")).isdigit() and int(r["line"]) > 0 else rec).append(f"review: `{r['file']}:{r['line']}` {r['problem']}")
    drift = sorted({p for e in steps.values() for p in e.get("drift", [])})
    if drift:
        rec.append(f"file ngoài kế hoạch được merge: {', '.join(drift[:6])}")
    if not small and any(not DOC_PATH.search(f) and not is_test_path(f) for f in files) and not any(DOC_PATH.search(f) for f in files):
        rec.append("tài liệu (README, CHANGELOG, docs) không đổi dù code đổi")
    infra = [f for f in files if INFRA_PATH.search(f)]
    if infra:
        risks.append(f"đổi cấu hình, hạ tầng hoặc dữ liệu, engine không kiểm được ngoài test: {', '.join(infra[:5])}")
    ui = [f for f in files if UI_PATH.search(f)]
    if ui:
        risks.append(f"đổi giao diện ({', '.join(ui[:4])}): bàn phím, screen reader, contrast chưa được kiểm, cần kiểm tay")
    if small:
        risks.append("đổi nhỏ (<=2 file, <50 dòng, không đụng auth/thanh toán/dữ liệu/cấu hình): bỏ fan-out theo luật của /ship, chỉ dựa vào bằng chứng của harness")
    if isinstance(claims, dict):
        blockers += [b for b in claims.get("blockers") or [] if isinstance(b, str)]
        raw_llm = claims.get("llm")
        llm: dict[str, Any] = raw_llm if isinstance(raw_llm, dict) else {}
        for f in llm.get("findings") or []:
            if not isinstance(f, dict):
                continue
            item, evidence = str(f.get("item") or ""), str(f.get("evidence") or "")
            if f.get("verdict") == "mismatch" and f.get("verifiable") is True:
                blockers.append(("claims: [đối chiếu] " + item + " — " + evidence)[:300])
            elif f.get("verdict") == "mismatch":
                rec.append(("claims: [chưa kiểm được] " + item + " — " + evidence)[:300])
            elif f.get("verdict") == "unsupported":
                rec.append(("MỘT PHẦN: " + item + " (" + evidence + ")")[:300])
        if llm.get("status") == "not_run":
            blockers.append("claims: lượt đối chiếu LLM không chạy (" + str(llm.get("error") or "") + "), không thể GO khi chưa đối chiếu")
    return {"decision": "NO-GO" if blockers else "GO", "blockers": blockers, "recommended": rec, "risks": risks}


def is_test_path(f: str) -> bool:
    return bool(re.search(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.[a-z]+$)", f))


def ship_md(sh: Any) -> list[str]:
    """Phase C of /ship, for report.md."""
    if sh.get("decision") in (None, "off"):
        return []
    lines = [f"## Quyết định SHIP: {sh['decision']}", "", "### Chặn (phải sửa trước khi ship)"] + ([f"- {b}" for b in sh["blockers"]] or ["- (không có)"])
    lines += ["", "### Nên sửa trước khi ship"] + ([f"- {r}" for r in sh["recommended"]] or ["- (không có)"])
    lines += ["", "### Rủi ro đã biết (vẫn ship)"] + ([f"- {r}" for r in sh["risks"]] or ["- (không có)"])
    rb = sh["rollback"]
    lines += ["", "### Kế hoạch rollback", "- khi nào rollback: " + "; ".join(rb["triggers"]), *[f"- cách: {p}" for p in rb["procedure"]], f"- thời gian khôi phục: {rb['rto']}", "",
              "### Ba persona (chạy song song)"]
    lines += [f"- {n}: {r['status']}" + (f", {len(r['findings'])} phát hiện, bỏ {r['dropped']} ngoài diff" if r["status"] == "ok" else f" ({r.get('error', '')})") for n, r in sh["personas"].items()] or ["- không gọi persona"]
    return lines


def audit_md(title: str, r: Any) -> list[str]:
    """A security-hardening or code-verify section for report.md ([] when the scan did not run)."""
    if not r or r.get("status") != "ok":
        return []
    return ["", f"## {title}", *([f"- CHẶN {h}" for h in r["hard"]] or ["- không có mục chặn"]), *[f"- nên xem {x}" for x in r["soft"]],
            *([f"- (còn {r['n_hard'] + r['n_soft'] - len(r['hard']) - len(r['soft'])} mục nữa, xem state.json)"] if r["n_hard"] + r["n_soft"] > len(r["hard"]) + len(r["soft"]) else [])]
