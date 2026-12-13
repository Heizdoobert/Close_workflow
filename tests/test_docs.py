"""The docs must not claim a fix that has no test: every test name cited in docs/AGENTIC_GAPS.md has to exist, and the usage and CLAUDE.md name the new commands."""

import re
from pathlib import Path

from flow_engine import cli

REPO = Path(__file__).resolve().parents[1]
GAPS = REPO / "docs" / "AGENTIC_GAPS.md"
CLAUDE = REPO / "CLAUDE.md"


def _defined_tests():
    names = set()
    for f in (REPO / "tests").glob("test_*.py"):
        names.update(re.findall(r"^def (test_\w+)\(", f.read_text(encoding="utf-8"), re.MULTILINE))
    return names


def _cited_tests():
    # backtick spans that are a bare test name; `test_x_*` wildcards and file paths (with / or .) are not names
    spans = re.findall(r"`([^`]+)`", GAPS.read_text(encoding="utf-8"))
    return sorted({s for s in spans if re.fullmatch(r"test_\w+", s)})


def test_every_test_cited_in_the_gap_doc_exists():
    cited = _cited_tests()
    assert len(cited) > 20, "the regex found too few names; the doc format changed"
    missing = [n for n in cited if n not in _defined_tests()]
    assert not missing, f"docs/AGENTIC_GAPS.md cites tests that do not exist: {missing}"


def test_usage_names_recover_and_clean():
    assert "recover" in cli.USAGE
    assert "clean [--older-than DAYS] [--result-branches]" in cli.USAGE


def test_usage_says_doctor_reports_sandbox_and_gitleaks():
    assert "sandbox" in cli.USAGE and "gitleaks" in cli.USAGE


def test_claude_md_phase8_names_recover_clean_bwrap_and_gitleaks():
    text = CLAUDE.read_text(encoding="utf-8")
    phase8 = text.split("## Agentic plan flow", 1)[1]
    for word in ("recover", "clean", "bwrap", "gitleaks"):
        assert word in phase8, f"CLAUDE.md Phase 8 does not mention {word}"


def test_the_setup_docs_teach_the_test_ladder_with_commands_that_exist():
    setup = (REPO / "AGENT_SETUP.md").read_text(encoding="utf-8")
    for needle in ("flow-task selftest", "pytest", "flow-task exec", "interview-step", "Độ phủ 16 bước", "Limits you must tell the user"):
        assert needle in setup, needle
    for cmd in ("selftest", "interview-step", "where", "retry", "recover", "clean"):  # every command the doc tells the agent to use is a real one
        assert cmd in cli.USAGE, cmd
    assert "selftest" in (REPO / "INSTALL.md").read_text(encoding="utf-8") and "pytest" in (REPO / "pyproject.toml").read_text(encoding="utf-8")


HARNESS_DOC = REPO / "docs" / "harness-dev-guide.md"
ENV_NAME = re.compile(r"FLOW_[A-Z0-9_]+")


def _collect_env_names(package_dir):
    """Every FLOW_* literal in the package's .py files, minus the dynamic ones: a name ending in "_" is a prefix built at run time (FLOW_ROUTE_{task}, FLOW_POLICY_API_{role}), and FLOW_PRICE_<MODEL> is a family of names, not one variable."""
    names = set()
    for f in Path(package_dir).glob("*.py"):
        for name in ENV_NAME.findall(f.read_text(encoding="utf-8")):
            if name.endswith("_") or name.startswith(("FLOW_PRICE_", "FLOW_POLICY_API_")):
                continue
            names.add(name)
    return names


def _missing_from_doc(names, doc_text):
    return sorted(n for n in names if not re.search(rf"(?<![A-Z0-9_]){n}(?![A-Z0-9_])", doc_text))


def test_every_flow_env_var_in_the_code_is_in_the_harness_doc():
    names = _collect_env_names(REPO / "flow_engine")
    assert len(names) > 80, "the regex found too few names; the code layout changed"
    missing = _missing_from_doc(names, HARNESS_DOC.read_text(encoding="utf-8"))
    assert not missing, f"docs/harness-dev-guide.md section 8 misses these FLOW_* names: {missing}"


def test_the_env_guard_fails_on_an_undocumented_name(tmp_path):
    # negative case, permanent: a scratch package with one undocumented name must be reported
    (tmp_path / "mod.py").write_text('import os\nX = os.environ.get("FLOW_ZZ_TEST", "1")\n', encoding="utf-8")
    (tmp_path / "dyn.py").write_text('name = f"FLOW_ROUTE_{x}"\nprice = "FLOW_PRICE_<MODEL>"\n', encoding="utf-8")
    names = _collect_env_names(tmp_path)
    assert names == {"FLOW_ZZ_TEST"}  # dynamic prefixes are not names
    assert _missing_from_doc(names, HARNESS_DOC.read_text(encoding="utf-8")) == ["FLOW_ZZ_TEST"]
    assert _missing_from_doc({"FLOW_ZZ_TEST"}, "FLOW_ZZ_TEST_OTHER only") == ["FLOW_ZZ_TEST"]  # a longer name is not a match
