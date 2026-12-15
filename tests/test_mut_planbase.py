"""Boundary tests for flow_engine.planbase: the agent-reply JSON extractor and the target-repo finder.

Pins the observable results (which object comes back, which error is raised) so a mutant that changes
the slice, the fallback or the error type is caught.
"""

import subprocess
from pathlib import Path

import pytest

from flow_engine import planbase
from flow_engine.planbase import PlanError, extract_json, repo

# --- extract_json ------------------------------------------------------------------------------

def test_fenced_reply_gives_the_object_inside_the_fence():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_prose_around_the_object_is_ignored():
    assert extract_json('Here you go: {"facts": [1, 2]} hope it helps.') == {"facts": [1, 2]}


def test_outer_braces_win_over_inner_ones():
    assert extract_json('x {"a": {"b": {"c": 3}}} y') == {"a": {"b": {"c": 3}}}


def test_raw_newline_and_tab_inside_a_string_are_accepted():
    # models put real newlines inside JSON strings; strict=False must allow them
    assert extract_json('{"problem": "line one\nline two\tend"}') == {"problem": "line one\nline two\tend"}


def test_no_braces_at_all_is_a_plan_error():
    with pytest.raises(PlanError, match="no JSON object"):
        extract_json("I cannot help with that.")


def test_closing_brace_before_opening_brace_is_a_plan_error():
    with pytest.raises(PlanError, match="no JSON object"):
        extract_json("} then {")


def test_single_brace_is_a_plan_error():
    with pytest.raises(PlanError, match="no JSON object"):
        extract_json("{")


def test_malformed_object_is_a_plan_error_naming_invalid_json():
    with pytest.raises(PlanError, match="invalid JSON"):
        extract_json('{"a": 1,}')


def test_top_level_array_inside_braces_span_is_rejected_as_invalid():
    # the span is {...}; a non-object like [1] inside it is still invalid JSON for the slice
    with pytest.raises(PlanError, match="invalid JSON"):
        extract_json("{[1, 2]}")


def test_very_deep_nesting_is_a_plan_error_not_a_crash():
    deep = "{" + "[" * 100_000 + "]" * 100_000 + "}"
    with pytest.raises(PlanError):
        extract_json(deep)


# --- repo --------------------------------------------------------------------------------------

def test_flow_workdir_wins_and_is_returned_verbatim(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOW_WORKDIR", "/some/where/else")
    monkeypatch.chdir(tmp_path)
    assert repo() == "/some/where/else"


def test_empty_flow_workdir_falls_back_to_the_git_repo_of_cwd(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("FLOW_WORKDIR", "")
    monkeypatch.chdir(tmp_path)
    # Path("").resolve() is the cwd, so the path check alone also passes when repo() returns "": pin non-empty too
    assert repo() != ""
    # git prints forward slashes on Windows (C:/Users/...): compare as paths, not strings
    assert Path(repo()).resolve() == tmp_path.resolve()


def test_cwd_inside_a_git_repo_gives_its_top_level(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    sub = tmp_path / "pkg" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.delenv("FLOW_WORKDIR", raising=False)
    monkeypatch.chdir(sub)
    # git prints forward slashes on Windows (C:/Users/...): compare as paths, not strings
    assert Path(repo()).resolve() == tmp_path.resolve()


def test_cwd_outside_any_repo_is_a_plan_error(monkeypatch, tmp_path):
    monkeypatch.delenv("FLOW_WORKDIR", raising=False)
    monkeypatch.chdir(tmp_path)
    # tmp_path is not inside a git checkout; if the sandbox ever makes it one, the test would be wrong, so stub git instead
    monkeypatch.setattr(planbase.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 128, stdout="", stderr="fatal"))
    with pytest.raises(PlanError, match="git repo"):
        repo()


def test_missing_git_binary_is_a_plan_error_not_an_oserror(monkeypatch, tmp_path):
    monkeypatch.delenv("FLOW_WORKDIR", raising=False)
    monkeypatch.chdir(tmp_path)

    def no_git(*a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(planbase.subprocess, "run", no_git)
    with pytest.raises(PlanError, match="FLOW_WORKDIR"):
        repo()


def test_git_stdout_is_stripped_before_use(monkeypatch, tmp_path):
    monkeypatch.delenv("FLOW_WORKDIR", raising=False)
    monkeypatch.setattr(planbase.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="/repo/top\n", stderr=""))
    assert repo() == "/repo/top"


# --- exact error texts and the object boundary -------------------------------------------------

def test_no_json_object_error_text_is_exact():
    with pytest.raises(PlanError) as e:
        extract_json("no braces here")
    assert str(e.value) == "reply contains no JSON object"


def test_repo_error_text_is_exact(monkeypatch, tmp_path):
    monkeypatch.delenv("FLOW_WORKDIR", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(planbase.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 128, stdout="", stderr="fatal"))
    with pytest.raises(PlanError) as e:
        repo()
    assert str(e.value) == "run inside the project's git repo (or set FLOW_WORKDIR)"


def test_text_glued_after_the_closing_brace_is_not_part_of_the_object():
    # the slice ends at the last closing brace: a character right after it must not be swallowed into the span
    assert extract_json('{"a": 1}]') == {"a": 1}
