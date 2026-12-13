"""scripts/repro_build.sh: two wheel builds from one commit must hash the same; a mismatch exits 1."""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "repro_build.sh"
CI = ROOT / ".github" / "workflows" / "ci.yml"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the script is bash")
needs_build = pytest.mark.skipif(
    importlib.util.find_spec("build") is None,
    reason="SKIPPED: the `build` module is not installed (pip install build); the reproducible-build check did not run",
)


def _run(extra_env):
    env = {**os.environ, "PYTHON": sys.executable, **extra_env}
    return subprocess.run(["bash", str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)


@posix_only
def test_script_and_ci_job_exist():
    assert SCRIPT.is_file()
    assert "scripts/repro_build.sh" in CI.read_text(encoding="utf-8")
    assert re.search(r"^  repro:\s*$", CI.read_text(encoding="utf-8"), re.MULTILINE)


@posix_only
@needs_build
def test_two_builds_of_head_hash_the_same():
    p = _run({})
    assert p.returncode == 0, p.stdout + p.stderr
    hashes = re.findall(r"build \d sha256: ([0-9a-f]{64})", p.stdout)
    assert len(hashes) == 2 and hashes[0] == hashes[1], p.stdout
    assert "reproducible" in p.stdout


@posix_only
@needs_build
def test_mismatched_hashes_exit_1_and_print_both():
    p = _run({"REPRO_TEST_TAMPER": "1"})  # the second wheel gets one extra byte: a planted mismatch
    assert p.returncode == 1, p.stdout + p.stderr
    hashes = re.findall(r"build \d sha256: ([0-9a-f]{64})", p.stdout)
    assert len(hashes) == 2 and hashes[0] != hashes[1]
    assert "REPRODUCIBILITY FAILED" in p.stderr
