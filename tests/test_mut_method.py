"""Exact-behaviour tests for the parsers, limits and decision rules in flow_engine.method.

Each test pins one boundary (a length cut, a count cap, a threshold, a fail-closed default) so that a
mutant changing it is caught. The prop tests in test_prop_method.py cover the invariants; these cover the edges.
"""

import pytest

from flow_engine import method

GOOD = "x" * 30  # longer than TEXT_MIN (20)


def analysis(**over):
    a = {"research": [{"file": "a.py", "finding": "the finding text"}], "root_cause": GOOD, "approach": GOOD,
         "alternatives": [{"option": "other", "rejected_because": "slower"}], "fix": GOOD,
         "blast_radius": {"affected": ["b.py"], "risks": "a bit of risk"}, "spec": GOOD}
    a.update(over)
    return a


ALL_FILES = lambda p: p == "a.py"  # noqa: E731


# --- problems ----------------------------------------------------------------------------------

def test_a_complete_analysis_has_no_problems():
    assert method.problems(analysis(), ALL_FILES) == []


def test_non_dict_analysis_is_reported_as_missing():
    out = method.problems(None, ALL_FILES)
    assert len(out) == 1 and out[0].startswith("analysis block missing")


@pytest.mark.parametrize("field", method.SIMPLE)
def test_simple_field_needs_at_least_twenty_characters(field):
    assert method.problems(analysis(**{field: "x" * 19}), ALL_FILES) == [f"analysis.{field} missing or shorter than 20 chars"]
    assert method.problems(analysis(**{field: "x" * 20}), ALL_FILES) == []


def test_research_finding_needs_at_least_ten_characters():
    short = [{"file": "a.py", "finding": "x" * 9}]
    assert any("research" in p for p in method.problems(analysis(research=short), ALL_FILES))
    ok = [{"file": "a.py", "finding": "x" * 10}]
    assert method.problems(analysis(research=ok), ALL_FILES) == []


def test_research_file_is_looked_up_without_its_leading_dot_slash():
    seen = []

    def has_file(p):
        seen.append(p)
        return True

    method.problems(analysis(research=[{"file": "./pkg/a.py", "finding": "the finding text"}]), has_file)
    assert "pkg/a.py" in seen and "./pkg/a.py" not in seen


def test_research_with_no_entries_says_none_given():
    out = method.problems(analysis(research=[]), ALL_FILES)
    assert any(p.endswith("none given") for p in out)


def test_research_pointing_at_a_missing_file_lists_it():
    out = method.problems(analysis(research=[{"file": "nope.py", "finding": "the finding text"}]), ALL_FILES)
    assert any("not found: ['nope.py']" in p for p in out)


def test_alternative_needs_both_option_and_rejected_reason():
    assert method.problems(analysis(alternatives=[{"option": "x", "rejected_because": ""}]), ALL_FILES)
    assert method.problems(analysis(alternatives=[{"option": "", "rejected_because": "why"}]), ALL_FILES)
    assert method.problems(analysis(alternatives=[{"option": "x", "rejected_because": "y"}]), ALL_FILES) == []


def test_blast_radius_risks_need_at_least_ten_characters():
    b = {"affected": [], "risks": "x" * 9}
    assert method.problems(analysis(blast_radius=b), ALL_FILES)
    b["risks"] = "x" * 10
    assert method.problems(analysis(blast_radius=b), ALL_FILES) == []


def test_blast_radius_affected_must_be_a_list():
    b = {"affected": "b.py", "risks": "a bit of risk"}
    assert method.problems(analysis(blast_radius=b), ALL_FILES)


# --- clean -------------------------------------------------------------------------------------

def test_clean_keeps_only_known_keys_and_caps_every_list():
    a = analysis(research=[{"file": "f" * 250, "finding": "g" * 400}] * 10 + ["not a dict"],
                 alternatives=[{"option": "o" * 400, "rejected_because": "r" * 400}] * 7,
                 blast_radius={"affected": ["p" * 300] * 15, "risks": "k" * 600}, extra="drop me")
    c = method.clean(a)
    assert set(c) == {"research", "root_cause", "approach", "alternatives", "fix", "blast_radius", "spec"}
    assert len(c["research"]) == 8
    assert len(c["research"][0]["file"]) == 200 and len(c["research"][0]["finding"]) == 300
    assert len(c["alternatives"]) == 5
    assert len(c["alternatives"][0]["option"]) == 300 and len(c["alternatives"][0]["rejected_because"]) == 300
    assert len(c["blast_radius"]["affected"]) == 12 and len(c["blast_radius"]["affected"][0]) == 200
    assert len(c["blast_radius"]["risks"]) == 500


def test_clean_cuts_long_simple_fields_at_1500():
    c = method.clean(analysis(spec="s" * 2000))
    assert len(c["spec"]) == 1500


def test_clean_strips_whitespace_from_simple_fields():
    assert method.clean(analysis(fix="   " + GOOD + "  "))["fix"] == GOOD


# --- brief / md / report_md --------------------------------------------------------------------

def test_brief_has_fix_affected_and_spec_lines_in_that_order_with_their_values():
    a = method.clean(analysis(fix="use the cache", blast_radius={"affected": ["a.py", "b.py"], "risks": "rr risk here"}, spec="the spec body text"))
    out = method.brief(a)
    assert out.startswith("Plan analysis (follow it):\n")
    pos = [out.index(k) for k in ("fix: ", "affected, must keep working: ", "spec: ")]
    assert pos == sorted(pos)
    assert "fix: use the cache" in out and "affected, must keep working: a.py; b.py" in out and "spec: the spec body text" in out


def test_brief_says_nothing_existing_when_nothing_is_affected():
    a = method.clean(analysis())
    a["blast_radius"]["affected"] = []
    assert "affected, must keep working: nothing existing" in method.brief(a)


def test_brief_is_capped_at_its_byte_limit():
    a = method.clean(analysis(spec="é" * 1000))
    out = method.brief(a, limit=100)
    assert len(out.encode("utf-8")) <= 100  # the whole returned text, trailing newline included
    out.encode("utf-8")  # still valid text


def test_brief_of_an_empty_analysis_is_empty():
    assert method.brief(None) == ""
    assert method.brief({}) == ""


def test_md_cuts_each_field_to_the_given_width():
    a = method.clean(analysis(root_cause="R" * 300, fix="F" * 300))
    lines = method.md(a, each=50)
    assert lines[0] == "Analysis (full text in plan.json):"
    assert lines[2] == "- root cause: " + "R" * 50
    assert lines[4] == "- fix: " + "F" * 50
    assert lines[-1] == ""
    assert method.md(None) == []


def test_md_research_lists_files_and_blast_radius_dash_when_empty():
    a = method.clean(analysis())
    a["blast_radius"]["affected"] = []
    lines = method.md(a)
    assert lines[1] == "- research: a.py"
    assert "- blast radius: - | risks: a bit of risk" in lines


def test_report_md_for_no_analysis_says_it_is_not_checked():
    out = method.report_md(None)
    assert out == ["_Plan này không có khối analysis (plan cũ hoặc viết tay): bước 1-6 không được kiểm._"]


def test_report_md_alternatives_joined_and_empty_blast_radius_named():
    a = method.clean(analysis(alternatives=[{"option": "A", "rejected_because": "why a"}, {"option": "B", "rejected_because": "why b"}]))
    a["blast_radius"]["affected"] = []
    out = method.report_md(a)
    assert "Đã loại: A (why a); B (why b)" in out
    assert any("(chỉ file mới)" in line for line in out)
    assert out[0] == "**1. Nghiên cứu (file có thật ở base commit):**"


# --- cap_diff ----------------------------------------------------------------------------------

def test_diff_exactly_at_the_limit_is_not_cut():
    d = "a" * 9
    assert method.cap_diff(d, 9) == d


def test_diff_over_the_limit_is_cut_on_a_line_boundary_and_says_so():
    d = "aaaa\nbbbb\ncccc"  # sizes with newline: 5, 10, 15
    out = method.cap_diff(d, 10)
    assert out.startswith("aaaa\nbbbb\n... (diff cut at 10 bytes")
    assert "cccc" not in out


def test_diff_cut_keeps_a_line_that_ends_exactly_at_the_limit():
    out = method.cap_diff("aaaa\nbbbb", 5)
    assert out.startswith("aaaa\n... (diff cut at 5 bytes")


# --- scout -------------------------------------------------------------------------------------

def test_scout_keeps_a_fact_only_when_quote_is_a_line_of_the_named_file(tmp_path):
    (tmp_path / "a.py").write_text("one\ndef f():\n    return 1\n")
    obj = {"facts": [{"file": "a.py", "line": 0, "quote": "return 1", "note": "n"},
                     {"file": "a.py", "line": 0, "quote": "not here", "note": "n"},
                     {"file": "a.py", "line": 0, "quote": "ab", "note": "too short"},
                     {"file": "", "line": 0, "quote": "return 1", "note": "no file"},
                     {"file": "missing.py", "line": 0, "quote": "return 1", "note": "no file"},
                     "not a dict"]}
    out = method.parse_scout(obj, str(tmp_path))
    assert out["status"] == "ok"
    assert [f["quote"] for f in out["facts"]] == ["return 1"]
    assert out["dropped"] == 4  # the non-dict entry is not a fact at all, so it is not counted


def test_scout_corrects_the_line_to_the_hit_nearest_the_claimed_one(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\nx = 1\nz = 3\nx = 1\n")
    obj = {"facts": [{"file": "a.py", "line": 5, "quote": "x = 1", "note": ""}, {"file": "a.py", "line": 1, "quote": "x = 1", "note": ""}]}
    lines = [f["line"] for f in method.parse_scout(obj, str(tmp_path))["facts"]]
    assert lines == [5, 1]


def test_scout_without_a_usable_line_hint_takes_the_first_hit(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\nx = 1\n")
    obj = {"facts": [{"file": "a.py", "line": "soon", "quote": "x = 1", "note": ""}]}
    assert method.parse_scout(obj, str(tmp_path))["facts"][0]["line"] == 1


def test_scout_cuts_quote_at_200_and_note_at_200(tmp_path):
    (tmp_path / "a.py").write_text("y" * 300 + "\n")
    f = method.parse_scout({"facts": [{"file": "a.py", "line": 1, "quote": "y" * 300, "note": "n" * 300}]}, str(tmp_path))["facts"]
    assert len(f[0]["quote"]) == 200  # the 200-char prefix is still a verbatim part of that line, so the fact is kept
    assert len(f[0]["note"]) == 200


def test_scout_keeps_at_most_forty_facts(tmp_path):
    (tmp_path / "a.py").write_text("\n".join(f"line {i:02d}" for i in range(45)) + "\n")
    obj = {"facts": [{"file": "a.py", "line": i + 1, "quote": f"line {i:02d}", "note": ""} for i in range(45)]}
    out = method.parse_scout(obj, str(tmp_path))
    assert len(out["facts"]) == 40 and out["dropped"] == 0


def test_scout_text_is_empty_without_facts_and_lists_each_fact_otherwise():
    assert method.scout_text([]) == ""
    txt = method.scout_text([{"file": "a.py", "line": 3, "quote": "x = 1", "note": "sets x"}])
    assert "- a.py:3 `x = 1`: sets x" in txt
    assert txt.endswith("\n\n")


def test_scout_text_is_cut_at_its_limit():
    facts = [{"file": "a.py", "line": i, "quote": "q" * 50, "note": "n" * 50} for i in range(300)]
    body = method.scout_text(facts, limit=500)
    assert len(body.encode("utf-8")) < 800


# --- parse_review ------------------------------------------------------------------------------

def test_review_answer_that_is_not_a_dict_or_has_no_list_is_not_run():
    assert method.parse_review("text", ["a.py"])["status"] == "not_run"
    assert method.parse_review({"review": "none"}, ["a.py"])["status"] == "not_run"
    assert method.parse_review({"review": [{"file": "a.py"}, "junk"]}, ["a.py"])["status"] == "not_run"


def test_review_drops_findings_about_files_outside_the_diff_and_counts_them():
    obj = {"review": [{"file": "a.py", "line": 1, "severity": "low", "problem": "p", "fix": "f"},
                      {"file": "elsewhere.py", "line": 1, "severity": "high", "problem": "p", "fix": "f"}],
           "simplify": [{"file": "a.py", "what": "w"}, {"file": "other.py", "what": "w"}, "junk"]}
    out = method.parse_review(obj, ["a.py"])
    assert [r["file"] for r in out["review"]] == ["a.py"]
    assert [s["file"] for s in out["simplify"]] == ["a.py"]
    assert out["dropped"] == 2


def test_review_severity_is_lowercased_and_unknown_becomes_high():
    obj = {"review": [{"file": "a.py", "severity": sev, "problem": "p", "fix": "f", "line": 1} for sev in ("HIGH", "Medium", "critical", "")]}
    assert [r["severity"] for r in method.parse_review(obj, ["a.py"])["review"]] == ["high", "medium", "high", "high"]


def test_review_keeps_at_most_ten_findings_and_eight_edge_cases():
    items = [{"file": "a.py", "line": i, "severity": "low", "problem": "p", "fix": "f"} for i in range(14)]
    out = method.parse_review({"review": items, "edge_cases": ["e" * 200] * 10 + [7]}, ["a.py"])
    assert len(out["review"]) == 10
    assert len(out["edge_cases"]) == 8 and len(out["edge_cases"][0]) == 150


def test_review_problem_text_is_cut_at_250_and_file_at_300():
    long_file = "a" * 300
    items = [{"file": long_file, "line": 1, "severity": "low", "problem": "p" * 300, "fix": "f"}]
    r = method.parse_review({"review": items}, [long_file])["review"][0]
    assert len(r["problem"]) == 250 and len(r["file"]) == 300


def test_review_non_list_edge_cases_are_ignored():
    assert method.parse_review({"review": [], "edge_cases": "none"}, [])["edge_cases"] == []


# --- parse_persona -----------------------------------------------------------------------------

def test_persona_not_run_when_the_answer_is_not_findings():
    assert method.parse_persona("security-auditor", {"findings": None}, [])["status"] == "not_run"
    assert method.parse_persona("security-auditor", [1], [])["status"] == "not_run"


def test_persona_sorts_most_severe_first_and_maps_unknown_to_critical():
    items = [{"file": "a.py", "severity": s, "problem": s, "fix": "f"} for s in ("low", "Critical", "weird", "important")]
    out = method.parse_persona("code-reviewer", {"findings": items}, ["a.py"])
    assert [f["severity"] for f in out["findings"]] == ["critical", "critical", "important", "low"]


def test_persona_file_loses_only_a_leading_dot_slash_and_outside_files_are_counted():
    items = [{"file": "./a.py", "severity": "low", "problem": "p", "fix": "f"}, {"file": "b.py", "severity": "low", "problem": "p", "fix": "f"}]
    out = method.parse_persona("test-engineer", {"findings": items}, ["a.py"])
    assert [f["file"] for f in out["findings"]] == ["a.py"] and out["dropped"] == 1


def test_persona_keeps_twelve_and_cuts_its_line_at_ten_characters():
    items = [{"file": "a.py", "line": "1" * 30, "severity": "low", "problem": "p", "fix": "f"}] * 15
    out = method.parse_persona("test-engineer", {"findings": items}, ["a.py"])
    assert len(out["findings"]) == 12 and len(out["findings"][0]["line"]) == 10


def test_only_the_code_reviewer_reports_rollback_triggers_capped_at_five():
    obj = {"findings": [], "rollback_triggers": ["t" * 200] * 6 + [None]}
    cr = method.parse_persona("code-reviewer", obj, [])
    assert len(cr["rollback_triggers"]) == 5 and len(cr["rollback_triggers"][0]) == 150
    assert method.parse_persona("security-auditor", obj, [])["rollback_triggers"] == []


# --- is_small ----------------------------------------------------------------------------------

def test_small_change_threshold_is_two_files_and_under_fifty_lines():
    assert method.is_small(["a.py", "b.py"], 49, "+x = 1\n")
    assert not method.is_small(["a.py", "b.py"], 50, "+x = 1\n")
    assert not method.is_small(["a.py", "b.py", "c.py"], 1, "+x = 1\n")


def test_sensitive_path_makes_a_change_not_small():
    assert not method.is_small(["auth.py"], 1, "+x = 1\n")
    assert not method.is_small(["app/settings.py"], 1, "+x = 1\n")


def test_sensitive_text_in_added_or_removed_lines_makes_it_not_small():
    assert not method.is_small(["a.py"], 2, "+password = 'x'\n")
    assert not method.is_small(["a.py"], 2, "-    @login_required\n")


def test_context_lines_and_diff_headers_do_not_count_as_sensitive_text():
    diff = "--- a/token.txt\n+++ b/token.txt\n context password reset\n+ok = 1\n"
    assert method.is_small(["a.py"], 2, diff)


# --- is_test_path ------------------------------------------------------------------------------

@pytest.mark.parametrize("path,expected", [("tests/test_x.py", True), ("pkg/test_x.py", True), ("pkg/x_test.go", True),
                                           ("pkg/testing.py", False), ("src/tests_helper.py", False), ("src/x.py", False)])
def test_test_path_recognised_by_directory_or_name(path, expected):
    assert method.is_test_path(path) is expected


# --- rollback ----------------------------------------------------------------------------------

def test_rollback_default_triggers_come_after_any_given_ones():
    rb = method.rollback("p1", "a" * 40, "", ["a.py"], ["mine"])
    assert rb["triggers"][0] == "mine"
    assert len(rb["triggers"]) == 3


def test_rollback_procedure_names_branch_and_base_commit():
    rb = method.rollback("p9", "abcdef0123456789", "", ["a.py"], None)
    assert rb["procedure"][0] == "chưa merge: `git branch -D flow/p9` (nhánh của bạn chưa bị đụng)"
    assert rb["procedure"][2] == "đã fast-forward: `git revert --no-edit abcdef0123..flow/p9`"


def test_rollback_recovery_time_is_minutes_for_code_only_changes():
    assert method.rollback("p", "a" * 40, "h" * 40, ["src/x.py"], None)["rto"].startswith("vài phút")


def test_rollback_recovery_names_at_most_four_infra_files():
    files = [f"config/{i}.yml" for i in range(6)]
    rto = method.rollback("p", "a" * 40, "h" * 40, files, None)["rto"]
    assert "config/0.yml, config/1.yml, config/2.yml, config/3.yml" in rto and "config/4.yml" not in rto


# --- decide ------------------------------------------------------------------------------------

def done_plan(n=1):
    steps = {f"s{i}": {"status": "done", "attempts": []} for i in range(1, n + 1)}
    return steps


def persona(status="ok", findings=None):
    return {"status": status, "findings": findings or [], "dropped": 0, "rollback_triggers": []}


def clean_security():
    return {"status": "ok", "hard": [], "soft": [], "n_hard": 0, "n_soft": 0}


def base_state(**extra):
    st = {"steps": done_plan(), "integration": {"ok": True}, "security": clean_security(), "verify": clean_security()}
    st.update(extra)
    return st


def personas_ok():
    return {"code-reviewer": persona(), "security-auditor": persona(), "test-engineer": persona()}


def run_decide(st=None, personas=None, files=("a.py", "CHANGELOG.md"), small=False, review=None, claims=None):
    return method.decide({}, st or base_state(), personas or personas_ok(), list(files), small, review, claims)


def test_clean_run_is_go_with_no_blockers():
    d = run_decide()
    assert d["decision"] == "GO" and d["blockers"] == [] and d["recommended"] == []


def test_unfinished_step_names_it_and_blocks():
    st = base_state(steps={"s1": {"status": "done"}, "s2": {"status": "stuck"}})
    d = run_decide(st=st)
    assert d["decision"] == "NO-GO"
    assert d["blockers"] == ["harness: chưa đủ bước done (s2=stuck)"]


def test_empty_merged_diff_blocks_and_missing_integration_blocks():
    assert "harness: diff gộp rỗng, không có thay đổi nào để ship" in run_decide(files=()) ["blockers"]
    assert run_decide(st=base_state(integration=None))["blockers"] == ["harness: không có kiểm tra tích hợp"]
    assert run_decide(st=base_state(integration={"ok": False}))["blockers"] == ["harness: kiểm tra tích hợp không đạt"]


def test_persona_that_did_not_run_blocks_with_its_error():
    p = personas_ok()
    p["test-engineer"] = {"status": "not_run", "error": "timeout"}
    d = run_decide(personas=p)
    assert d["blockers"] == ["test-engineer: không chạy (timeout), thiếu báo cáo nên không thể GO"]


def test_persona_status_is_shown_when_there_is_no_error_text():
    p = personas_ok()
    p["code-reviewer"] = {"status": "not_run"}
    assert run_decide(personas=p)["blockers"] == ["code-reviewer: không chạy (not_run), thiếu báo cáo nên không thể GO"]


def test_critical_finding_blocks_and_high_finding_only_recommends():
    p = personas_ok()
    p["code-reviewer"] = persona(findings=[{"file": "a.py", "line": "3", "severity": "critical", "problem": "boom", "fix": "fix it"},
                                           {"file": "a.py", "line": "4", "severity": "high", "problem": "meh", "fix": "fix"}])
    d = run_decide(personas=p)
    assert d["blockers"] == ["code-reviewer: [critical] `a.py:3` boom → fix it"]
    assert d["recommended"] == ["code-reviewer: [high] `a.py:4` meh → fix"]


def test_security_auditor_high_blocks_but_code_reviewer_high_does_not():
    p = personas_ok()
    p["security-auditor"] = persona(findings=[{"file": "a.py", "line": "1", "severity": "high", "problem": "x", "fix": "y"}])
    assert run_decide(personas=p)["decision"] == "NO-GO"
    p = personas_ok()
    p["code-reviewer"] = persona(findings=[{"file": "a.py", "line": "1", "severity": "high", "problem": "x", "fix": "y"}])
    assert run_decide(personas=p)["decision"] == "GO"


def test_medium_and_important_findings_are_recommendations_low_is_nothing():
    p = personas_ok()
    p["test-engineer"] = persona(findings=[{"file": "a.py", "line": "1", "severity": s, "problem": "x", "fix": "y"} for s in ("medium", "low", "suggestion")])
    d = run_decide(personas=p)
    assert d["decision"] == "GO" and len(d["recommended"]) == 1


def test_security_scan_that_did_not_run_blocks():
    d = run_decide(st=base_state(security={"status": "error", "error": "boom"}))
    assert d["blockers"] == ["hardening: không chạy (boom), thiếu bằng chứng nên không thể GO"]


def test_hard_scan_hits_are_capped_at_six_with_the_remainder_counted():
    hits = [f"h{i}" for i in range(8)]
    sec = {"status": "ok", "hard": hits, "soft": [], "n_hard": 8, "n_soft": 0}
    d = run_decide(st=base_state(security=sec))
    assert d["blockers"][:6] == [f"hardening: h{i}" for i in range(6)]
    assert d["blockers"][6] == "hardening: còn 2 chặn nữa"


def test_soft_scan_hits_are_capped_at_four_and_only_recommended():
    soft = [f"s{i}" for i in range(6)]
    sec = {"status": "ok", "hard": [], "soft": soft, "n_hard": 0, "n_soft": 6}
    d = run_decide(st=base_state(verify=sec))
    assert d["decision"] == "GO"
    assert d["recommended"][:4] == [f"code-verify: s{i}" for i in range(4)]
    assert d["recommended"][4] == "code-verify: còn 2 mục nên xem nữa"


def test_review_that_did_not_run_is_a_recommendation_not_a_blocker():
    d = run_decide(review={"status": "not_run", "error": "bad json"})
    assert d["decision"] == "GO" and d["recommended"] == ["review: không chạy (bad json)"]


def test_high_review_finding_with_a_real_line_blocks_and_without_one_only_recommends():
    review = {"status": "ok", "review": [{"file": "a.py", "line": 7, "severity": "high", "problem": "wrong"},
                                         {"file": "a.py", "line": 0, "severity": "high", "problem": "vague"},
                                         {"file": "a.py", "line": "", "severity": "high", "problem": "nolines"},
                                         {"file": "a.py", "line": 2, "severity": "medium", "problem": "minor"}]}
    d = run_decide(review=review)
    assert d["blockers"] == ["review: `a.py:7` wrong"]
    assert "review: `a.py:0` vague" in d["recommended"] and "review: `a.py:` nolines" in d["recommended"]
    assert all("minor" not in r for r in d["recommended"])


def test_drift_files_are_listed_once_sorted_under_recommendations():
    st = base_state(steps={"s1": {"status": "done", "drift": ["z.txt", "b.txt"]}, "s2": {"status": "done", "drift": ["b.txt"]}})
    d = run_decide(st=st, files=("src/a.py", "docs/README.md"))
    assert "file ngoài kế hoạch được merge: b.txt, z.txt" in d["recommended"]


def test_code_change_without_any_doc_change_is_recommended_to_document():
    d = run_decide(files=("src/a.py", "src/b.py"))
    assert any("tài liệu" in r for r in d["recommended"])
    d = run_decide(files=("src/a.py", "CHANGELOG.md"))
    assert not any("tài liệu" in r for r in d["recommended"])
    d = run_decide(files=("src/a.py",), small=True)
    assert not any("tài liệu" in r for r in d["recommended"])


def test_infra_ui_and_small_changes_are_recorded_as_risks_not_blockers():
    d = run_decide(files=("config.yml", "web/page.html"), small=True)
    assert d["decision"] == "GO"
    assert any(r.startswith("đổi cấu hình, hạ tầng hoặc dữ liệu") and "config.yml" in r for r in d["risks"])
    assert any(r.startswith("đổi giao diện (web/page.html)") for r in d["risks"])
    assert any(r.startswith("đổi nhỏ") for r in d["risks"])


def test_claims_blockers_pass_through_and_a_verifiable_mismatch_blocks():
    claims = {"blockers": ["claims: bước s1 khai PASS"], "llm": {"status": "ok", "findings": [
        {"item": "fix", "verdict": "mismatch", "verifiable": True, "evidence": "not in diff"},
        {"item": "spec", "verdict": "mismatch", "verifiable": False, "evidence": "unclear"},
        {"item": "root", "verdict": "unsupported", "evidence": "no test"},
        "junk"]}}
    d = run_decide(claims=claims)
    assert d["blockers"] == ["claims: bước s1 khai PASS", "claims: [đối chiếu] fix — not in diff"]
    assert "claims: [chưa kiểm được] spec — unclear" in d["recommended"]
    assert "MỘT PHẦN: root (no test)" in d["recommended"]


def test_llm_claims_pass_that_did_not_run_blocks():
    d = run_decide(claims={"blockers": [], "llm": {"status": "not_run", "error": "503"}})
    assert d["decision"] == "NO-GO" and d["blockers"] == ["claims: lượt đối chiếu LLM không chạy (503), không thể GO khi chưa đối chiếu"]


def test_decision_text_is_cut_to_300_characters():
    claims = {"blockers": [], "llm": {"status": "ok", "findings": [{"item": "i" * 400, "verdict": "mismatch", "verifiable": True, "evidence": ""}]}}
    d = run_decide(claims=claims)
    assert len(d["blockers"][0]) == 300


# --- ship_md / audit_md / row helpers ----------------------------------------------------------

def test_ship_md_is_empty_when_ship_is_off():
    assert method.ship_md({"decision": "off"}) == []
    assert method.ship_md({"decision": None}) == []


def test_ship_md_lists_blockers_and_marks_empty_sections():
    sh = {"decision": "GO", "blockers": [], "recommended": [], "risks": [], "rollback": {"triggers": ["t1", "t2"], "procedure": ["p1"], "rto": "vài phút"},
          "personas": {"code-reviewer": {"status": "ok", "findings": [1], "dropped": 2}, "security-auditor": {"status": "not_run", "error": "x"}}}
    lines = method.ship_md(sh)
    assert lines[0] == "## Quyết định SHIP: GO"
    assert "- (không có)" in lines
    assert "- khi nào rollback: t1; t2" in lines and "- cách: p1" in lines and "- thời gian khôi phục: vài phút" in lines
    assert "- code-reviewer: ok, 1 phát hiện, bỏ 2 ngoài diff" in lines
    assert "- security-auditor: not_run (x)" in lines


def test_audit_md_is_empty_when_scan_did_not_run_and_marks_remainder():
    assert method.audit_md("T", None) == []
    r = {"status": "ok", "hard": ["h1"], "soft": ["s1"], "n_hard": 3, "n_soft": 2}
    lines = method.audit_md("T", r)
    assert lines[:2] == ["", "## T"]
    assert "- CHẶN h1" in lines and "- nên xem s1" in lines
    assert "- (còn 3 mục nữa, xem state.json)" in lines


def test_audit_md_without_hard_findings_says_none():
    lines = method.audit_md("T", {"status": "ok", "hard": [], "soft": [], "n_hard": 0, "n_soft": 0})
    assert "- không có mục chặn" in lines


def test_scan_row_is_partial_when_a_limit_note_is_given():
    r = {"status": "ok", "n_hard": 1, "n_soft": 2}
    st, ev = method._scan_row(r, "security", ["security:ok", "security:ok"], ["a", "b", "c"], "quét", "giới hạn")
    assert st == "MỘT PHẦN" and "gate qua ở 2/3 bước" in ev and ev.endswith("giới hạn")
    assert method._scan_row(r, "security", [], [], "quét")[0] == "OK"
    assert method._scan_row(None, "security", [], [], "quét") == ("THIẾU", "không chạy: không có")
    assert method._scan_row({"status": "error", "error": "e"}, "s", [], [], "q") == ("THIẾU", "không chạy: e")


def test_ship_row_reports_missing_decision_and_who_ran():
    assert method._ship_row({"decision": None}) == ("THIẾU", "không chạy: không có")
    assert method._ship_row({"decision": "GO", "blockers": [], "recommended": [], "small": True, "personas": {}}) == (
        "OK", "GO: 0 chặn, 0 nên sửa, có kế hoạch rollback; bỏ fan-out (đổi nhỏ)")
    assert method._ship_row({"decision": "NO-GO", "blockers": ["b"], "recommended": [], "personas": {}})[1].endswith(
        "không gọi persona (plan chưa đạt)")
    row = method._ship_row({"decision": "GO", "blockers": [], "recommended": [], "personas": {"a": {"status": "ok"}, "b": {"status": "not_run"}}})
    assert row[1].endswith("1/2 persona")


# --- coverage (the 16-step table) --------------------------------------------------------------

def test_coverage_has_sixteen_rows_numbered_in_order():
    rows = method.coverage({"analysis": analysis(), "brief": None, "plan_hash": "h"},
                           {"steps": done_plan(2), "integration": {"ok": True}, "security": clean_security(), "verify": clean_security(),
                            "review": {"status": "ok", "review": [], "simplify": []}, "ship": {"decision": "GO", "blockers": [], "recommended": [],
                                                                                              "small": True, "personas": {}}})
    assert [r[0] for r in rows] == list(range(1, 17))


def test_coverage_without_analysis_marks_the_reasoning_rows_missing():
    rows = method.coverage({"analysis": None, "brief": None}, {"steps": {}, "integration": None, "review": {}, "ship": {}})
    by_name = {r[1]: r for r in rows}
    assert by_name["Thinking Why (nguyên nhân gốc)"][2] == "THIẾU"
    assert by_name["Spec"][2] == "THIẾU"
    assert by_name["Research"][2] == "THIẾU"
    assert by_name["Interview (làm rõ yêu cầu)"][2] == "THIẾU"
    assert by_name["Ship (GO/NO-GO)"][2] == "THIẾU"


def test_coverage_is_ok_for_research_and_partial_for_reasoning_the_harness_cannot_verify():
    rows = method.coverage({"analysis": analysis(), "brief": None},
                           {"steps": done_plan(1), "integration": {"ok": True}, "security": clean_security(), "verify": clean_security(), "review": {}, "ship": {}})
    by_name = {r[1]: r for r in rows}
    assert by_name["Research"][2:4] == ("OK", "1 file dẫn chứng, đều tồn tại ở base")
    assert by_name["Thinking Why (nguyên nhân gốc)"][2] == "MỘT PHẦN"
    assert by_name["Spec"][2] == "MỘT PHẦN"
    assert by_name["Test"][2] == "OK"


def test_scout_drops_a_quote_shorter_than_three_characters_even_when_it_is_on_a_line(tmp_path):
    (tmp_path / "a.py").write_text("ab = 1\nxyz = 2\n")
    obj = {"facts": [{"file": "a.py", "line": 1, "quote": "ab", "note": "short"}, {"file": "a.py", "line": 2, "quote": "xyz", "note": "ok"}]}
    out = method.parse_scout(obj, str(tmp_path))
    assert [f["quote"] for f in out["facts"]] == ["xyz"]
    assert out["dropped"] == 1


def test_scout_with_a_file_name_that_is_not_a_string_is_dropped(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    out = method.parse_scout({"facts": [{"file": 7, "line": 1, "quote": "x = 1", "note": ""}]}, str(tmp_path))
    assert out["facts"] == [] and out["dropped"] == 1


# --- mutation follow-ups: scout file reading, line hints, field names and caps -----------------

def test_scout_reads_a_file_with_a_stray_non_utf8_byte(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x = 1\n\xff\nthe quote here\n")
    out = method.parse_scout({"facts": [{"file": "a.py", "quote": "the quote here"}]}, str(tmp_path))
    assert [(f["file"], f["line"]) for f in out["facts"]] == [("a.py", 3)]


def test_a_line_hint_of_eighteen_digits_is_used_and_nineteen_is_ignored(tmp_path):
    (tmp_path / "a.py").write_text("qqq\nqqq\n")
    near = method.parse_scout({"facts": [{"file": "a.py", "quote": "qqq", "line": "9" * 18}]}, str(tmp_path))
    ignored = method.parse_scout({"facts": [{"file": "a.py", "quote": "qqq", "line": "9" * 19}]}, str(tmp_path))
    assert near["facts"][0]["line"] == 2  # the hint points past the first hit, so the nearer (later) one wins
    assert ignored["facts"][0]["line"] == 1  # too long to trust: the first hit


def test_review_not_run_answer_carries_an_error_text():
    r = method.parse_review({"review": "nope"}, ["a.py"])
    assert r["status"] == "not_run" and r["error"]


def test_review_item_keeps_every_field_under_its_own_name():
    obj = {"review": [{"file": "a.py", "line": 7, "severity": "Medium", "problem": "p1", "fix": "f1"}],
           "simplify": [{"file": "a.py", "what": "drop x"}]}
    r = method.parse_review(obj, ["a.py"])
    assert r["review"] == [{"file": "a.py", "line": "7", "severity": "medium", "problem": "p1", "fix": "f1"}]
    assert r["simplify"] == [{"file": "a.py", "what": "drop x"}]


def test_persona_finding_has_exactly_its_five_fields_and_cuts_problem_and_fix_at_250():
    obj = {"findings": [{"file": "./a.py", "line": 3, "severity": "HIGH", "problem": "p" * 300, "fix": "f" * 300}]}
    f = method.parse_persona("security-auditor", obj, ["a.py"])["findings"][0]
    assert f == {"file": "a.py", "line": "3", "severity": "high", "problem": "p" * 250, "fix": "f" * 250}
