"""Edge tests for flow_engine.claims: the hash of analysis.md, the research-path check, and the claim comparison.

Complements test_claims.py; these pin the exact text, the None/empty defaults and the symlink/root handling.
"""

import hashlib
import os
import sys

import pytest

from flow_engine import claims

AN = {"research": [{"file": "a.py", "finding": "reads the thing"}], "root_cause": "rc", "approach": "ap",
      "alternatives": [{"option": "alt", "rejected_because": "slow"}], "fix": "fx",
      "blast_radius": {"affected": ["b.py", "c.py"], "risks": "small"}, "spec": "sp"}


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- analysis text and hashes ------------------------------------------------------------------

def test_analysis_text_has_every_section_in_order_and_each_field_under_its_heading():
    text = claims.analysis_text(AN)
    heads = ["# Phân tích", "## Research", "## Root cause", "## Approach", "## Alternatives", "## Fix", "## Blast radius", "## Spec"]
    pos = [text.index(h) for h in heads]
    assert pos == sorted(pos)
    assert text.index("- `a.py`: reads the thing") > pos[1] and text.index("- alt: slow") > pos[4]
    assert text.index("- affected: c.py") > pos[6] and text.index("Risks: small") > pos[6]
    assert text.endswith("sp\n")


def test_analysis_text_tolerates_missing_keys_and_none_values():
    text = claims.analysis_text({"research": None, "root_cause": None, "blast_radius": "not a dict"})
    assert "## Root cause\n\n" in text
    assert "Risks: None" not in text and "Risks: \n" in text


def test_expected_sha_is_the_hash_of_the_analysis_text():
    assert claims.expected_sha(AN) == sha(claims.analysis_text(AN))


@pytest.mark.parametrize("bad", [None, {}, "text", ["x"]])
def test_expected_sha_of_a_missing_or_non_dict_analysis_is_none(bad):
    assert claims.expected_sha(bad) is None


def test_file_sha_hashes_the_utf8_text_and_is_none_when_absent(tmp_path):
    f = tmp_path / "x.md"
    f.write_text("đã đổi\n", encoding="utf-8")
    assert claims.file_sha(f) == sha("đã đổi\n")
    assert claims.file_sha(tmp_path / "absent.md") is None


def test_check_analysis_with_no_expected_hash_has_nothing_to_say(tmp_path):
    assert claims.check_analysis(tmp_path, {}, None) == []


def test_check_analysis_uses_the_state_hash_even_without_an_analysis_block(tmp_path):
    (tmp_path / "analysis.md").write_text("tampered", encoding="utf-8")
    out = claims.check_analysis(tmp_path, {"analysis_sha": sha("original")}, None)
    assert out == ["claims: analysis.md không khớp hash lúc lập plan (có thể đã bị sửa)"]


def test_check_analysis_reports_a_deleted_analysis_file(tmp_path):
    assert claims.check_analysis(tmp_path, {}, AN) == ["claims: analysis.md không khớp hash lúc lập plan (có thể đã bị sửa)"]


def test_write_analysis_writes_the_text_and_leaves_no_temp_file(tmp_path):
    path = claims.write_analysis(tmp_path, AN)
    assert path == tmp_path / "analysis.md"
    assert path.read_text(encoding="utf-8") == claims.analysis_text(AN)
    assert [p.name for p in tmp_path.iterdir()] == ["analysis.md"]
    assert claims.check_analysis(tmp_path, {}, AN) == []


@pytest.mark.parametrize("bad", [None, {}, "text"])
def test_write_analysis_writes_nothing_for_a_missing_analysis(tmp_path, bad):
    assert claims.write_analysis(tmp_path, bad) is None
    assert list(tmp_path.iterdir()) == []


# --- inside_root -------------------------------------------------------------------------------

def test_none_and_empty_paths_are_outside(tmp_path):
    assert claims.inside_root(tmp_path, None) is None
    assert claims.inside_root(tmp_path, "") is None


def test_a_directory_is_not_a_research_file(tmp_path):
    (tmp_path / "pkg").mkdir()
    assert claims.inside_root(tmp_path, "pkg") is None


def test_a_real_file_comes_back_as_its_resolved_path(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("x\n")
    assert claims.inside_root(tmp_path, "pkg/m.py") == (tmp_path / "pkg" / "m.py").resolve()


def test_root_given_through_a_symlink_still_accepts_its_own_files(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.py").write_text("x\n")
    link = tmp_path / "link"
    os.symlink(real, link)
    assert claims.inside_root(link, "a.py") is not None


def test_dot_slash_prefix_is_a_plain_relative_path(tmp_path):
    (tmp_path / "a.py").write_text("x\n")
    assert claims.inside_root(tmp_path, "./a.py") == (tmp_path / "a.py").resolve()


def test_check_research_names_every_bad_entry_and_a_non_dict_counts_as_no_file(tmp_path):
    (tmp_path / "ok.py").write_text("x\n")
    a = {"research": [{"file": "ok.py"}, {"file": "gone.py"}, {"finding": "no file key"}, "junk"]}
    assert claims.check_research(a, tmp_path) == ["research không căn cứ: gone.py", "research không căn cứ: ", "research không căn cứ: "]


def test_check_research_with_no_research_has_no_problems(tmp_path):
    assert claims.check_research({}, tmp_path) == []
    assert claims.check_research(None, tmp_path) == []


# --- machine_check -----------------------------------------------------------------------------

def test_machine_check_reruns_only_done_steps_that_have_an_acceptance_command():
    calls = []

    def accept(step, wt):
        calls.append(step["id"])
        return {"ok": True}

    plan = {"steps": [{"id": "s1", "acceptance": "true-ish"}, {"id": "s2", "acceptance": "x"}, {"id": "s3", "acceptance": ""}]}
    state = {"steps": {"s1": {"status": "done"}, "s2": {"status": "pending"}, "s3": {"status": "done"}}}
    out = claims.machine_check(plan, state, accept, "/wt", {"s1": "PASS"})
    assert calls == ["s1"]
    assert out["rows"] == [{"step": "s1", "claimed": "PASS", "actual": True, "match": True}]


def test_machine_check_passes_the_step_and_worktree_to_accept():
    seen = []
    plan = {"steps": [{"id": "s1", "acceptance": "cmd"}]}
    state = {"steps": {"s1": {"status": "done"}}}
    claims.machine_check(plan, state, lambda step, wt: seen.append((step, wt)) or {"ok": True}, "/the/wt", None)
    assert seen == [(plan["steps"][0], "/the/wt")]


def test_machine_check_without_claims_gives_no_claim_and_no_blocker():
    plan = {"steps": [{"id": "s1", "acceptance": "cmd"}]}
    state = {"steps": {"s1": {"status": "done"}}}
    out = claims.machine_check(plan, state, lambda s, w: {"ok": False}, "/wt", None)
    assert out == {"ok": True, "rows": [{"step": "s1", "claimed": None, "actual": False, "match": None}], "blockers": []}


def test_machine_check_mismatch_message_names_the_claim_and_the_real_result():
    plan = {"steps": [{"id": "s1", "acceptance": "cmd"}]}
    state = {"steps": {"s1": {"status": "done"}}}
    out = claims.machine_check(plan, state, lambda s, w: {"ok": False}, "/wt", {"s1": "PASS"})
    assert out["ok"] is False
    assert out["blockers"] == ["claims: bước s1 khai PASS nhưng acceptance chạy lại cho FAIL"]


def test_machine_check_with_no_state_or_no_steps_is_ok():
    assert claims.machine_check({}, None, lambda s, w: {"ok": True}, "/wt", {"s1": "PASS"}) == {"ok": True, "rows": [], "blockers": []}


# --- the path guards must reject even when the file really exists ------------------------------
# (test_claims.py uses paths that do not exist, so the is_file() check alone already rejects them)

def test_a_file_literally_named_none_is_not_the_research_for_none(tmp_path):
    (tmp_path / "None").write_text("x\n")
    assert claims.inside_root(tmp_path, None) is None
    assert claims.inside_root(tmp_path, "") is None


@pytest.mark.parametrize("name", ["flow_engine\\claims.py", "a\\b.py"])
def test_a_real_file_with_a_backslash_in_its_name_is_still_rejected(tmp_path, name):
    # Windows reads the backslash as a separator, so no such file can exist there; the string rule still runs.
    if sys.platform != "win32":
        (tmp_path / name).write_text("x\n")  # legal file name on Linux
    assert claims.inside_root(tmp_path, name) is None


@pytest.mark.parametrize("name", ["C:x.py", "c:x.py", "Z:y.txt"])
def test_a_real_file_with_a_drive_letter_prefix_is_still_rejected(tmp_path, name):
    # On Windows "Z:" is a drive that may not exist, so the file is only written on POSIX; the rule is checked either way.
    if sys.platform != "win32":
        (tmp_path / name).write_text("x\n")
    assert claims.inside_root(tmp_path, name) is None


def test_real_file_under_a_colon_name_that_is_not_a_drive_is_accepted(tmp_path):
    (tmp_path / "ab:x.py").write_text("x\n")
    assert claims.inside_root(tmp_path, "ab:x.py") is not None


# --- machine_check keeps going past a step it does not check ----------------------------------

def test_machine_check_still_reaches_a_done_step_after_a_pending_one(tmp_path):
    plan = {"steps": [{"id": "s1", "acceptance": "cmd"}, {"id": "s2", "acceptance": "cmd"}]}
    state = {"steps": {"s1": {"status": "pending"}, "s2": {"status": "done"}}}
    out = claims.machine_check(plan, state, lambda s, w: {"ok": True}, str(tmp_path), {"s2": "FAIL"})
    assert [r["step"] for r in out["rows"]] == ["s2"]
    assert out["blockers"] == ["claims: bước s2 khai FAIL nhưng acceptance chạy lại cho PASS"]


# --- write_analysis cleans its temp file when the rename fails ----------------------------------

def test_failed_rename_raises_the_real_error_and_leaves_no_temp_file(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise OSError("rename refused")

    monkeypatch.setattr(claims.os, "replace", refuse)
    with pytest.raises(OSError, match="rename refused"):
        claims.write_analysis(tmp_path, AN)
    assert list(tmp_path.iterdir()) == []
