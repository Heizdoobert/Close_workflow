"""Sprint 2 triage tests: signature classification, dead-letter guardrail, dry-run default, cleanup safety."""

import json
import os
import time

import pytest

from flow_engine import cleanup, triage


@pytest.fixture
def fake_root(tmp_path, monkeypatch):
    """A throwaway ROOT with incoming_tasks/failed, logs and plans, isolated from the real repo."""
    from flow_engine import engine
    monkeypatch.setattr(engine, "ROOT", tmp_path)
    monkeypatch.setattr(engine, "INCOMING", tmp_path / "incoming_tasks")
    monkeypatch.setattr(engine, "LOGS", tmp_path / "logs")
    (tmp_path / "incoming_tasks" / "failed").mkdir(parents=True)
    (tmp_path / "logs").mkdir()
    (tmp_path / "plans").mkdir()
    return tmp_path


def _failed(fake_root, tid, error):
    (fake_root / "incoming_tasks" / "failed" / f"20261123_120000_{tid}.txt").write_text("do the task", encoding="utf-8")
    (fake_root / "logs" / f"{tid}_20261123_120000.log").write_text(json.dumps({"error": error}) + "\n", encoding="utf-8")


# ---------- classify ----------

@pytest.mark.parametrize("error,cat,requeue", [
    ("opencode CLI not found", "transient:config", True),
    ("timeout after 600s", "transient:timeout", True),
    ("HTTP 429 rate limit", "transient:rate-limit", True),
    ("HTTP 503 service unavailable", "transient:rate-limit", True),
    ('#0 building with "kiri-build" instance', "infra:docker", False),
    ("! permission requested: external_directory", "policy:sandbox", False),
    ("ERROR:", "logic:empty-error", False),
    ("", "logic:empty-error", False),
    ("something nobody has seen before", "logic:unknown", False),
])
def test_classify(error, cat, requeue):
    assert triage.classify(error) == (cat, requeue)


# ---------- scan ----------

def test_scan_maps_tid_to_log_error(fake_root):
    _failed(fake_root, "111", "opencode CLI not found")
    _failed(fake_root, "222", "timeout after 600s")
    _failed(fake_root, "333", "ERROR:")
    rows = triage.scan()
    by_tid = {r["tid"]: r for r in rows}
    assert len(rows) == 3
    assert by_tid["111"]["category"] == "transient:config" and by_tid["111"]["action"] == "requeue"
    assert by_tid["222"]["category"] == "transient:timeout" and by_tid["222"]["action"] == "requeue"
    assert by_tid["333"]["category"] == "logic:empty-error" and by_tid["333"]["action"] == "report"


def test_scan_without_logs_reports_unknown(fake_root):
    (fake_root / "incoming_tasks" / "failed" / "20261123_120000_999.txt").write_text("task", encoding="utf-8")
    rows = triage.scan()
    assert rows[0]["category"] == "logic:empty-error" and rows[0]["action"] == "report"  # no log -> empty error -> report-only


# ---------- apply + dead-letter guardrail ----------

def test_apply_requeues_transient_and_writes_state(fake_root):
    _failed(fake_root, "111", "opencode CLI not found")
    counts = triage.apply(triage.scan())
    assert counts == {"requeued": 1, "dead_letter": 0, "reported": 0}
    assert (fake_root / "incoming_tasks" / "111.txt").is_file()          # back in the queue for the listener
    assert not (fake_root / "incoming_tasks" / "failed" / "20261123_120000_111.txt").exists()
    state = json.loads((fake_root / "incoming_tasks" / "triage_state.json").read_text())
    assert state["111"]["retry_count"] == 1


def test_dead_letter_guardrail_at_max_retries(fake_root):
    _failed(fake_root, "111", "opencode CLI not found")
    state_path = fake_root / "incoming_tasks" / "triage_state.json"
    state_path.write_text(json.dumps({"111": {"retry_count": triage.MAX_RETRIES}}), encoding="utf-8")
    rows = triage.scan()
    assert rows[0]["action"] == "dead_letter"
    counts = triage.apply(rows)
    assert counts["dead_letter"] == 1 and counts["requeued"] == 0
    dead = list((fake_root / "incoming_tasks" / "dead_letter").glob("NEEDS_HUMAN_*.txt"))
    assert len(dead) == 1 and dead[0].name.startswith("NEEDS_HUMAN_")
    assert not (fake_root / "incoming_tasks" / "111.txt").exists()       # never requeued again


def test_apply_never_touches_infra_or_logic(fake_root):
    _failed(fake_root, "222", '#0 building with "kiri-build" instance')
    _failed(fake_root, "333", "ERROR:")
    counts = triage.apply(triage.scan())
    assert counts == {"requeued": 0, "dead_letter": 0, "reported": 2}
    assert len(list((fake_root / "incoming_tasks" / "failed").glob("*.txt"))) == 2  # left in place for a human


# ---------- cleanup safety ----------

def _old_plan(fake_root, pid, status, age_days):
    d = fake_root / "plans" / pid
    (d / "journal").mkdir(parents=True)
    (d / "state.json").write_text(json.dumps({"id": pid, "status": status}), encoding="utf-8")
    old = time.time() - age_days * 86400
    os.utime(d, (old, old))
    os.utime(d / "state.json", (old, old))
    return d


def test_cleanup_archives_only_old_done_rejected(fake_root):
    old_done = _old_plan(fake_root, "p-done", "done", 40)
    old_rej = _old_plan(fake_root, "p-rej", "rejected", 40)
    _old_plan(fake_root, "p-new", "done", 5)                 # too young
    _old_plan(fake_root, "p-failed", "failed", 40)            # never touched
    _old_plan(fake_root, "p-partial", "partial", 40)           # never touched
    _old_plan(fake_root, "p-await", "awaiting_approval", 40)   # never touched
    lines = cleanup.run(apply=False)
    assert any("p-done" in line for line in lines) and any("p-failed" not in line for line in lines)
    assert any("DRY-RUN" in line for line in lines)
    assert old_done.is_dir()                                     # dry-run moved nothing
    lines = cleanup.run(apply=True)
    assert not old_done.exists() and not old_rej.exists()          # archived (moved into tar.gz)
    assert (fake_root / "plans" / "p-failed").is_dir() and (fake_root / "plans" / "p-partial").is_dir()
    archives = list((fake_root / "plans_archive").glob("plans-*.tar.gz"))
    assert len(archives) == 1
    import tarfile
    with tarfile.open(archives[0]) as tar:
        names = tar.getnames()
    assert any("p-done" in n for n in names) and any("p-rej" in n for n in names)
    assert not any("p-failed" in n for n in names)


def test_cleanup_archives_old_logs_and_journals(fake_root):
    old = time.time() - 20 * 86400
    log = fake_root / "logs" / "111_20261101_000000.log"
    log.write_text("{}\n", encoding="utf-8")
    os.utime(log, (old, old))
    j = fake_root / "plans" / "p1" / "journal" / "s1.jsonl"
    j.parent.mkdir(parents=True)
    j.write_text("{}\n", encoding="utf-8")
    os.utime(j, (old, old))
    cleanup.run(apply=True)
    assert not log.exists() and not j.exists()
    assert list((fake_root / "logs_archive").glob("logs-*.tar.gz"))


def test_cleanup_dry_run_changes_nothing(fake_root):
    _old_plan(fake_root, "p-done", "done", 40)
    before = sorted(p.name for p in (fake_root / "plans").iterdir())
    cleanup.run(apply=False)
    assert sorted(p.name for p in (fake_root / "plans").iterdir()) == before
    assert not (fake_root / "plans_archive").exists()


def test_cleanup_removes_the_journal_lock_with_its_journal(fake_root):
    old = time.time() - 20 * 86400
    j = fake_root / "plans" / "p1" / "journal" / "s1.jsonl"
    j.parent.mkdir(parents=True)
    j.write_text("{}\n", encoding="utf-8")
    lk = j.with_name(j.name + ".lock")
    lk.write_bytes(b"")
    for p in (j, lk):
        os.utime(p, (old, old))
    cleanup.run(apply=True)
    assert not j.exists() and not lk.exists()


def test_cleanup_keeps_journal_and_lock_of_a_running_plan(fake_root):
    from flow_engine import engine
    old = time.time() - 20 * 86400
    d = fake_root / "plans" / "p-run"
    (d / "journal").mkdir(parents=True)
    j = d / "journal" / "s1.jsonl"
    j.write_text("{}\n", encoding="utf-8")
    lk = j.with_name(j.name + ".lock")
    lk.write_bytes(b"")
    for p in (j, lk, d):
        os.utime(p, (old, old))
    run_lock = engine.try_lock(d / "run.lock")  # the runner of a live plan holds this
    try:
        cleanup.run(apply=True)
    finally:
        run_lock.close()
    assert j.exists() and lk.exists()
