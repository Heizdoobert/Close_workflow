"""The docs must describe agy's sandbox the same way: bwrap does not wrap agy, agy has its own sandbox, and the mount claim is dated."""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETUP = REPO / "AGENT_SETUP.md"
EVIDENCE = REPO / "docs" / "evidence" / "README.md"


def test_setup_doc_no_longer_says_agy_is_unsandboxed():
    text = SETUP.read_text(encoding="utf-8")
    assert "agy is not sandboxed" not in text, "AGENT_SETUP.md still says agy has no sandbox"


def test_setup_doc_says_agy_is_not_wrapped_by_bwrap_and_has_its_own_sandbox():
    lines = [ln for ln in SETUP.read_text(encoding="utf-8").splitlines() if "agy" in ln and "bwrap" in ln]
    assert lines, "AGENT_SETUP.md has no line that says agy is not wrapped by bwrap"
    assert any("not wrapped by bwrap" in ln and "own sandbox" in ln for ln in lines), lines


def test_setup_doc_dates_the_agy_mount_claim():
    lines = [ln for ln in SETUP.read_text(encoding="utf-8").splitlines() if "agy" in ln and "own sandbox" in ln]
    assert lines and any("2026-11-09" in ln for ln in lines), (
        "the agy mount claim rests on one evidence note, so it must carry its observation date"
    )


def test_evidence_note_says_which_tmp_is_meant():
    lines = [ln for ln in EVIDENCE.read_text(encoding="utf-8").splitlines() if "agent-sandbox container" in ln]
    assert lines, "docs/evidence/README.md no longer names the agent-sandbox container line"
    assert any("container's own /tmp" in ln for ln in lines), lines
