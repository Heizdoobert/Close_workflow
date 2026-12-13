"""Research files of the planner's analysis must be tracked files of the repo, never under .git. A bad entry is rejected even when
another entry is fine, so the planner is asked again and the plan never stores a path the SHIP claims check must later refuse."""

import json
import sys

import pytest
from test_plan import env, step  # noqa: F401  (env is the shared fake-agent fixture)
from test_twelve_steps import GOOD, _planner_replies

from flow_engine import method, plan

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binaries are POSIX scripts")
TRACKED = {"README.md", "a.py"}
EVERYTHING = lambda p: True  # noqa: E731  (a has_file that wrongly says yes to .git: the path check must still refuse it)


def with_research(*files):
    return {**GOOD, "research": [{"file": f, "finding": "the finding text here"} for f in files]}


def test_a_tracked_file_is_accepted():
    assert method.problems(with_research("README.md"), TRACKED.__contains__) == []


def test_a_path_under_git_is_rejected_even_when_the_lookup_says_it_exists():
    out = method.problems(with_research(".git/logs/HEAD"), EVERYTHING)
    assert any(".git/logs/HEAD" in p for p in out)
    out = method.problems(with_research("./.git/logs/HEAD"), EVERYTHING)
    assert any(".git/logs/HEAD" in p for p in out)


def test_a_bad_entry_is_rejected_even_next_to_a_good_one():
    out = method.problems(with_research("README.md", ".git/logs/HEAD"), TRACKED.__contains__)
    assert any(".git/logs/HEAD" in p for p in out)
    out = method.problems(with_research("README.md", "untracked.py"), TRACKED.__contains__)
    assert any("untracked.py" in p for p in out)


def test_an_existing_but_untracked_file_is_rejected():
    has_file = {"README.md"}.__contains__  # untracked.py exists on disk but is not in HEAD
    out = method.problems(with_research("README.md", "untracked.py"), has_file)
    assert any("untracked.py" in p for p in out)


def test_create_asks_the_planner_again_when_research_cites_git(env, monkeypatch):
    env.script([step("s1", files=["a.py"], acc="python3 -c 'import a'")], {"s1": {"files": {"a.py": "A = 1\n"}}})
    prompts = _planner_replies(env, monkeypatch, [json.dumps({"analysis": with_research("README.md", ".git/logs/HEAD"), "steps": [step("s1", files=["a.py"], acc="test -f a.py")]}),
                                                  json.dumps({"analysis": GOOD, "steps": [step("s1", files=["a.py"], acc="test -f a.py")]})])
    pid = plan.create("g")
    assert len(prompts) == 2 and "was rejected" in prompts[1] and ".git/logs/HEAD" in prompts[1]
    stored = json.loads((env.home / "plans" / pid / "plan.json").read_text(encoding="utf-8"))["analysis"]
    assert [r["file"] for r in stored["research"]] == ["README.md"]
