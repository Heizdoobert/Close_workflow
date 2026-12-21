"""B2-T6 budget tests (spec 6.5, P18, decision C3, GAP-16, E-78, E-79).

Stream shapes follow S-3 (usage on every assistant line, message.id repeats) and
S-4 (quota markers, reset unit unverified). No test depends on wall-clock timing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from flow_engine.flowexec.budget import (
    CTX_FLAG,
    CTX_KILL,
    QUOTA_DEFAULT_WAIT,
    STALE_AFTER,
    Quota,
    StaleWatch,
    StepBudget,
    WorkerMonitor,
    context_tokens,
    detect_quota,
    quota_wait_until,
    resolve_handover,
)

NOW = 1_800_000_000.0  # a plausible epoch-seconds "now"


def ln(i: int, mid: str = "m1", out: int = 10) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "id": mid,
                "usage": {
                    "input_tokens": i,
                    "output_tokens": out,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        }
    )


def test_constants() -> None:
    assert (CTX_FLAG, CTX_KILL, QUOTA_DEFAULT_WAIT, STALE_AFTER) == (
        150_000,
        165_000,
        900.0,
        600.0,
    )


# ---------------------------------------------------------------- context_tokens
def test_context_tokens_sums_four_fields_and_ignores_junk() -> None:
    u = {
        "input_tokens": 2,
        "cache_creation_input_tokens": 38146,
        "cache_read_input_tokens": 5,
        "output_tokens": 20,
    }
    assert context_tokens(u) == 38173
    assert context_tokens({}) == 0
    assert context_tokens({"input_tokens": True, "output_tokens": "9"}) == 0  # type: ignore[dict-item]
    assert context_tokens({"input_tokens": -5, "output_tokens": 1}) == 1


# ---------------------------------------------------------------- WorkerMonitor
def test_p18_flag_150k_kill_165k(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    assert m.on_line(ln(1000)) == "ok" and not (tmp_path / "handover_only").exists()
    assert m.on_line(ln(150_000, "m2")) == "flagged"
    assert (tmp_path / "handover_only").exists()
    assert m.on_line(ln(164_000, "m3")) == "flagged"
    assert m.on_line(ln(165_000, "m4")) == "kill"


def test_flag_boundary_is_exact(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    assert m.on_line(ln(149_989)) == "ok"  # 149_999 with output
    assert m.on_line(ln(149_990, "m2")) == "flagged"  # 150_000 exactly


def test_grace_false_kills_at_flag_at(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md", grace=False)
    assert m.on_line(ln(149_000)) == "ok"
    assert m.on_line(ln(150_000, "m2")) == "kill"


def test_custom_thresholds(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md", flag_at=100, kill_at=200)
    assert m.on_line(ln(89)) == "ok"
    assert m.on_line(ln(100, "m2")) == "flagged"
    assert m.on_line(ln(190, "m3")) == "kill"


def test_state_is_sticky(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    assert m.on_line(ln(151_000)) == "flagged"
    assert m.on_line(ln(10, "m2")) == "flagged"  # context never shrinks the state
    assert m.on_line("not json") == "flagged"
    assert m.on_line(ln(170_000, "m3")) == "kill"
    assert m.on_line(ln(10, "m4")) == "kill"


def test_flag_created_once_and_existing_flag_is_ok(tmp_path: Path) -> None:
    (tmp_path / "handover_only").write_text("")
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    assert m.on_line(ln(151_000)) == "flagged"
    assert m.on_line(ln(152_000, "m2")) == "flagged"


def test_flag_not_creatable_fails_closed(tmp_path: Path) -> None:
    # no flag directory: the hook would never see a flag, so do not keep the worker alive
    m = WorkerMonitor(tmp_path / "missing", tmp_path / "h.md")
    assert m.on_line(ln(151_000)) == "kill"


def test_charged_once_per_message_id(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    m.on_line(ln(100))
    m.on_line(ln(100))
    assert m.charged == 110
    m.on_line(ln(200, "m2"))
    assert m.charged == 110 + 210


def test_smaller_repeat_never_lowers_charged(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    m.on_line(ln(100, out=300))
    m.on_line(ln(100, out=3))
    assert m.charged == 400


def test_same_id_latest_wins(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    m.on_line(ln(100, out=3))  # partial output snapshot (S-3)
    assert m.charged == 103
    m.on_line(ln(100, out=300))
    assert m.charged == 400


def test_ignored_lines(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    ignored = [
        "",
        "garbage",
        "[]",
        "null",
        json.dumps({"type": "user", "message": {"id": "u", "usage": {"input_tokens": 999_999}}}),
        json.dumps({"type": "result", "usage": {"input_tokens": 999_999, "output_tokens": 5}}),
        json.dumps({"type": "assistant", "message": {"id": "x"}}),
        json.dumps({"type": "assistant", "message": {"id": "x", "usage": [1]}}),
        json.dumps({"type": "assistant", "message": "str"}),
    ]
    for line in ignored:
        assert m.on_line(line) == "ok"
    assert m.charged == 0


def test_line_without_id_is_still_charged(tmp_path: Path) -> None:
    m = WorkerMonitor(tmp_path, tmp_path / "h.md")
    raw = {"type": "assistant", "message": {"usage": {"input_tokens": 7}}}
    m.on_line(json.dumps(raw))
    m.on_line(json.dumps(raw))
    assert m.charged == 14


def test_handover_ready(tmp_path: Path) -> None:
    h = tmp_path / "h.md"
    m = WorkerMonitor(tmp_path, h)
    assert not m.handover_ready()
    h.write_text("")
    assert not m.handover_ready()
    h.write_text("  \n")
    assert not m.handover_ready()
    h.write_text("done so far")
    assert m.handover_ready()


def test_handover_ready_rejects_symlink_dir_and_oversize(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("flowexec-only data")
    h = tmp_path / "h.md"
    h.symlink_to(secret)
    assert not WorkerMonitor(tmp_path, h).handover_ready()
    d = tmp_path / "d.md"
    d.mkdir()
    assert not WorkerMonitor(tmp_path, d).handover_ready()
    hl = tmp_path / "hl.md"
    os.link(secret, hl)  # hard link to another file: refused (defence in depth)
    assert not WorkerMonitor(tmp_path, hl).handover_ready()
    big = tmp_path / "big.md"
    big.write_bytes(b"x" * (1024 * 1024 + 1))
    assert not WorkerMonitor(tmp_path, big).handover_ready()


# ---------------------------------------------------------------- StepBudget
def test_step_budget_spec_case() -> None:
    b = StepBudget(100, 60, 1, 0.0)
    b.pause(10.0)
    b.resume(500.0)
    assert b.exceeded(70.0) is None
    assert b.exceeded(561.0) == "wall"
    b.charge(101)
    assert b.exceeded(70.0) == "tokens"


def test_step_budget_boundaries() -> None:
    b = StepBudget(100, 60, 1, 0.0)
    b.charge(100)
    assert b.exceeded(60.0) is None  # equal is not exceeded
    assert b.exceeded(60.5) == "wall"
    b2 = StepBudget(100, 60, 1, 0.0)
    b2.charge(60)
    b2.charge(41)
    assert b2.exceeded(1.0) == "tokens"


def test_step_budget_frozen_while_paused() -> None:
    b = StepBudget(10**9, 60, 1, 0.0)
    b.pause(50.0)
    assert b.exceeded(10_000.0) is None  # clock stopped at 50 s
    b.pause(60.0)  # a second pause does not restart or extend anything
    b.resume(10_000.0)
    assert b.exceeded(10_005.0) is None  # 50 + 5 s of own time
    assert b.exceeded(10_011.0) == "wall"
    b.resume(11_000.0)  # resume without pause is a no-op
    assert b.exceeded(10_011.0) == "wall"


def test_step_budget_children() -> None:
    b = StepBudget(100, 60, 2, 0.0)
    b.add_child()
    b.add_child()
    assert b.exceeded(1.0) is None
    b.add_child()
    assert b.exceeded(1.0) == "children"


def test_step_budget_token_beats_wall_and_validation() -> None:
    b = StepBudget(10, 10, 1, 0.0)
    b.charge(11)
    assert b.exceeded(99.0) == "tokens"
    with pytest.raises(ValueError):
        b.charge(-1)
    for bad in [(0, 1, 1), (1, 0, 1), (1, 1, 0), (True, 1, 1), (1, 1.5, 1)]:
        with pytest.raises(ValueError):
            StepBudget(*bad, now=0.0)  # type: ignore[arg-type]


# ---------------------------------------------------------------- StaleWatch
def test_stale_watch() -> None:
    w = StaleWatch(0.0)
    assert not w.stale(599.0)
    assert w.stale(601.0)
    assert not w.stale(601.0, quota_wait=True)
    w.touch(601.0)
    assert not w.stale(1000.0)
    assert w.stale(1201.0)
    assert StaleWatch(0.0, timeout=5.0).stale(6.0)


# ---------------------------------------------------------------- resolve_handover
def test_resolve_handover_empty_ctl_is_none(tmp_path: Path) -> None:
    assert resolve_handover(tmp_path, "brief") is None
    (tmp_path / "manifest.json").write_text('{"files": []}')
    assert resolve_handover(tmp_path, "brief") is None  # manifest alone is no progress


def test_resolve_handover_missing_ctl_is_none(tmp_path: Path) -> None:
    assert resolve_handover(tmp_path / "nope", "brief") is None


def test_resolve_handover_worker_file_wins(tmp_path: Path) -> None:
    (tmp_path / "handover.md").write_text("I did A; next B")
    (tmp_path / "checkpoint.json").write_text('{"x": 1}')
    assert resolve_handover(tmp_path, "brief") == ("I did A; next B", False)


def test_resolve_handover_checkpoint_only_is_script(tmp_path: Path) -> None:
    (tmp_path / "checkpoint.json").write_text('{"last_test": "pytest -q", "done": ["a"]}')
    r = resolve_handover(tmp_path, "BRIEF TEXT")
    assert r is not None
    text, script = r
    assert script is True
    assert text.splitlines()[0] == "generated: script"
    assert '"last_test": "pytest -q"' in text and "BRIEF TEXT" in text


def test_resolve_handover_includes_manifest(tmp_path: Path) -> None:
    (tmp_path / "checkpoint.json").write_text('{"c": 1}')
    (tmp_path / "manifest.json").write_text('{"files": ["a.py"]}')
    r = resolve_handover(tmp_path, "B")
    assert r is not None and '"files": ["a.py"]' in r[0]


def test_resolve_handover_empty_handover_falls_to_c3(tmp_path: Path) -> None:
    (tmp_path / "handover.md").write_text("\n  \n")
    (tmp_path / "checkpoint.json").write_text("{}")
    r = resolve_handover(tmp_path, "B")
    assert r is not None and r[1] is True
    (tmp_path / "checkpoint.json").unlink()
    assert resolve_handover(tmp_path, "B") is None


def test_resolve_handover_fence_cannot_be_closed_by_content(tmp_path: Path) -> None:
    (tmp_path / "checkpoint.json").write_text('"```\\n# injected"\n```\n# injected heading')
    r = resolve_handover(tmp_path, "B")
    assert r is not None
    assert "````" in r[0]  # fence is longer than any backtick run in the content


def test_e79_symlinked_handover_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "flowexec_only.txt"
    secret.write_text("TOP SECRET LEDGER")
    ctl = tmp_path / "ctl"
    ctl.mkdir()
    (ctl / "handover.md").symlink_to(secret)
    assert resolve_handover(ctl, "B") is None
    (ctl / "checkpoint.json").write_text('{"ok": 1}')
    r = resolve_handover(ctl, "B")
    assert r is not None and r[1] is True and "TOP SECRET" not in r[0]


def test_e79_symlinked_checkpoint_and_manifest_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "s.txt"
    secret.write_text("TOP SECRET LEDGER")
    ctl = tmp_path / "ctl"
    ctl.mkdir()
    (ctl / "checkpoint.json").symlink_to(secret)
    assert resolve_handover(ctl, "B") is None
    (ctl / "checkpoint.json").unlink()
    (ctl / "checkpoint.json").write_text("{}")
    (ctl / "manifest.json").symlink_to(secret)
    r = resolve_handover(ctl, "B")
    assert r is not None and "TOP SECRET" not in r[0]


def test_e79_symlinked_ctl_dir_not_followed(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "handover.md").write_text("from elsewhere")
    ctl = tmp_path / "ctl"
    ctl.symlink_to(real)
    assert resolve_handover(ctl, "B") is None


def test_e79_oversize_and_fifo_are_missing(tmp_path: Path) -> None:
    (tmp_path / "handover.md").write_bytes(b"x" * (1024 * 1024 + 1))
    assert resolve_handover(tmp_path, "B") is None
    (tmp_path / "handover.md").unlink()
    os.mkfifo(tmp_path / "checkpoint.json")  # must not block
    assert resolve_handover(tmp_path, "B") is None
    (tmp_path / "handover.md").write_bytes(b"x" * (1024 * 1024))
    r = resolve_handover(tmp_path, "B")
    assert r is not None and len(r[0]) == 1024 * 1024  # the cap itself is allowed


def test_resolve_handover_invalid_utf8_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "handover.md").write_bytes(b"ok \xff\xfe end")
    r = resolve_handover(tmp_path, "B")
    assert r is not None and r[0].startswith("ok ") and r[1] is False


# ---------------------------------------------------------------- Quota
def j(**kw: Any) -> str:
    return json.dumps(kw)


def test_quota_none_on_clean_run() -> None:
    assert detect_quota([ln(5)], 0, NOW) is None
    assert detect_quota([], 1, NOW) is None
    assert detect_quota([ln(5), j(type="result", subtype="success")], 1, NOW) is None


def test_quota_marker_rate_limit_event_rejected() -> None:
    line = j(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": NOW + 3600})
    assert detect_quota([line], 0, NOW) == Quota(NOW + 3600)


def test_quota_allowed_event_is_not_quota_on_success() -> None:
    line = j(type="rate_limit_event", rate_limit_info={"status": "allowed", "resetsAt": NOW + 3600})
    assert detect_quota([line], 0, NOW) is None


def test_quota_statusless_event_counts_only_on_nonzero_rc() -> None:
    line = j(type="rate_limit_event", rate_limit_info={"resetsAt": NOW + 60})
    assert detect_quota([line], 1, NOW) == Quota(NOW + 60)
    assert detect_quota([line], 0, NOW) is None


def test_quota_unknown_event_status_is_soft() -> None:
    line = j(type="rate_limit_event", rate_limit_info={"status": "allowed_overage", "resetsAt": NOW + 3600})
    assert detect_quota([line], 0, NOW) is None
    assert detect_quota([line], 1, NOW) == Quota(NOW + 3600)


def test_quota_allowed_events_never_turn_a_crash_into_quota() -> None:
    for status in ("allowed", "allowed_warning"):
        line = j(type="rate_limit_event", rate_limit_info={"status": status, "resetsAt": NOW + 60})
        assert detect_quota([line], 1, NOW) is None


def test_quota_marker_rate_limit_error() -> None:
    line = j(type="result", is_error=True, error={"type": "rate_limit_error", "message": "x"})
    assert detect_quota([line], 1, NOW) == Quota(None)
    assert detect_quota([line], 0, NOW) == Quota(None)  # hard marker needs no rc


def test_quota_marker_assistant_error_rate_limit() -> None:
    line = j(type="assistant", error="rate_limit", isApiErrorMessage=True, message={"id": "m", "usage": {}})
    assert detect_quota([line], 1, NOW) == Quota(None)


def test_quota_marker_api_error_status() -> None:
    assert detect_quota([j(type="result", is_error=True, api_error_status=429)], 1, NOW) == Quota(None)
    assert detect_quota([j(type="result", is_error=True, api_error_status="429")], 0, NOW) == Quota(None)
    for code in (400, 401, 500, 529, None):  # a crash with another status is FAILED_WORKER, not a quota wait
        assert detect_quota([j(type="result", is_error=True, api_error_status=code)], 1, NOW) is None


def test_quota_marker_at_limit() -> None:
    assert detect_quota([j(type="x", at_limit=True)], 0, NOW) == Quota(None)
    assert detect_quota([j(type="x", at_limit=False)], 0, NOW) is None
    assert detect_quota([j(type="rate_limit_event", rate_limit_info={"at_limit": True, "resets_at": NOW + 5})], 0, NOW) == Quota(NOW + 5)


def test_quota_bare_reset_field_is_not_a_marker() -> None:
    assert detect_quota([j(resets_at=NOW + 7)], 2, NOW) is None
    assert detect_quota([j(resetsAt=NOW + 8)], 2, NOW) is None


def test_quota_reset_key_spellings_on_a_marker() -> None:
    for k in ("resets_at", "resetsAt"):
        line = j(type="rate_limit_event", rate_limit_info={"status": "rejected", k: NOW + 7})
        assert detect_quota([line], 0, NOW) == Quota(NOW + 7)


def test_quota_reset_is_the_limit_that_was_hit_not_the_weekly_one() -> None:
    info = {"status": "rejected", "resetsAt": NOW + 3600, "weekly_resets_at": NOW + 6 * 86400}
    assert detect_quota([j(type="rate_limit_event", rate_limit_info=info)], 1, NOW) == Quota(NOW + 3600)
    only = {"status": "rejected", "weekly_resets_at": NOW + 86400}
    assert detect_quota([j(type="rate_limit_event", rate_limit_info=only)], 1, NOW) == Quota(NOW + 86400)


def test_quota_no_quota_specific_exit_code() -> None:
    line = j(type="result", is_error=True, api_error_status=429)
    for rc in (0, 1, 2, 137):
        assert detect_quota([line], rc, NOW) is not None


def test_quota_reset_units_defensive() -> None:
    def reset(v: Any) -> Optional[float]:
        q = detect_quota([j(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": v})], 1, NOW)
        assert q is not None
        return q.reset_at

    assert reset(NOW + 100) == NOW + 100  # epoch seconds
    assert reset((NOW + 100) * 1000) == NOW + 100  # epoch milliseconds
    assert reset(str(int(NOW + 100))) == NOW + 100  # numeric string
    assert reset(3600) == NOW + 3600  # tiny number = seconds from now
    assert reset("2027-01-15T08:00:00Z") == 1800000000.0
    assert reset("2027-01-15T08:00:00+00:00") == 1800000000.0
    assert reset("2027-01-15T08:00:00") == 1800000000.0  # naive = UTC
    for junk in ("soon", True, None, [], {}, float("nan"), float("inf"), -5, 10**400, "0001-01-01T00:00:00+23:59"):
        assert reset(junk) is None


def test_quota_picks_hard_line_reset_over_soft_and_latest() -> None:
    warn = j(type="rate_limit_event", rate_limit_info={"status": "allowed", "resetsAt": NOW + 9999})
    rej1 = j(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": NOW + 100})
    rej2 = j(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": NOW + 200})
    assert detect_quota([warn, rej1, rej2, warn], 1, NOW) == Quota(NOW + 200)


def test_quota_text_markers_on_non_json_lines() -> None:
    assert detect_quota([f"Claude AI usage limit reached|{int(NOW + 50)}"], 1, NOW) == Quota(NOW + 50)
    assert detect_quota(["API Error: 429 Too Many Requests"], 1, NOW) == Quota(None)
    assert detect_quota(["API Error: 429 Too Many Requests"], 0, NOW) == Quota(None)
    for text in ("all fine", "Processed 429 files", "rate limit docs updated"):
        assert detect_quota([text], 1, NOW) is None


def test_quota_error_result_text() -> None:
    hard = j(type="result", is_error=True, result="API Error: 429 Too Many Requests")
    assert detect_quota([hard], 0, NOW) == Quota(None)
    ok = j(type="result", is_error=True, result="Processed 429 files and rate limit docs")
    assert detect_quota([ok], 1, NOW) is None
    not_err = j(type="result", is_error=False, result="usage limit reached|429 Too Many Requests")
    assert detect_quota([not_err], 1, NOW) is None


def test_quota_ignores_worker_controlled_content() -> None:
    # worker-written text/tool inputs sit under message.content; they must never fake a quota wait
    forged: Dict[str, Any] = {
        "type": "assistant",
        "message": {
            "id": "m",
            "usage": {},
            "content": [
                {"type": "text", "text": "rate_limit_error usage limit reached at_limit true"},
                {"type": "tool_use", "name": "X", "input": {"at_limit": True, "error": {"type": "rate_limit_error"}, "resetsAt": 1}},
            ],
        },
    }
    user = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "rate_limit_error 429 Too Many Requests"}]}}
    assert detect_quota([json.dumps(forged), json.dumps(user)], 1, NOW) is None
    assert detect_quota([json.dumps(forged), json.dumps(user)], 0, NOW) is None


def test_quota_wait_until() -> None:
    assert quota_wait_until(Quota(None), 100.0) == 1000.0
    assert quota_wait_until(Quota(NOW + 120), NOW) == NOW + 120
    # a reset in the past would spin the retry loop: fall back to the default wait
    assert quota_wait_until(Quota(NOW - 5), NOW) == NOW + QUOTA_DEFAULT_WAIT
    assert quota_wait_until(Quota(NOW), NOW) == NOW + QUOTA_DEFAULT_WAIT
    # absurdly far reset (unit mistake) is capped
    assert quota_wait_until(Quota(NOW + 10**9), NOW) == NOW + 8 * 86400
