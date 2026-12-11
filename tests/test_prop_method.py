"""Property tests for flow_engine/method.py: the SHIP merge (decide), the reply parsers (parse_review, parse_persona, parse_scout).

Each test names, in its docstring, the mutation it would kill.
"""

import json
import tempfile
from pathlib import Path

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from flow_engine import method
from flow_engine.planbase import PlanError, extract_json

SET = settings(max_examples=150, deadline=None, database=None, derandomize=True)
PERSONAS = tuple(method.PERSONAS)
SEV = method.SEV
CHANGED = ["a.py", "pkg/b.py", "README.md"]

# --- decide(): the merge phase -----------------------------------------------------------------------------------------

FINDING = st.fixed_dictionaries({
    "file": st.sampled_from(CHANGED),
    "line": st.integers(0, 50).map(str),
    "severity": st.sampled_from(SEV),
    "problem": st.just("p"),
    "fix": st.just("f"),
})
RFINDING = st.fixed_dictionaries({
    "file": st.sampled_from(CHANGED),
    "line": st.integers(0, 9).map(str),
    "severity": st.sampled_from(["high", "medium", "low"]),
    "problem": st.just("p"),
    "fix": st.just("f"),
})
# ~90% true per flag, so roughly 40% of the draws of the implication test below are GO (not vacuous)
FLAG = st.sampled_from([True] * 9 + [False])
INJECT = st.one_of(*([st.none()] * 8 + [st.tuples(st.sampled_from(PERSONAS), FINDING)]))


def _scan(ok=True):
    return {"status": "ok", "hard": [], "soft": [], "n_hard": 0, "n_soft": 0} if ok else {"status": "not_run", "error": "x"}


def _go_personas(ok=None):
    """Every persona ran and found nothing; ok maps a persona name to False to make that one not run."""
    ok = ok or {}
    return {n: ({"status": "ok", "findings": [], "dropped": 0, "rollback_triggers": []} if ok.get(n, True)
                else {"status": "not_run", "error": "boom"}) for n in PERSONAS}


def _go_state(done=True, integ=True, sec=True, verify=True):
    return {
        "steps": {"s1": {"status": "done" if done else "failed"}},
        "integration": {"ok": integ},
        "security": _scan(sec),
        "verify": _scan(verify),
    }


def _blocking(name, f):
    return f["severity"] == "critical" or (name == "security-auditor" and f["severity"] == "high")


def _add(personas, name, extra):
    out = {n: dict(r) for n, r in personas.items()}
    out[name] = {**out[name], "findings": out[name]["findings"] + list(extra)}
    return out


@SET
@given(st.sampled_from(PERSONAS), st.lists(FINDING, max_size=3), st.lists(FINDING, max_size=3), st.lists(RFINDING, max_size=2))
def test_added_finding_never_turns_no_go_into_go(name, f1, f2, review):
    """decide monotone from a GO base: adding findings never turns NO-GO into GO; NO-GO exactly when a finding is critical,
    or a security-auditor high, or a review high on a line.
    Kills: a blocker check removed or inverted, or a reset of the blockers list."""
    rev = {"status": "ok", "review": review}
    p1 = _add(_go_personas(), name, f1)
    p2 = _add(p1, name, f2)
    d1 = method.decide({}, _go_state(), p1, ["a.py"], False, rev)
    d2 = method.decide({}, _go_state(), p2, ["a.py"], False, rev)
    if d1["decision"] == "NO-GO":
        assert d2["decision"] == "NO-GO"
    want_no_go = any(r["severity"] == "high" and int(r["line"]) > 0 for r in review) or any(_blocking(name, f) for f in f1 + f2)
    assert (d2["decision"] == "NO-GO") == want_no_go
    event("decision=" + d2["decision"])


@SET
@given(FLAG, FLAG, FLAG, FLAG, FLAG, FLAG, FLAG, FLAG, INJECT)
def test_go_implies_diff_done_steps_integration_and_every_persona_ran(done, files, integ, sec, verify, p_cr, p_sec, p_test, inject):
    """decide GO iff every precondition holds (non-empty diff, all steps done, integration ok, security and verify ok, every persona ran)
    and no blocking finding is injected; the GO implication is checked explicitly too.
    Kills: removing the empty-diff, unfinished-step, failed-integration or persona-not-run blocker."""
    ok = {"code-reviewer": p_cr, "security-auditor": p_sec, "test-engineer": p_test}
    personas = _go_personas(ok)
    blocking = False
    if inject is not None and personas[inject[0]]["status"] == "ok":
        personas = _add(personas, inject[0], [inject[1]])
        blocking = _blocking(inject[0], inject[1])
    fs = ["a.py"] if files else []
    v = method.decide({}, _go_state(done, integ, sec, verify), personas, fs, False, None)
    want = done and files and integ and sec and verify and all(ok.values()) and not blocking
    assert (v["decision"] == "GO") == bool(want)
    event("decision=" + v["decision"])
    if v["decision"] == "GO":
        assert fs
        assert all(e["status"] == "done" for e in _go_state(done, integ, sec, verify)["steps"].values())
        assert all(p["status"] == "ok" for p in personas.values())
        assert v["blockers"] == []


def test_clean_inputs_are_go_so_the_property_above_is_not_vacuous():
    """Guard: a fully clean run must reach GO, otherwise the GO implication above passes for the wrong reason.
    Kills: decide() that always answers NO-GO."""
    assert method.decide({}, _go_state(), _go_personas(), ["a.py"], False, None)["decision"] == "GO"


# --- parse_review ------------------------------------------------------------------------------------------------------

REVIEW_ITEM = st.fixed_dictionaries({
    "file": st.sampled_from(CHANGED + ["x/y.py"]),
    "line": st.integers(0, 9),
    "severity": st.sampled_from(["HIGH", "Medium", "low", "urgent", "critical", "", "high"]),
    "problem": st.just("p"),
    "fix": st.just("f"),
})


@SET
@given(st.lists(st.sampled_from(CHANGED), min_size=1, max_size=3, unique=True), st.lists(REVIEW_ITEM, max_size=6))
def test_review_keeps_only_diff_files_with_known_severities(changed, items):
    """parse_review: every kept finding is about a file in `changed`, has a severity in high/medium/low, and `dropped` counts the rest.
    Kills: the `in changed` filter removed, or the severity whitelist dropped."""
    res = method.parse_review({"review": items}, changed)
    assert res["status"] == "ok"
    assert all(r["file"] in changed for r in res["review"])
    assert all(r["severity"] in ("high", "medium", "low") for r in res["review"])
    assert res["dropped"] == sum(i["file"] not in changed for i in items)


@SET
@given(st.sampled_from(["HIGH", "Medium", "low", "urgent", "critical", "", "high", "LOW"]))
def test_unknown_review_severity_becomes_high(sev):
    """parse_review: unknown severity -> high (fail closed); known ones are lower-cased.
    Kills: fallback changed to low or medium (fail open)."""
    res = method.parse_review({"review": [{"file": "a.py", "line": 1, "severity": sev, "problem": "p", "fix": "f"}]}, ["a.py"])
    want = sev.lower() if sev.lower() in ("high", "medium", "low") else "high"
    assert res["review"][0]["severity"] == want


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG: flow_engine/method.py:172 file cut to 250 chars after the diff check, so a 251-300 char changed file is kept under a name not in the diff")
def test_review_file_name_longer_than_250_chars_is_kept_under_its_real_name():
    """Kills: the file field cut shorter than the 300-char diff-membership check."""
    name = "d" * 260 + ".py"
    res = method.parse_review({"review": [{"file": name, "line": 1, "severity": "high", "problem": "p", "fix": "f"}]}, [name])
    assert len(res["review"]) == 1 and all(r["file"] in [name] for r in res["review"])


@pytest.mark.xfail(strict=True, raises=TypeError, reason="BUG: flow_engine/method.py:178 edge_cases that is not a list (a number) raises TypeError instead of being ignored")
def test_review_non_list_edge_cases_does_not_raise():
    """Kills: the isinstance guard on edge_cases removed."""
    res = method.parse_review({"review": [], "edge_cases": 5}, ["a.py"])
    assert res["status"] == "ok" and res["edge_cases"] == []


# --- parse_persona -----------------------------------------------------------------------------------------------------

PFINDING = st.fixed_dictionaries({
    "file": st.sampled_from(["a.py", "./a.py", "README.md", "other.py"]),
    "line": st.integers(0, 99),
    "severity": st.sampled_from(["critical", "important", "high", "medium", "low", "suggestion", "CRITICAL", "weird", ""]),
    "problem": st.just("p"),
    "fix": st.just("f"),
})


@SET
@given(st.sampled_from(PERSONAS), st.lists(PFINDING, max_size=20))
def test_persona_keeps_the_12_most_severe_findings_in_the_diff(name, items):
    """parse_persona: at most 12 kept, they are the most severe of the in-diff findings, unknown severity counts as critical, `dropped` counts the rest.
    Kills: the [:12] cap before the sort, a flipped sort, unknown severity -> medium/low, or the diff filter removed."""
    changed = ["a.py", "README.md"]
    res = method.parse_persona(name, {"findings": items}, changed)
    mine = [i for i in items if i["file"].removeprefix("./") in changed]
    assert res["status"] == "ok" and res["dropped"] == len(items) - len(mine)
    assert len(res["findings"]) == min(12, len(mine))
    want = sorted(SEV.index(s if s in SEV else "critical") for s in (i["severity"].lower() for i in mine))
    assert [SEV.index(f["severity"]) for f in res["findings"]] == want[:12]
    assert all(f["file"] in changed for f in res["findings"])


NOT_SCHEMA = st.one_of(
    st.none(),
    st.integers(),
    st.text(max_size=20),
    st.lists(st.integers(), max_size=3),
    st.fixed_dictionaries({"findings": st.one_of(st.integers(), st.text(max_size=5))}),
    st.fixed_dictionaries({"findings": st.lists(st.one_of(st.integers(), st.text(max_size=5)), min_size=1, max_size=3)}),
)


@SET
@given(st.sampled_from(PERSONAS), NOT_SCHEMA)
def test_answer_that_is_not_the_findings_schema_is_not_run(name, obj):
    """parse_persona: a non-schema answer is not_run with no findings, never a silent ok (= GO).
    Kills: returning ok with an empty list for a non-schema answer."""
    res = method.parse_persona(name, obj, ["a.py"])
    assert res["status"] == "not_run" and "findings" not in res and res.get("error")


@pytest.mark.xfail(strict=True, raises=TypeError, reason="BUG: flow_engine/method.py:276 rollback_triggers that is not a list (a number) raises TypeError instead of being ignored")
def test_persona_non_list_rollback_triggers_does_not_raise():
    """Kills: the isinstance guard on rollback_triggers removed."""
    res = method.parse_persona("code-reviewer", {"findings": [], "rollback_triggers": 5}, ["a.py"])
    assert res["status"] in ("ok", "not_run")


# --- parse_scout -------------------------------------------------------------------------------------------------------

SCOUT_LINES = ["def f():", "    return 1", "x = 'hello world'", "# note", "y = 2"]


def _worktree(td):
    """A worktree with real files, a file outside it, and a symlink inside that points outside.
    Returns (root, outside, linked); linked is False only where the platform gave no symlink rights."""
    root = Path(td) / "wt"
    (root / "src" / "sub").mkdir(parents=True)
    (root / "src" / "a.py").write_text("def f():\n    return 1\nx = 'hello world'\n# note\n", encoding="utf-8")
    (root / "src" / "sub" / "b.py").write_text("y = 2\n", encoding="utf-8")
    outside = Path(td) / "outside.txt"
    outside.write_text("secret line here\n", encoding="utf-8")
    linked = True
    try:
        (root / "link.py").symlink_to(outside)
    except OSError:  # no symlink rights (Windows without developer mode)
        linked = False
    return root, outside, linked


def test_scout_line_is_corrected_to_where_the_quote_is():
    """parse_scout: the line number is moved to the line that really holds the quote.
    Kills: the line correction removed (the claimed line 1 is kept)."""
    with tempfile.TemporaryDirectory() as td:
        root, _, _ = _worktree(td)
        res = method.parse_scout({"facts": [{"file": "src/a.py", "line": 1, "quote": "x = 'hello world'", "note": ""}]}, str(root))
        assert res["facts"] == [{"file": "src/a.py", "line": 3, "quote": "x = 'hello world'", "note": ""}]


def test_scout_drops_facts_that_escape_the_worktree():
    """parse_scout: relative escape, absolute path and a symlink to outside are all dropped; a real file is kept.
    Kills: the is_relative_to check removed, or the path not resolved before the check (the symlink then passes)."""
    with tempfile.TemporaryDirectory() as td:
        root, outside, linked = _worktree(td)
        if not linked:
            pytest.skip("no symlink rights on this platform: the symlink-escape case is not exercised here")
        facts = [
            {"file": "../outside.txt", "line": 1, "quote": "secret line here", "note": ""},
            {"file": str(outside), "line": 1, "quote": "secret line here", "note": ""},
            {"file": "link.py", "line": 1, "quote": "secret line here", "note": ""},
            {"file": "src/a.py", "line": 1, "quote": "def f():", "note": ""},
        ]
        res = method.parse_scout({"facts": facts}, str(root))
        assert [f["file"] for f in res["facts"]] == ["src/a.py"] and res["dropped"] == 3


@pytest.mark.xfail(strict=True, raises=ValueError, reason="BUG: flow_engine/method.py:140 str.isdigit() accepts a superscript digit, int() then raises ValueError")
def test_scout_superscript_digit_line_does_not_raise():
    """Kills: the line parse changed to a check that accepts only ASCII digits (the fix) being reverted, or any non-digit line string reaching int()."""
    with tempfile.TemporaryDirectory() as td:
        root, _, _ = _worktree(td)
        res = method.parse_scout({"facts": [{"file": "src/a.py", "line": "²", "quote": "def f():", "note": ""}]}, str(root))
        assert res["facts"][0]["line"] == 1


def test_scout_kept_quote_is_verbatim_on_its_line_inside_the_worktree():
    """parse_scout: every kept fact resolves inside the worktree and its quote is on the line it names (verbatim).
    Kills: the quote check weakened to a case-insensitive or prefix match, or the escape check removed."""
    with tempfile.TemporaryDirectory() as td:
        root, outside, _ = _worktree(td)
        files = ["src/a.py", "./src/a.py", "src/sub/b.py", "src/sub/../a.py", "src", "missing.py", "../outside.txt", "link.py", str(outside)]
        fact = st.fixed_dictionaries({
            "file": st.sampled_from(files),
            "line": st.one_of(st.integers(-2, 8), st.text(max_size=3)),
            "quote": st.one_of(st.sampled_from(SCOUT_LINES + ["secret line here"]), st.text(max_size=12)),
            "note": st.text(max_size=10),
        })

        @SET
        @given(st.lists(fact, max_size=12))
        def check(facts):
            res = method.parse_scout({"facts": facts}, str(root))
            assert res["status"] == "ok" and res["dropped"] == len(facts) - len(res["facts"])
            for f in res["facts"]:
                p = (root / f["file"]).resolve()
                assert p.is_relative_to(root.resolve()) and p.is_file()
                lines = p.read_text(errors="ignore").splitlines()
                assert 1 <= f["line"] <= len(lines) and f["quote"] in lines[f["line"] - 1]

        check()


# --- fuzz: no parser raises anything the caller does not expect ---------------------------------------------------------

PARSERS = {
    "review": lambda obj, wt: method.parse_review(obj, ["a.py"]),
    "persona": lambda obj, wt: method.parse_persona("code-reviewer", obj, ["a.py"]),
    "scout": lambda obj, wt: method.parse_scout(obj, wt),
}
KEYS = st.one_of(
    st.sampled_from(["review", "simplify", "edge_cases", "findings", "rollback_triggers", "facts", "file", "line", "quote", "note", "severity", "problem", "fix", "what"]),
    st.text(max_size=6),
)
LEAF = st.one_of(st.none(), st.booleans(), st.integers(-5, 300), st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=12))
JSON = st.recursive(LEAF, lambda kids: st.lists(kids, max_size=3) | st.dictionaries(KEYS, kids, max_size=4), max_leaves=25)
TOP = st.dictionaries(KEYS, JSON, max_size=5)


@pytest.mark.parametrize("which", ["review", "persona", "scout"])
def test_recursive_json_answers_return_a_status_and_never_raise(which):
    """Each parser on json.dumps of recursive JSON (through extract_json, the caller's path): returns a dict with a status, never raises.
    Documented error: none for the parsers themselves; PlanError belongs to extract_json."""
    with tempfile.TemporaryDirectory() as td:
        root, _, _ = _worktree(td)

        @SET
        @given(TOP)
        def check(top):
            res = PARSERS[which](extract_json(json.dumps(top)), str(root))
            assert res["status"] in ("ok", "not_run")

        check()


@pytest.mark.parametrize("which", ["review", "persona", "scout"])
def test_arbitrary_text_answers_raise_only_plan_error_from_extract_json(which):
    """Arbitrary reply text through extract_json: the only error is PlanError (the caller catches it); parsers never raise on what it returns.
    Kills: a parser that assumes a shape extract_json does not guarantee."""
    with tempfile.TemporaryDirectory() as td:
        root, _, _ = _worktree(td)

        @SET
        @given(st.one_of(st.text(max_size=200), st.text(max_size=120).map(lambda t: '{"findings": [{"file": "a.py", "severity": "x"}], "t": "' + t + '"}')))
        def check(text):
            try:
                obj = extract_json(text)
            except PlanError:
                return
            PARSERS[which](obj, str(root))

        check()
