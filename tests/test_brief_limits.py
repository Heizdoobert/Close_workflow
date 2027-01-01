"""The confirmed requirements and the spec reach the planner and the step agents whole; whatever is still cut says so."""

import pytest

from flow_engine import interview, method

VI = "Yêu cầu đã được người dùng xác nhận đầy đủ. "
LISTS = ("impact", "non_goals", "constraints", "risks")


def full(n, tag, filler):
    """Exactly n characters ending in tag."""
    return (filler * n)[:n - len(tag)] + tag


def at_max(filler):
    b = {k: full(method.BRIEF_TEXT, f"END-{k}", filler) for k in ("intent", "who", "why", "scope", "success")}
    for k in (*LISTS, "assumptions"):
        n = 10 if k == "assumptions" else method.BRIEF_ITEMS
        b[k] = [full(method.BRIEF_ITEM, f"END-{k}-{i}", filler) for i in range(n)]
    a = {**{k: full(method.CUT, f"END-{k}", filler) for k in method.SIMPLE}, "research": [], "alternatives": [],
         "blast_radius": {"affected": [full(200, f"END-affected-{i}", filler) for i in range(12)], "risks": "r" * 500}}
    return interview.clean(b), method.clean(a)


@pytest.mark.parametrize("filler", ["x", VI, "\U0001f600"])
def test_fields_at_their_source_maximum_are_not_cut(filler):
    b, a = at_max(filler)
    planner, step = interview.text(b), method.step_brief({"brief": b, "analysis": a})
    for out in (planner, step):
        assert "END-success" in out
        for k in ("impact", "non_goals", "risks"):
            assert f"END-{k}-{method.BRIEF_ITEMS - 1}" in out
    assert "END-scope" in step and f"END-constraints-{method.BRIEF_ITEMS - 1}" in step
    assert "END-assumptions-9" in planner and planner.endswith("\n\n")
    assert "END-spec" in step and "END-fix" in step
    assert method.MARK not in planner
    assert step.count(method.MARK) == 1  # only the affected list, held at AFFECTED bytes


def test_an_over_long_value_is_marked_as_cut():
    b, a = at_max("x")
    long = "y" * 5000
    b = interview.clean({**b, "success": long, "impact": [long]})
    a = method.clean({**a, "spec": long, "research": [], "alternatives": []})
    for value, n in ((b["success"], method.BRIEF_TEXT), (b["impact"][0], method.BRIEF_ITEM), (a["spec"], method.CUT)):
        assert len(value) == n and value.endswith(method.MARK)
    assert method.MARK in interview.text(b)
    assert f"{method.MARK}\n" in method.step_brief({"brief": b, "analysis": a})


@pytest.mark.parametrize("cut", [lambda b, a: interview.text(b, 100), lambda b, a: method.brief(a, 100)])
def test_a_text_over_its_byte_limit_is_marked_within_the_limit(cut):
    out = cut(*at_max(VI))
    assert len(out.encode()) <= 100 and out.rstrip("\n").endswith(method.MARK)


def confirmed(**over):
    return interview.clean({"intent": "add the export button to the report", "success": "the CSV downloads", "why": "users copy by hand today",
                            "impact": ["the report page"], **over})


def analysis(**over):
    return method.clean({**{k: "" for k in method.SIMPLE}, "research": [], "alternatives": [], "blast_radius": {"affected": [], "risks": ""}, **over})


def test_the_step_agent_gets_the_confirmed_constraints_and_scope():
    b = confirmed(scope="only the CSV export", constraints=["Python 3.10 only, no new dependency"])
    step = method.step_brief({"brief": b, "analysis": None})
    assert "scope: only the CSV export;" in step and "constraints: Python 3.10 only, no new dependency;" in step


def test_a_list_cut_by_count_says_how_many_are_missing():
    nine = [f"item {i}" for i in range(9)]
    b = confirmed(impact=nine)
    assert b["impact"] == [*nine[:6], "[+3 more cut]"]
    assert interview.clean(b)["impact"] == b["impact"]  # the interview cuts, plan.create cleans again
    assert "[+3 more cut]" in method.step_brief({"brief": b, "analysis": None}) and "[+3 more cut]" in interview.text(b)

    paths = [f"src/{i}/" + "p" * 150 for i in range(15)]
    a = analysis(research=[{"file": f"f{i}.py", "finding": "x"} for i in range(11)],
                 alternatives=[{"option": str(i), "rejected_because": "x"} for i in range(9)], blast_radius={"affected": paths, "risks": ""})
    assert a["blast_radius"]["affected"][11] == "[+4 more cut]" and "[+4 more cut]" in method.brief(a)  # also past the byte cap
    assert [r["file"] for r in a["research"]] == [f"f{i}.py" for i in range(8)]  # no marker among the paths
    assert a["research"][-1]["finding"] == "x [+3 more cut]" and a["alternatives"][-1]["rejected_because"] == "x [+4 more cut]"


def test_cut_answers_and_assumptions_are_counted():
    b = confirmed(qa=[{"q": "q" * 250 + str(i), "a": interview.ACCEPTED} for i in range(15)], assumptions=[f"a{i}" for i in range(14)])
    assert len(b["qa"]) == 12 and b["qa_cut"] == 3
    report = "\n".join(interview.report_md(b))
    assert "15 câu hỏi" in report and "- [+3 more cut]" in report
    # 14 of the agent's + 1 shared line for the 12 accepted guesses (equal once cut) + 7 unknown dimensions, 12 kept
    assert len(b["assumptions"]) == 13 and b["assumptions"][-1] == "[+10 more cut]"
    assert b["assumptions"][10].endswith(method.MARK)


def test_the_whole_stored_spec_reaches_scout_review_and_ship():
    spec = analysis(spec=full(method.CUT, "END-spec", VI))["spec"]
    for prompt in (method.scout_prompt("g", spec, ["a.py"]), method.review_prompt("g", spec, ["a.py"], "d"),
                   method.persona_prompt("code-reviewer", "g", spec, ["a.py"], "d")):
        assert "END-spec\nChanged files" in prompt
    assert method.MARK in method.review_prompt("g", "y" * 9000, ["a.py"], "d")


@pytest.mark.parametrize("at", [method.BRIEF_ITEM, 300, 400, method.BRIEF_TEXT])
def test_a_key_across_a_cut_is_not_kept_in_part(at):
    key = "sk-" + "Q7w" * 14
    value = "x" * (at - 20) + " " + key
    b = confirmed(intent=value, impact=[value], qa=[{"q": value, "a": value}], assumptions=[value])
    r = interview._parse(interview.json.dumps({"confidence": 50, "question": value, "guess": value, "hypothesis": value}), False)
    assert "sk-Q" not in str(b) + str(r)


@pytest.mark.parametrize("own", [3, 14])
def test_cleaning_a_stored_brief_again_changes_nothing(own):
    b = confirmed(qa=[{"q": f"q{i}", "a": interview.ACCEPTED} for i in range(15)], assumptions=[f"a{i}" for i in range(own)])
    assert interview.clean(b) == b
    assert interview.clean(interview.clean(b)) == b


@pytest.mark.parametrize("bad", ["abc", [1], -5, 2.5, True])
def test_a_bad_count_of_cut_questions_counts_as_none(bad):
    assert "qa_cut" not in confirmed(qa_cut=bad)
