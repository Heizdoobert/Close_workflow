"""cap_diff with several files: no file vanishes unnamed."""
from flow_engine import method

NOTE = 1400  # bound of the final note


def part(name: str, body: str) -> str:
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -0,0 +1 @@\n{body}"


def test_small_later_file_is_whole_and_large_first_file_is_named_as_cut():
    small = part("small.py", "+x = 1\n")
    out = method.cap_diff(part("big.py", "+line\n" * 1000) + small, 600)
    assert small in out
    assert "files cut: big.py)" in out
    assert out.index(method.FILE_CUT) < out.index("diff --git a/small.py")
    assert len(out.split("... (diff cut at")[0].encode()) <= 600 + 1


def test_many_files_stay_within_the_bound_and_are_all_accounted_for():
    d = "".join(part(f"f{i:04}.py", "+y\n" * 50) for i in range(40))
    out = method.cap_diff(d, 6000)
    assert all(f"diff --git a/f{i:04}.py" in out for i in range(40))
    assert len(out.encode()) <= 6000 + NOTE

    d = "".join(part(f"f{i:04}.py", "+y\n" * 50) for i in range(3000))
    out = method.cap_diff(d, 2000)
    assert len(out.encode()) <= 2000 + NOTE
    shown = out.count(".py\n")
    assert f"of the 3000 changed files fits, {shown} are named above, {3000 - shown} are not" in out


def test_diff_git_inside_a_content_line_does_not_split():
    out = method.cap_diff(part("a.py", "+s = 'diff --git a/fake b/fake'\n" * 100) + part("b.py", "+z\n"), 500)
    assert "files cut: a.py)" in out


def test_vietnamese_text_is_cut_between_lines_not_inside_a_character():
    d = part("vi.md", "+Đường dẫn tiếng Việt\n" * 200) + part("b.py", "+z\n")
    for limit in range(300, 340):
        out = method.cap_diff(d, limit)
        assert all(line in d.split("\n") for line in out.split(method.FILE_CUT)[0].split("\n"))


def test_a_file_name_is_cleaned_and_bounded():
    out = method.cap_diff(part("e\x1b[31m" + "n" * 500, "+y\n" * 500) + part("b.py", "+z\n"), 1500)
    note = out.split("files cut: ")[1]
    assert "\x1b" not in note and len(note.encode()) <= method.NAME + 1
