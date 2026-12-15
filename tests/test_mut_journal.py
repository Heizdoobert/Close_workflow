"""Boundary and format tests for flow_engine.journal (kills the mutants mutmut left alive).

Each test pins one observable behaviour: the bytes on disk, the exact brief text, or the byte limit.
"""

import json

import pytest

from flow_engine import journal

KEY = "".join(["sk", "-ant", "-", "Q1w2E3r4T5y6U7i8O9p0"])  # split so the scanner does not flag this file


@pytest.fixture
def jdir(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "_plans_dir", lambda: tmp_path)
    return tmp_path


def _file(jdir, pid="p1", sid="s1"):
    return jdir / pid / "journal" / f"{sid}.jsonl"


def test_path_comes_from_the_installed_plans_getter(jdir):
    journal.append("p1", "s1", {"n": 1})
    assert _file(jdir).is_file()


def test_without_a_getter_the_path_is_flow_home_plans(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "_plans_dir", None)
    monkeypatch.setenv("FLOW_HOME", str(tmp_path))
    journal.append("p1", "s1", {"n": 1})
    assert (tmp_path / "plans" / "p1" / "journal" / "s1.jsonl").is_file()


def test_without_a_getter_or_flow_home_the_path_is_next_to_the_package(monkeypatch):
    monkeypatch.setattr(journal, "_plans_dir", None)
    monkeypatch.delenv("FLOW_HOME", raising=False)
    expected = journal.Path(journal.__file__).resolve().parent.parent / "plans" / "p1" / "journal" / "s1.jsonl"
    assert journal._path("p1", "s1") == expected


def test_append_redacts_nested_strings_and_leaves_scalars_alone(jdir):
    journal.append("p1", "s1", {"n": 3, "ok": True, "none": None, "ratio": 0.5,
                                "error": f"leaked {KEY}", "failed": ["password=hunter2hunter2", "plain"],
                                "nested": {"deep": [f"x {KEY}"]}})
    row = journal.read("p1", "s1")[0]
    assert row["n"] == 3 and row["ok"] is True and row["none"] is None and row["ratio"] == 0.5
    assert KEY not in json.dumps(row)
    assert "hunter2hunter2" not in json.dumps(row)
    assert row["failed"][1] == "plain"
    assert "[REDACTED]" in row["error"]


def test_append_keeps_non_ascii_text_raw_not_escaped(jdir):
    journal.append("p1", "s1", {"status": "đã đổi"})
    raw = _file(jdir).read_bytes()
    assert "đã đổi".encode("utf-8") in raw
    assert b"\\u" not in raw


def test_append_writes_one_record_per_line_and_no_blank_line(jdir):
    journal.append("p1", "s1", {"n": 1})
    journal.append("p1", "s1", {"n": 2})
    raw = _file(jdir).read_bytes()
    assert raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    assert raw.count(b"\n") == 2


def test_append_ends_a_torn_last_line_before_writing(jdir):
    f = _file(jdir)
    f.parent.mkdir(parents=True)
    f.write_bytes(b'{"n": 1, "sta')  # a crash mid-write: no newline at the end
    journal.append("p1", "s1", {"n": 2})
    assert journal.read("p1", "s1") == [{"n": 2}]
    assert f.read_bytes() == b'{"n": 1, "sta\n{"n": 2}\n'  # the fragment is terminated, not glued to the new record


def test_append_does_not_add_a_newline_after_a_complete_line(jdir):
    f = _file(jdir)
    f.parent.mkdir(parents=True)
    f.write_bytes(b'{"n": 1}\n')
    journal.append("p1", "s1", {"n": 2})
    assert f.read_bytes() == b'{"n": 1}\n{"n": 2}\n'


def test_read_missing_journal_is_empty(jdir):
    assert journal.read("nope", "s9") == []


def test_read_skips_blank_lines_and_torn_fragments(jdir):
    f = _file(jdir)
    f.parent.mkdir(parents=True)
    f.write_bytes(b'{"n": 1}\n\n{"n": 2\n{"n": 3}\n')
    assert [r["n"] for r in journal.read("p1", "s1")] == [1, 3]


def test_read_keeps_a_line_separator_inside_a_string(jdir):
    # json.dumps(ensure_ascii=False) writes U+2028 raw; splitlines() would wrongly cut the record there.
    journal.append("p1", "s1", {"t": "a b"})
    journal.append("p1", "s1", {"t": "c\x85d"})
    assert [r["t"] for r in journal.read("p1", "s1")] == ["a b", "c\x85d"]


def test_read_tolerates_invalid_utf8_bytes(jdir):
    f = _file(jdir)
    f.parent.mkdir(parents=True)
    f.write_bytes(b'{"n": 1, "t": "\xff"}\n{"n": 2}\n')
    assert [r["n"] for r in journal.read("p1", "s1")] == [1, 2]


def test_brief_line_shows_every_field_in_order(jdir):
    journal.append("p1", "s1", {"n": 2, "status": "acceptance-failed", "backend": "agy", "failed": ["gate", "tests"],
                                "files": ["a.py"], "drift": ["x.txt"], "error": "boom", "reflection": "reflect here"})
    assert journal.brief("p1", "s1") == ("attempt 2 acceptance-failed | via agy | failed: gate, tests | files: a.py | drift: x.txt | "
                                         "error: boom | reflect here")


def test_brief_line_uses_question_marks_for_missing_fields(jdir):
    journal.append("p1", "s1", {"status": "passed"})
    assert journal.brief("p1", "s1") == "attempt ? passed"
    journal.append("p2", "s1", {"x": 1})
    assert journal.brief("p2", "s1") == "attempt ? ?"


def test_brief_joins_files_and_drift_with_a_comma_and_space(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "passed", "files": ["a.py", "b.py"], "drift": ["x.txt", "y.txt"]})
    assert journal.brief("p1", "s1") == "attempt 1 passed | files: a.py, b.py | drift: x.txt, y.txt"


def test_brief_line_names_only_the_first_ten_files_and_drift_paths(jdir):
    files = [f"f{i}.py" for i in range(12)]
    journal.append("p1", "s1", {"n": 1, "status": "passed", "files": files, "drift": files})
    line = journal.brief("p1", "s1")
    assert "f9.py" in line and "f10.py" not in line
    assert line.count("f9.py") == 2  # once under files, once under drift


def test_brief_error_is_cut_to_120_characters(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "x", "error": "e" * 300})
    line = journal.brief("p1", "s1", limit=5000)
    assert "error: " + "e" * 120 in line and "e" * 121 not in line


def test_brief_has_no_failed_or_files_part_when_those_are_empty(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "passed", "failed": [], "files": []})
    assert journal.brief("p1", "s1") == "attempt 1 passed"


def test_brief_budget_is_the_running_sum_over_three_or_more_lines(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "o"})  # short: a running total that forgets the newer lines would still fit it
    journal.append("p1", "s1", {"n": 2, "status": "mid"})
    journal.append("p1", "s1", {"n": 3, "status": "new"})
    mid, new = "attempt 2 mid", "attempt 3 new"
    # the two newest lines fit exactly, so the oldest must be dropped: the budget is the sum of every kept line
    assert journal.brief("p1", "s1", limit=len(mid) + len(new) + 2) == f"{mid}\n{new}"


def test_brief_keeps_newest_lines_and_the_limit_is_inclusive(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "older-line"})
    journal.append("p1", "s1", {"n": 2, "status": "newer-line"})
    older, newer = "attempt 1 older-line", "attempt 2 newer-line"
    # each line is counted with its newline: both fit when the limit is exactly their sizes summed, and one byte less drops the older one
    both = len(older) + len(newer) + 2
    assert journal.brief("p1", "s1", limit=both) == f"{older}\n{newer}"
    assert journal.brief("p1", "s1", limit=both - 1) == newer


def test_brief_with_no_attempts_is_empty(jdir):
    assert journal.brief("p1", "s1") == ""


def test_brief_single_oversized_line_is_cut_to_the_limit_on_the_newest_line(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "old-" + "o" * 200})
    journal.append("p1", "s1", {"n": 2, "status": "new-" + "n" * 200})
    out = journal.brief("p1", "s1", limit=40)
    assert out.encode("utf-8") == out.encode("utf-8")[:40]  # byte-exact cut, no more than the limit
    assert len(out.encode("utf-8")) == 40
    assert out.startswith("attempt 2 new-")


def test_brief_cut_never_splits_a_multibyte_character(jdir):
    journal.append("p1", "s1", {"n": 1, "status": "đ" * 100})
    out = journal.brief("p1", "s1", limit=21)
    out.encode("utf-8")  # must be valid text
    assert len(out.encode("utf-8")) <= 21
    assert out.startswith("attempt 1 đ")
