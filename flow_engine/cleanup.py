"""Sprint 2 safe cleanup: archive finished plans and old logs/journals.

 ponytail: one module. Dry-run by default; --apply archives into tar.gz (plans_archive/, logs_archive/).
 Default: archive = move into the tarball, the originals are removed only because the tarball is the copy
 (SRS BR-6 keeps this). FLOW_CLEANUP_RM=1 additionally deletes the archived originals' source trees after
 archiving — opt-in, the user owns the consequence (SRS §4 BR-6). Plans that are running, awaiting_approval,
 partial or failed are never touched, whatever their age.
"""

from __future__ import annotations

import json
import os
import shutil
import tarfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from flow_engine import engine, plan

PLAN_DONE_STATUSES = ("done", "rejected")  # only these are archived; running/awaiting_approval/partial/failed are sacred
PLAN_AGE_DAYS = 30
LOG_AGE_DAYS = 14


def _mtime_days(path: str | Path, now: float | None = None) -> float:
    now = now or time.time()
    return (now - Path(path).stat().st_mtime) / 86400.0


def _plan_status(plan_dir: str | Path) -> str:
    try:
        return cast(str, json.loads((Path(plan_dir) / "state.json").read_text(encoding="utf-8")).get("status", ""))
    except (OSError, ValueError):
        return ""


def _archive(paths: Iterable[Path], archive_dir: str | Path, label: str) -> Path | None:
    """tar.gz the given files/dirs into archive_dir/<label>-<timestamp>.tar.gz, then remove the originals (move, not delete).
    FLOW_CLEANUP_RM=1 (SRS BR-6, opt-in): after the tarball is written, also delete the source trees — the user owns the consequence."""
    if not paths:
        return None
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = archive_dir / f"{label}-{stamp}.tar.gz"
    with tarfile.open(out, "w:gz") as tar:
        for p in paths:
            tar.add(p, arcname=os.path.relpath(p, engine.ROOT))
    rm = os.environ.get("FLOW_CLEANUP_RM", "0").strip().lower() in ("1", "true", "yes")  # SRS BR-6: opt-in rm after archiving; default keeps the move-into-tarball behaviour
    for p in paths:
        if p.is_dir():
            shutil.rmtree(p)  # the tarball above is the only copy: this is a move into the archive, not a deletion of data
        else:
            os.remove(p)
    if rm:
        # SRS BR-6 (opt-in, user owns the consequence): the tarball is the only surviving copy; the source trees are deleted as well
        for p in paths:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
    return out


def scan_plans(plans_dir: str | Path | None = None, older_than_days: float = PLAN_AGE_DAYS, now: float | None = None) -> list[tuple[Path, str, float]]:
    """Plan dirs whose state.json status is done/rejected and are older than older_than_days. Returns [(path, status, age_days)]."""
    plans_dir = Path(plans_dir) if plans_dir else engine.ROOT / "plans"
    out: list[tuple[Path, str, float]] = []
    if not plans_dir.is_dir():
        return out
    for d in sorted(plans_dir.iterdir()):
        if not d.is_dir():
            continue
        status = _plan_status(d)
        if status not in PLAN_DONE_STATUSES:
            continue
        age = _mtime_days(d, now)
        if age >= older_than_days:
            out.append((d, status, round(age, 1)))
    return out


def _run_lock_held(plan_dir: Path) -> bool:
    """True while a live runner holds the plan's run.lock (the same test plan.clean() uses)."""
    if not (plan_dir / "run.lock").exists():
        return False
    held = engine.try_lock(plan_dir / "run.lock")
    if held is None:
        return True
    held.close()
    return False


def scan_logs(logs_dir: str | Path | None = None, older_than_days: float = LOG_AGE_DAYS, now: float | None = None) -> tuple[list[Path], list[Path]]:
    """Old log files and journal jsonl files. Returns (log_files, journal_files)."""
    logs_dir = Path(logs_dir) if logs_dir else engine.LOGS
    log_files = [p for p in sorted(logs_dir.glob("*.log")) if _mtime_days(p, now) >= older_than_days] if logs_dir.is_dir() else []
    journal_files = []
    plans_dir = engine.ROOT / "plans"
    if plans_dir.is_dir():
        for j in sorted(plans_dir.glob("*/journal/*.jsonl")):
            # a live runner's journal is never archived; its .lock sibling is not a candidate (glob is *.jsonl)
            if _run_lock_held(j.parent.parent):
                continue
            if _mtime_days(j, now) >= older_than_days:
                journal_files.append(j)
    return log_files, journal_files


def run(apply: bool = False, plan_age_days: float = PLAN_AGE_DAYS, log_age_days: float = LOG_AGE_DAYS, now: float | None = None) -> list[str]:
    """Dry-run report lines by default; with apply=True, archive into plans_archive/ and logs_archive/."""
    lines = []
    plans = scan_plans(older_than_days=plan_age_days, now=now)
    log_files, journal_files = scan_logs(older_than_days=log_age_days, now=now)
    lines.append(f"plans to archive (done/rejected, >{plan_age_days}d): {len(plans)}")
    for d, status, age in plans:
        lines.append(f"  {d.name}  status={status}  age={age}d")
    lines.append(f"log files to archive (>{log_age_days}d): {len(log_files)} | journal files: {len(journal_files)}")
    if not apply:
        lines.append("DRY-RUN: nothing moved. Re-run with --apply to archive.")
        return lines
    if plans:
        for d, _, _ in plans:
            try:
                plan.discard_worktrees(d)  # its step worktrees live in the worktree cache, not in the plan dir; before the archive: the pinned wt_root is read from state.json
            except Exception as e:  # one bad plan (a pin that cannot be used, a repo gone) must not abort the whole run
                engine.log(json.dumps({"ts": engine.now(), "event": "cleanup_worktrees_failed", "plan": d.name, "error": f"{type(e).__name__}: {e}"[:200]}))
        out = _archive([d for d, _, _ in plans], engine.ROOT / "plans_archive", "plans")
        lines.append(f"archived {len(plans)} plans -> {out}")
    if log_files or journal_files:
        out = _archive(log_files + journal_files, engine.ROOT / "logs_archive", "logs")
        for j in journal_files:  # the .lock sibling (journal.append) has no content: remove it with its journal
            # Windows: another process may still hold the .lock open -> PermissionError. Skip it, the journal is already archived.
            # ponytail: a runner that starts during the run.lock probe in _run_lock_held gets "already running", the same
            # narrow window as plan.clean(); no extra lock is taken here.
            try:
                j.with_name(j.name + ".lock").unlink(missing_ok=True)
            except OSError:
                pass
        lines.append(f"archived {len(log_files) + len(journal_files)} log/journal files -> {out}")
    if not plans and not log_files and not journal_files:
        lines.append("nothing to clean")
    return lines
