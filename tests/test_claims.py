"""Claims check: analysis.md is written, research files are real, and the claimed PASS/FAIL is compared with a rerun of the acceptance."""

import json
import os
import pathlib
import re
import sys

import pytest
from test_plan import env, step  # noqa: F401  (env: shared fake-agent fixture)

from flow_engine import claims, plan

ANALYSIS = {
    "research": [{"file": "README.md", "finding": "x"}],
    "root_cause": "r",
    "approach": "a",
    "alternatives": [],
    "fix": "f",
    "blast_radius": {"affected": [], "risks": "none"},
    "spec": "s",
}

HEADINGS = ["# Phân tích (analysis)", "## Research", "## Root cause", "## Approach", "## Alternatives", "## Fix", "## Blast radius", "## Spec"]


def full_analysis():
    return {
        "research": [{"file": "flow_engine/plan.py", "finding": "create writes plan.json"}],
        "root_cause": "the report trusts the agent",
        "approach": "compare with a rerun",
        "alternatives": [{"option": "ask the model again", "rejected_because": "same model, same blind spot"}],
        "fix": "claims.machine_check",
        "blast_radius": {"affected": ["flow_engine/plan.py"], "risks": "a false block on a true 90% pass"},
        "spec": "PASS and FAIL are compared",
    }


def test_write_analysis_has_every_heading(tmp_path):
    path = claims.write_analysis(tmp_path, full_analysis())
    assert path == tmp_path / "analysis.md"
    text = path.read_text(encoding="utf-8")
    for heading in HEADINGS:
        assert heading in text
    assert "- `flow_engine/plan.py`: create writes plan.json" in text
    assert not list(tmp_path.glob(".analysis-*"))


def test_write_analysis_redacts_secret_shapes(tmp_path):
    key = "".join(["sk", "-ant", "-", "Q1w2E3r4T5y6U7i8O9p0"])
    analysis = full_analysis()
    analysis["fix"] = f"use {key} for the call"
    text = claims.write_analysis(tmp_path, analysis).read_text(encoding="utf-8")
    assert key not in text
    assert "[REDACTED]" in text


def test_falsy_analysis_writes_nothing(tmp_path):
    assert claims.write_analysis(tmp_path, None) is None
    assert claims.write_analysis(tmp_path, {}) is None
    assert claims.write_analysis(tmp_path, "not a dict") is None
    assert list(tmp_path.iterdir()) == []


def test_check_research_flags_bad_paths_and_accepts_real_file(tmp_path):
    (tmp_path / "real.py").write_text("x = 1\n")
    analysis = {"research": [
        {"file": "/etc/passwd", "finding": "x"},
        {"file": "../x", "finding": "x"},
        {"file": "missing.py", "finding": "x"},
        {"file": "real.py", "finding": "x"},
    ]}
    problems = claims.check_research(analysis, tmp_path)
    assert problems == ["research không căn cứ: /etc/passwd", "research không căn cứ: ../x", "research không căn cứ: missing.py"]


def research_of(file):
    return {"research": [{"file": file, "finding": "x"}]}


def test_drive_letter_path_is_rejected(tmp_path):
    (tmp_path / "x.py").write_text("x = 1\n")
    assert len(claims.check_research(research_of("C:/x.py"), tmp_path)) == 1
    assert len(claims.check_research(research_of("C:x.py"), tmp_path)) == 1


def test_backslash_path_is_rejected(tmp_path):
    (tmp_path / "flow_engine").mkdir()
    (tmp_path / "flow_engine" / "claims.py").write_text("x = 1\n")
    assert len(claims.check_research(research_of("flow_engine\\claims.py"), tmp_path)) == 1


def test_dotdot_and_absolute_are_rejected(tmp_path):
    assert len(claims.check_research(research_of("../x"), tmp_path)) == 1
    assert len(claims.check_research(research_of("/etc/passwd"), tmp_path)) == 1


def test_symlink_to_outside_file_is_rejected(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    try:
        os.symlink(outside, wt / "link.txt")
    except OSError:
        pytest.skip("symlinks are not available here")
    assert len(claims.check_research(research_of("link.txt"), wt)) == 1


def test_real_file_is_accepted(tmp_path):
    (tmp_path / "README.md").write_text("hello\n")
    assert claims.check_research(research_of("README.md"), tmp_path) == []


def test_check_analysis_ok_when_untouched(tmp_path):
    claims.write_analysis(tmp_path, ANALYSIS)
    assert claims.check_analysis(tmp_path, {}, ANALYSIS) == []


def test_check_analysis_detects_an_edited_file(tmp_path):
    claims.write_analysis(tmp_path, ANALYSIS)
    (tmp_path / "analysis.md").write_text("changed", encoding="utf-8")
    problems = claims.check_analysis(tmp_path, {}, ANALYSIS)
    assert len(problems) == 1
    assert "analysis.md" in problems[0]


def test_check_analysis_uses_state_hash_first(tmp_path):
    claims.write_analysis(tmp_path, ANALYSIS)
    problems = claims.check_analysis(tmp_path, {"analysis_sha": "deadbeef"}, ANALYSIS)
    assert len(problems) == 1


def test_analysis_text_is_redacted():
    key = "".join(["sk", "-ant", "-", "Q1w2E3r4T5y6U7i8O9p0"])
    analysis = dict(ANALYSIS, root_cause=f"leaked {key} here")
    text = claims.analysis_text(analysis)
    assert key not in text
    assert "[REDACTED]" in text


def make_plan(*statuses):
    steps = [{"id": f"s{i}", "acceptance": "python3 -m pytest -q"} for i in range(1, len(statuses) + 1)]
    state = {"steps": {f"s{i}": {"status": st} for i, st in enumerate(statuses, 1)}}
    return {"steps": steps}, state


def accept_with(ok):
    return lambda step, wt: {"ok": ok}


def test_matching_claim_has_match_true(tmp_path):
    plan, state = make_plan("done")
    res = claims.machine_check(plan, state, accept_with(True), tmp_path, {"s1": "PASS"})
    assert res["rows"] == [{"step": "s1", "claimed": "PASS", "actual": True, "match": True}]
    assert res["ok"] is True and res["blockers"] == []


def test_pass_claim_with_failing_acceptance_is_blocker(tmp_path):
    plan, state = make_plan("done")
    res = claims.machine_check(plan, state, accept_with(False), tmp_path, {"s1": "PASS"})
    assert res["ok"] is False
    assert res["rows"][0]["match"] is False
    assert res["blockers"] == ["claims: bước s1 khai PASS nhưng acceptance chạy lại cho FAIL"]


def test_fail_claim_with_passing_acceptance_is_blocker(tmp_path):
    plan, state = make_plan("done")
    res = claims.machine_check(plan, state, accept_with(True), tmp_path, {"s1": "FAIL"})
    assert res["ok"] is False
    assert res["blockers"] == ["claims: bước s1 khai FAIL nhưng acceptance chạy lại cho PASS"]


def test_no_claim_gives_no_match_and_no_blocker(tmp_path):
    plan, state = make_plan("done")
    res = claims.machine_check(plan, state, accept_with(False), tmp_path, None)
    assert res["rows"][0]["claimed"] is None
    assert res["rows"][0]["match"] is None
    assert res["ok"] is True


def test_unknown_claim_value_becomes_no_claim(tmp_path):
    plan, state = make_plan("done")
    res = claims.machine_check(plan, state, accept_with(False), tmp_path, {"s1": "maybe"})
    assert res["rows"][0]["claimed"] is None
    assert res["ok"] is True


def test_pending_step_is_skipped(tmp_path):
    plan, state = make_plan("pending")
    res = claims.machine_check(plan, state, accept_with(False), tmp_path, {"s1": "PASS"})
    assert res["rows"] == []
    assert res["ok"] is True


def test_verified_line_keeps_verbatim_quote_and_nearest_hit(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    assert claims.verified_line(tmp_path, "a.py", "x = 1", want=3) == 3
    assert claims.verified_line(tmp_path, "a.py", "x = 1", want=1) == 1
    assert claims.verified_line(tmp_path, "a.py", "y = 2") == 2
    assert claims.verified_line(tmp_path, "a.py", "y = 3") is None  # not in the file: not verified
    assert claims.verified_line(tmp_path, "a.py", "x") is None  # shorter than 3 characters


def test_verified_line_rejects_dotdot_symlink_missing(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "secret.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    (root / "link.py").symlink_to(outside)
    (root / "sub").mkdir()
    for bad in ["../secret.py", str(outside), "link.py", "missing.py", "sub", "sub/../a.py"]:
        assert claims.verified_line(root, bad, "x = 1") is None, bad
    assert claims.verified_line(root, "a.py", "x = 1") == 1


def test_tag_citations_marks_only_unverified(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    text = 'Checked a.py:1 "x = 1" and a.py:1 "never written" and a.py:9'
    h = claims.build_handoff("s1", text, str(tmp_path))
    assert [c["verified"] for c in h["citations"]] == [True, False, False]
    out = claims.render_handoff(h)
    assert 'a.py:1 "x = 1"' in out and 'a.py:1 "x = 1" [UNVERIFIED]' not in out
    assert 'a.py:1 "never written" [UNVERIFIED]' in out
    assert "a.py:9 [UNVERIFIED]" in out
    assert out == claims.tag_citations(text, str(tmp_path))  # nothing dropped, same tags for free text


@pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts (the launcher is a #!/bin/sh file Windows cannot exec)")
@pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts (the launcher is a #!/bin/sh file Windows cannot exec)")
def test_handoff_is_stored_in_state(env):
    env.script([step("s1", files=["a.py"], acc="test -f a.py")],
               {"s1": {"files": {"a.py": "x = 1\n"}, "reply": 'REFLECTION: wrote it. a.py:1 "x = 1" and a.py:1 "not here"'}})
    pid = plan.create("g")
    assert plan.approve(pid, wait_for=True) == "done"
    st = json.loads((env.home / "plans" / pid / "state.json").read_text(encoding="utf-8"))
    h = st["steps"]["s1"]["handoff"]
    assert h["step"] == "s1" and "Changed files: a.py." in h["summary"] and "REFLECTION: wrote it" in h["summary"]  # facts first, then the agent's own REFLECTION line
    assert [(c["file"], c["line"], c["quote"], c["verified"]) for c in h["citations"]] == [
        ("a.py", 1, "x = 1", True), ("a.py", 1, "not here", False)]


FAKE_KEY = "sk-ant-FAKE1234567890ABCDEF"


def test_backslash_and_dotdot_cites_are_tagged_not_verified(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    for text in ['sub\\a.py:1 "x = 1"', 'sub\\..\\a.py:1 "x = 1"']:
        h = claims.build_handoff("s1", text, str(tmp_path))
        assert h["citations"] and not any(c["verified"] for c in h["citations"]), text
        assert "[UNVERIFIED]" in claims.render_handoff(h), text


def test_absolute_in_root_cite_verifies_and_outside_does_not(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    h = claims.build_handoff("s1", f'{tmp_path}/a.py:1 "x = 1"', str(tmp_path))
    assert h["citations"][0]["verified"] is True and h["citations"][0]["file"] == f"{tmp_path}/a.py"
    h2 = claims.build_handoff("s1", '/etc/hostname:1 "x = 1"', str(tmp_path))
    assert not any(c["verified"] for c in h2["citations"])


def test_inner_quote_does_not_verify_as_a_prefix(tmp_path):
    (tmp_path / "a.py").write_text('x = "1"\n', encoding="utf-8")
    h = claims.build_handoff("s1", 'a.py:1 "x = "1""', str(tmp_path))
    assert not any(c["verified"] for c in h["citations"])
    assert "[UNVERIFIED]" in claims.render_handoff(h)


def test_unreadable_cited_file_is_unverified_not_an_error(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")

    def denied(self, *a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(pathlib.Path, "read_text", denied)
    h = claims.build_handoff("s1", 'a.py:1 "x = 1"', str(tmp_path))
    assert h["citations"][0]["verified"] is False


def test_summary_and_stored_quote_are_redacted(tmp_path):
    (tmp_path / "a.py").write_text(f"key = {FAKE_KEY}\n", encoding="utf-8")
    h = claims.build_handoff("s1", f'Used {FAKE_KEY}. a.py:1 "key = {FAKE_KEY}"', str(tmp_path))
    assert FAKE_KEY not in json.dumps(h)
    assert h["citations"][0]["verified"] is True  # checked on the raw quote, stored redacted


def test_citations_recognize_more_extensions_and_upper_case(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.cpp").write_text("int x = 1;\n", encoding="utf-8")
    h = claims.build_handoff("s1", 'src/main.cpp:1 "int x = 1;" and Util.PY:1 "nope"', str(tmp_path))
    assert [(c["file"], c["verified"]) for c in h["citations"]] == [("src/main.cpp", True), ("Util.PY", False)]


def test_parse_scout_keeps_an_absolute_path_inside_the_worktree(tmp_path):
    from flow_engine import method
    (tmp_path / "a.py").write_text("value = 1\n", encoding="utf-8")
    out = method.parse_scout({"facts": [{"file": str(tmp_path / "a.py"), "line": 1, "quote": "value = 1", "note": "n"}]}, str(tmp_path))
    assert len(out["facts"]) == 1 and out["facts"][0]["line"] == 1


def test_redaction_keeps_every_citation_and_tags_it_inline(tmp_path):
    """A secret-shaped file name must not hide the citation after it: matching runs on the raw text, the rendered text is built from the same spans."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    text = f'Done {FAKE_KEY}.py:1 "x = 1" and b.py:2 "nope"'
    h = claims.build_handoff("s1", text, str(tmp_path))
    assert len(h["citations"]) == 2 and [c["verified"] for c in h["citations"]] == [False, False]
    out = claims.render_handoff(h)
    assert FAKE_KEY not in out and FAKE_KEY not in json.dumps(h)
    assert '[REDACTED].py:1 "x = 1" [UNVERIFIED]' in out
    assert 'b.py:2 "nope" [UNVERIFIED]' in out
    assert out == claims.tag_citations(text, str(tmp_path))


def test_drive_prefixed_citations_are_recognised_and_unverified(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    text = 'C:\\wt\\a.py:1 "x = 1" and C:/wt/a.py:1 "x = 1"'
    h = claims.build_handoff("s1", text, str(tmp_path))
    assert [c["file"] for c in h["citations"]] == ["C:\\wt\\a.py", "C:/wt/a.py"]
    assert not any(c["verified"] for c in h["citations"])
    assert claims.render_handoff(h).count("[UNVERIFIED]") == 2


def test_urls_are_not_file_citations(tmp_path):
    h = claims.build_handoff("s1", 'see http://h/a.py:1 "x = 1"', str(tmp_path))
    assert h["citations"] == []


def test_more_file_names_are_recognised(tmp_path):
    h = claims.build_handoff("s1", 'main.tf:1 "x = 1" and Dockerfile:2 "FROM x" and app.dart:3 "void"', str(tmp_path))
    assert [c["file"] for c in h["citations"]] == ["main.tf", "Dockerfile", "app.dart"]


def test_old_shape_handoff_renders_and_redacts_the_summary():
    """A handoff written before `shown` existed (stored with an unredacted summary, possibly without citations) must still render, and redacted."""
    token = "ghp_" + "a" * 36
    old = {"step": "s1", "summary": f'Done {token}. a.py:1 "x = 1" and b.py:2 "nope"',
           "citations": [{"file": "a.py", "line": 1, "quote": "x = 1", "verified": True},
                         {"file": "b.py", "line": 2, "quote": "nope", "verified": False}]}
    out = claims.render_handoff(old)
    assert token not in out
    assert 'a.py:1 "x = 1"' in out and 'b.py:2 "nope" [UNVERIFIED]' in out and out.count("[UNVERIFIED]") == 1
    bare = claims.render_handoff({"step": "s1", "summary": f"ok {token}"})
    assert token not in bare and bare.startswith("ok ")


def test_pem_split_by_a_citation_leaks_nothing_and_the_cite_is_still_listed(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    body = "MIIEpAIBAAKCAQEAw0KQnH3vP9xYzLmN"
    text = f'-----BEGIN PRIVATE KEY-----\n{body}\na.py:9 "nope"\n{body}\n-----END PRIVATE KEY-----'
    h = claims.build_handoff("s1", text, str(tmp_path))
    r = claims.render_handoff(h)
    assert body not in r and body not in json.dumps(h)
    assert '- a.py:9 "nope" [UNVERIFIED]' in r  # inside a redacted region: not inline, but listed and tagged


def test_the_500_char_cut_never_splits_a_citation(tmp_path):
    text = "x" * 480 + ' ghost.py:4 "not there" tail'
    h = claims.build_handoff("s1", text, str(tmp_path))
    assert len(h["summary"]) <= 500
    assert "ghost.py" not in h["summary"] and "[UNVER" not in h["summary"]
    assert '- ghost.py:4 "not there" [UNVERIFIED]' in claims.render_handoff(h)


def test_old_record_tags_by_exact_match_not_by_order():
    """A record written before `shown`: a cite is verified only when it matches a stored verified citation exactly (file, line, quote)."""
    old = {"step": "s1", "summary": 'Done. a.py:1 "x = 1" and b.py:2 "nope" and c.py:3 "zzz"',
           "citations": [{"file": "b.py", "line": 2, "quote": "nope", "verified": False},
                         {"file": "a.py", "line": 1, "quote": "x = 1", "verified": True}]}
    out = claims.render_handoff(old)
    assert 'a.py:1 "x = 1" and' in out  # verified, matched exactly: untagged even though the order differs
    assert 'b.py:2 "nope" [UNVERIFIED]' in out
    assert 'c.py:3 "zzz" [UNVERIFIED]' in out  # no stored citation: tagged


def test_two_thousand_citations_render_within_the_cap_and_none_is_untagged(tmp_path):
    text = " ".join(f'f{i}.py:{i} "nope{i}"' for i in range(2000))
    h = claims.build_handoff("s1", text, str(tmp_path))
    out = claims.render_handoff(h)
    assert len(out) <= 1500
    assert "more citations not listed" in out and "unverified)" in out
    assert len(h["citations"]) <= h["shown"] + 10  # what is stored: the inline ones and at most 10 more
    assert len(json.dumps(h)) < 6000
    for line in out.split("\n")[1:]:
        if line.startswith("- "):
            assert line.endswith("[UNVERIFIED]"), line


def test_huge_digit_runs_and_a_sentinel_byte_do_not_crash(tmp_path):
    import sys
    big = "9" * 5000
    limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(4300)
    try:
        h = claims.build_handoff("s1", f'a.py:{big} "x = 1" and \x01{big}\x01 more', str(tmp_path))
        assert "\x01" not in claims.render_handoff(h)
        legacy = {"step": "s1", "summary": f'a.py:{big} "x"', "citations": [{"file": "a.py", "line": big, "quote": "x", "verified": False}]}
        assert "[UNVERIFIED]" in claims.render_handoff(legacy)
    finally:
        if limit is not None:
            sys.set_int_max_str_digits(limit)


def test_line_numbers_longer_than_nine_digits_are_not_lines():
    assert claims._line_no("9" * 5000) is None and claims._line_no("12") == 12 and claims._line_no("x1") is None


@pytest.mark.parametrize("name", ["a" * 300 + ".py", "b" * 5000 + ".py"])
def test_hostile_file_names_are_unverified_not_errors(tmp_path, name):
    (tmp_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
    assert claims.inside_root(tmp_path, name) is None
    assert claims.verified_line(tmp_path, name, "x = 1") is None
    h = claims.build_handoff("s1", f'{name}:1 "x = 1" and ok.py:1 "x = 1"', str(tmp_path))
    assert [c["verified"] for c in h["citations"]] == [False, True]
    assert "[UNVERIFIED]" in claims.render_handoff(h)


def test_a_nul_byte_anywhere_in_a_cite_is_never_verified(tmp_path):
    """a.py exists with `x = 1`. Each form below is a citation the agent did not write literally, so none may verify."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    for text in ['a\x00.py:1 "x = 1"', 'a.py\x00:1 "x = 1"', 'a.py:1 "x\x00 = 1"', 'a.py:1 "x = 1\x00"']:
        h = claims.build_handoff("s1", text, str(tmp_path))
        assert h["citations"], repr(text)
        assert not any(c["verified"] for c in h["citations"]), repr(text)
        out = claims.render_handoff(h)
        assert "[UNVERIFIED]" in out and "\x00" not in out, repr(text)


def test_persona_line_and_planner_line_survive_hostile_names(tmp_path):
    from flow_engine import method, plan
    for name in ["a" * 297 + ".py", "a\x00.py"]:  # 300 characters: the longest name a finding keeps
        assert method._persona_line(tmp_path, name, "1") is None
        out = method.parse_persona("code-reviewer", {"findings": [{"file": name, "line": 1, "severity": "high", "problem": "p", "fix": "f"}]}, [name], wt=str(tmp_path))
        assert len(out["findings"]) == 1 and out["findings"][0]["line"] is None
    analysis = {"research": [{"file": "a.py", "finding": "a.py:" + "9" * 5000 + ' "x"'}]}
    assert plan._content_claims(analysis)[0]["line"] is None


def test_render_is_a_hard_cap_with_its_count_line():
    h = {"step": "s1", "summary": "x" * 1490, "citations": [{"file": "b.py", "line": 2, "quote": "nope", "verified": False}],
         "shown": 0, "spans": [], "more": 3, "more_unverified": 1}
    out = claims.render_handoff(h)
    assert len(out) <= 1500
    assert "more citations not listed (1 unverified)" in out
    assert "- b.py:2" in out and "[UNVERIFIED]" in out


def test_legacy_record_with_a_sentinel_run_does_not_crash():
    legacy = {"step": "s1", "summary": "a\x01" + "9" * 5000 + "\x01 b.py:1 \"nope\"", "citations": [{"file": "b.py", "line": 1, "quote": "nope", "verified": False}]}
    out = claims.render_handoff(legacy)
    assert "\x01" not in out and "[UNVERIFIED]" in out


def test_a_control_byte_makes_every_citation_unverified(tmp_path):
    """Fail closed: a NUL (or another C0 byte) anywhere in the text marks every citation in it unverified, whatever its position."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    for text in [' \x00a.py:1 "x = 1"', 'x\x00a.py:1 "x = 1"', 'a.py:1 "x = 1" and later \x00 more text']:
        h = claims.build_handoff("s1", text, str(tmp_path))
        assert h["citations"] and not any(c["verified"] for c in h["citations"]), repr(text)
        out = claims.render_handoff(h)
        assert "[UNVERIFIED]" in out and "\x00" not in out and "\u2400" in out, repr(text)


def test_a_control_byte_is_removed_and_counted_in_the_text(tmp_path):
    h = claims.build_handoff("s1", "step a\x00b done", str(tmp_path))
    assert claims.render_handoff(h) == "step ab done [1 control chars removed \u2400]"


def test_a_secret_split_by_a_nul_is_redacted_in_render_and_json(tmp_path):
    h = claims.build_handoff("s1", "key sk-AAAA\x00BBBB1234567890 and more", str(tmp_path))
    out = claims.render_handoff(h)
    dumped = json.dumps(h)
    for text in (out, dumped):
        assert "AAAA" not in text and "BBBB1234567890" not in text, text
    assert "[REDACTED]" in out


INVIS_CHARS = ["\x01", "\x00", "\x07", "\x7f", "\x9b", "\r", "\u200b", "\ufeff", "\u202e"]


@pytest.mark.parametrize("c", INVIS_CHARS)
@pytest.mark.parametrize("place", ["path", "after_ext", "quote", "before", "far"])
def test_an_invisible_char_in_any_place_leaves_every_citation_unverified(tmp_path, c, place):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    text = {
        "path": f'a{c}.py:1 "x = 1"',
        "after_ext": f'a.py{c}:1 "x = 1"',
        "quote": f'a.py:1 "x{c} = 1"',
        "before": f'{c}a.py:1 "x = 1"',
        "far": f'a.py:1 "x = 1" and later {c}',
    }[place]
    h = claims.build_handoff("s1", text, str(tmp_path))
    assert h["citations"] and not any(x["verified"] for x in h["citations"]), text
    out = claims.render_handoff(h)
    assert "[UNVERIFIED]" in out and "[1 control chars removed \u2400]" in out, repr(out)
    assert not any(ch in out for ch in INVIS_CHARS if ch not in "\r"), repr(out)
    assert "\r" not in out
    assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\ufeff]", h["summary"]), repr(h["summary"])


def test_a_big_run_of_control_bytes_is_counted_and_the_cap_holds(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    h = claims.build_handoff("s1", "sk-AAAA" + "\x00" * 5000 + "BBBB1234567890 and a.py:1 \"x = 1\"", str(tmp_path))
    out = claims.render_handoff(h)
    assert "[5000 control chars removed \u2400]" in out
    assert "AAAA" not in out and "BBBB1234567890" not in out and "[REDACTED]" in out
    assert len(out) <= 1500


def test_clean_text_is_unchanged(tmp_path):
    h = claims.build_handoff("s1", "step a done\n\tline two", str(tmp_path))
    assert claims.render_handoff(h) == "step a done\n\tline two"


@pytest.mark.parametrize("text, leak", [
    ("key sk-AAAA\u200bBBBB1234567890 end", "BBBB1234567890"),
    ("tok ghp_AAAA\x00BBBBCCCCDDDDEEEEFFFFGGGGHHHHIIII1234 end", "BBBBCCCC"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIab\x00cdef\n-----END RSA PRIVATE KEY-----", "cdef"),
])
def test_a_secret_split_by_an_invisible_char_is_redacted_in_render_and_json(tmp_path, text, leak):
    h = claims.build_handoff("s1", text, str(tmp_path))
    out = claims.render_handoff(h)
    for shown in (out, json.dumps(h, ensure_ascii=False)):
        assert leak not in shown, shown
    assert "[REDACTED]" in out


def _tampered_cases(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    good = claims.build_handoff("s1", 'a.py:1 "x = 1" end', str(tmp_path))
    assert good["citations"][0]["verified"] is True
    return good


@pytest.mark.parametrize("c", ["\x00", "​"])
def test_a_tampered_current_record_is_never_shown_verified(tmp_path, c):
    good = _tampered_cases(tmp_path)
    cases = {
        "summary": dict(good, summary=good["summary"].replace("a.py", "a" + c + ".py")),
        "file": dict(good, citations=[dict(good["citations"][0], file="a" + c + ".py")]),
        "quote": dict(good, citations=[dict(good["citations"][0], quote="x = 1" + c)]),
    }
    for where, h in cases.items():
        out = claims.render_handoff(h)
        assert "[UNVERIFIED]" in out and "[1 control chars removed ␀]" in out, (where, out)
        assert "\x00" not in out and "​" not in out, (where, repr(out))


@pytest.mark.parametrize("c", ["\x00", "​"])
def test_a_tampered_legacy_record_is_never_shown_verified(tmp_path, c):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    cases = {
        "summary": {"step": "s", "summary": 'a' + c + '.py:1 "x = 1" ok',
                    "citations": [{"file": "a.py", "line": 1, "quote": "x = 1", "verified": True}]},
        "file": {"step": "s", "summary": 'a.py:1 "x = 1" ok',
                 "citations": [{"file": "a" + c + ".py", "line": 1, "quote": "x = 1", "verified": True}]},
        "quote": {"step": "s", "summary": 'a.py:1 "x = 1" ok',
                  "citations": [{"file": "a.py", "line": 1, "quote": "x = 1" + c, "verified": True}]},
    }
    for where, h in cases.items():
        out = claims.render_handoff(h)
        assert "[UNVERIFIED]" in out and "␀" in out, (where, out)
        assert "\x00" not in out and "​" not in out, (where, repr(out))


def test_an_odd_typed_stored_citation_is_unverified(tmp_path):
    good = _tampered_cases(tmp_path)
    h = dict(good, citations=[dict(good["citations"][0], file=None)])
    out = claims.render_handoff(h)
    assert "[UNVERIFIED]" in out, out


def test_a_nul_after_a_colon_is_never_verified(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    h = claims.build_handoff("s1", ':\x00a.py:1 "x = 1"', str(tmp_path))
    assert not any(c["verified"] for c in h["citations"])
    assert "[1 control chars removed \u2400]" in claims.render_handoff(h)


def test_a_non_string_summary_is_never_shown_verified(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    good = claims.build_handoff("s1", 'a.py:1 "x = 1" end', str(tmp_path))
    out = claims.render_handoff(dict(good, summary=42))
    assert "[UNVERIFIED]" in out and "record not trusted" in out, out


@pytest.mark.parametrize("field, value", [("shown", 10**18), ("shown", -5), ("shown", "x" * 50),
                                          ("more", -5), ("more", 10**18), ("more_unverified", "huge")])
def test_odd_counts_in_a_stored_record_poison_it(tmp_path, field, value):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    good = claims.build_handoff("s1", 'a.py:1 "x = 1" end', str(tmp_path))
    out = claims.render_handoff(dict(good, **{field: value}))
    assert "[UNVERIFIED]" in out and "record not trusted" in out, (field, out[:200])
    assert len(out) <= 1500


def test_a_citation_with_extra_keys_is_not_trusted(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    good = claims.build_handoff("s1", 'a.py:1 "x = 1" end', str(tmp_path))
    h = dict(good, citations=[dict(good["citations"][0], shown=10**18, more=-5)])
    out = claims.render_handoff(h)
    assert "[UNVERIFIED]" in out and "record not trusted" in out, out
    assert 'a.py:1 "x = 1" [UNVERIFIED]' in out, out
