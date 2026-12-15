"""Sprint 2 auto-triage: classify incoming_tasks/failed/*.txt by error signature, requeue transient ones, dead-letter the rest.

 ponytail: one module, no new dependencies. The failed task file holds the prompt; the real error lives in
 logs/<tid>_*.log (one JSON record per line, field "error"). Retry state is one JSON file:
 incoming_tasks/triage_state.json {tid: {"retry_count": n, "last_error": "...", "last_triage": "..."}}.

 Guardrail: a task whose retry_count reaches MAX_RETRIES (2) goes to incoming_tasks/dead_letter/ tagged
 NEEDS_HUMAN and is never auto-retried again. Infrastructure and logic failures are only reported, never requeued.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, cast

from flow_engine import engine

MAX_RETRIES = 2  # retry_count >= this and still failing -> dead letter, never auto-retried again
NEEDS_HUMAN = "NEEDS_HUMAN"

# signature -> (category, requeue?) — order matters: first match wins
SIGNATURES = [
    (re.compile(r"opencode cli not found", re.IGNORECASE), "transient:config", True),
    (re.compile(r"time[sd]?[ -]?out|timeout", re.IGNORECASE), "transient:timeout", True),
    (re.compile(r"\b(429|503)\b"), "transient:rate-limit", True),
    (re.compile(r"docker|buildkit|kiri-build", re.IGNORECASE), "infra:docker", False),
    (re.compile(r"permission requested|auto-reject|sandbox", re.IGNORECASE), "policy:sandbox", False),
    (re.compile(r"^\s*ERROR:\s*$|^$"), "logic:empty-error", False),
]
UNKNOWN = ("logic:unknown", False)


def classify(error: str | None) -> tuple[str, bool]:
    """(category, requeue?) for an error string. Unknown errors are reported, never requeued."""
    text = (error or "").strip()
    for rx, cat, requeue in SIGNATURES:
        if rx.search(text):
            return cat, requeue
    return UNKNOWN


def _tid_of(name: str | Path) -> str:
    """The task id of a failed-task file name: the last _-segment before .txt (engine names them <stamp>_<tid>.txt)."""
    stem = Path(name).stem
    return stem.rsplit("_", 1)[-1] if "_" in stem else stem


def _error_of(tid: str, logs_dir: str | Path) -> str:
    """The error field of the newest logs/<tid>_*.log record, or '' when there is no log."""
    best = ""
    for log in sorted(Path(logs_dir).glob(f"{tid}_*.log")):
        try:
            rec = json.loads(log.read_text(encoding="utf-8").strip().splitlines()[-1])
            best = str(rec.get("error") or "")
        except (OSError, ValueError, IndexError):
            continue
    return best


def _state_path(incoming: str | Path) -> Path:
    return Path(incoming) / "triage_state.json"


def _load_state(incoming: str | Path) -> dict[str, Any]:
    try:
        return cast(dict[str, Any], json.loads(_state_path(incoming).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _save_state(incoming: str | Path, state: dict[str, Any]) -> None:
    p = _state_path(incoming)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def scan(incoming: str | Path | None = None, logs: str | Path | None = None) -> list[dict[str, Any]]:
    """Classify every failed task file. Returns [{"tid", "file", "error", "category", "requeue", "retry_count", "action"}].

    action is what --apply would do: "requeue", "dead_letter", "report" (infra/logic: left in place) or "skip".
    """
    incoming = Path(incoming) if incoming else engine.INCOMING
    logs = Path(logs) if logs else engine.LOGS
    state = _load_state(incoming)
    rows: list[dict[str, Any]] = []
    for f in sorted(Path(incoming / "failed").glob("*.txt")) if (Path(incoming / "failed").is_dir()) else []:
        tid = _tid_of(f.name)
        error = _error_of(tid, logs)
        cat, requeue = classify(error)
        rc = int(state.get(tid, {}).get("retry_count", 0))
        if requeue and rc >= MAX_RETRIES:
            action = "dead_letter"
        elif requeue:
            action = "requeue"
        else:
            action = "report"
        rows.append({"tid": tid, "file": f.name, "error": error[:200], "category": cat, "requeue": requeue,
                     "retry_count": rc, "action": action})
    return rows


def apply(rows: list[dict[str, Any]], incoming: str | Path | None = None) -> dict[str, int]:
    """Execute the triage: requeue transient tasks (retry_count+1), dead-letter the exhausted ones. Returns counts."""
    incoming = Path(incoming) if incoming else engine.INCOMING
    failed = Path(incoming) / "failed"
    dead = Path(incoming) / "dead_letter"
    dead.mkdir(parents=True, exist_ok=True)
    state = _load_state(incoming)
    counts = {"requeued": 0, "dead_letter": 0, "reported": 0}
    for r in rows:
        src = failed / r["file"]
        if not src.is_file():
            continue
        if r["action"] == "dead_letter":
            shutil.move(str(src), str(dead / f"NEEDS_HUMAN_{r['file']}"))
            state[r["tid"]] = {"retry_count": r["retry_count"], "last_error": r["error"], "last_triage": time.strftime("%Y-%m-%dT%H:%M:%S")}
            counts["dead_letter"] += 1
        elif r["action"] == "requeue":
            shutil.move(str(src), str(Path(incoming) / f"{r['tid']}.txt"))
            state[r["tid"]] = {"retry_count": r["retry_count"] + 1, "last_error": r["error"], "last_triage": time.strftime("%Y-%m-%dT%H:%M:%S")}
            counts["requeued"] += 1
        else:
            state[r["tid"]] = {"retry_count": r["retry_count"], "last_error": r["error"], "last_triage": time.strftime("%Y-%m-%dT%H:%M:%S")}
            counts["reported"] += 1
    _save_state(incoming, state)
    return counts


def report(rows: list[dict[str, Any]]) -> str:
    """One line per task plus a category summary: what a dry-run shows before anything moves."""
    lines = []
    for r in rows:
        lines.append(f"{r['action']:<12} {r['file']:<45} retry={r['retry_count']}  {r['category']:<22} {r['error'][:80]}")
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["category"]] = counts.get(r["category"], 0) + 1
    lines.append("")
    lines.append("summary: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    lines.append(f"total: {len(rows)} | requeue: {sum(1 for r in rows if r['action'] == 'requeue')} | "
                 f"dead_letter: {sum(1 for r in rows if r['action'] == 'dead_letter')} | "
                 f"report-only: {sum(1 for r in rows if r['action'] == 'report')}")
    return "\n".join(lines)
