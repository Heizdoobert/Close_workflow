"""Static checks on the CI workflow and dependabot config (stdlib only, no YAML parser)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"


def _ci_text():
    return CI.read_text(encoding="utf-8")


def test_top_level_permissions_are_read_only():
    assert re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", _ci_text(), re.MULTILINE)


def test_concurrency_group_cancels_in_progress():
    text = _ci_text()
    assert re.search(r"^concurrency:\s*\n\s+group:\s*.*github\.ref", text, re.MULTILINE)
    assert re.search(r"^\s+cancel-in-progress:\s*true\s*$", text, re.MULTILINE)


def test_ci_tests_the_python_floor():
    # The matrix must run the requires-python floor, on the pinned ubuntu-22.04 leg.
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    floor = re.search(r'^requires-python = ">=([\d.]+)"$', pyproject, re.MULTILINE).group(1)
    legs = [ln for ln in _ci_text().splitlines() if f'python: "{floor}"' in ln]
    assert legs, f"expected a CI leg on the floor, Python {floor}"
    assert all("ubuntu-22.04" in ln for ln in legs), legs


def test_every_locked_pytest_has_the_tmpdir_fix():
    # CVE-2025-71176 / GHSA-6w46-j5rx-g56g: fixed in 9.0.3. uv.lock can hold one version per Python range.
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    versions = re.findall(r'^name = "pytest"\nversion = "([\d.]+)"$', lock, re.MULTILINE)
    assert versions
    assert all(tuple(map(int, v.split("."))) >= (9, 0, 3) for v in versions), versions


def test_secrets_job_runs_gitleaks_action():
    text = _ci_text()
    assert re.search(r"^  secrets:\s*$", text, re.MULTILINE)
    assert "gitleaks/gitleaks-action@v3" in text


def test_dependabot_covers_actions_weekly():
    # pip is not listed: pyproject has no runtime dependencies to bump.
    text = DEPENDABOT.read_text(encoding="utf-8")
    assert 'package-ecosystem: "github-actions"' in text
    assert 'interval: "weekly"' in text


def test_test_job_installs_from_the_lock_with_the_test_extra():
    # --frozen: the install must use uv.lock as committed, never re-resolve; --extra test brings hypothesis.
    text = _ci_text()
    assert "uv sync --frozen --extra test" in text
    assert 'pip install -e ".[test]"' not in text
