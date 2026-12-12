"""Per-step journal: one JSON line per attempt, so a retried, resumed or looping step knows what it already tried.

Layout: <plan dir>/journal/<sid>.jsonl. Every string is passed through redact() (secrets) before it is written.
"""

import json
import os
from pathlib import Path

from flow_engine import filelock
from flow_engine.secrets import redact

# Audit C3: journal must not import plan (plan imports journal at load time — that closed a cycle).
# plan installs the plans-dir getter here (a call-time read of the plans_dir global, so monkeypatching
# plan.plans_dir still works); redact comes straight from the secrets leaf. The fallback is the same
# expression as engine.ROOT / "plans".
_plans_dir = None


def set_plans_dir(fn):
    """Install the plans-dir getter (plan does this at import time)."""
    global _plans_dir
    _plans_dir = fn


def _plans_dir_path():
    if _plans_dir is not None:
        return _plans_dir()
    return Path(os.environ.get("FLOW_HOME") or Path(__file__).resolve().parent.parent) / "plans"


def _path(pid, sid):
    return _plans_dir_path() / pid / "journal" / f"{sid}.jsonl"


def _clean(v):
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def append(pid, sid, entry):
    p = _path(pid, sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(_clean(entry), ensure_ascii=False) + "\n"
    # "a+b" is O_APPEND: every write lands at EOF. A crash can leave a torn last line with no "\n";
    # end it first so the new record is not glued onto the fragment (read() drops the fragment).
    # One lock per journal, on a sibling file (byte 0 for everyone): the tail check and the write are one critical
    # section across processes. Locking the journal itself would not cover the bytes past EOF that a writer appends to.
    with open(p.with_name(p.name + ".lock"), "a+b") as lk:
        filelock.acquire(lk)
        try:
            with open(p, "a+b") as f:
                if f.seek(0, os.SEEK_END):
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        f.write(b"\n")
                f.write(line.encode("utf-8"))
        finally:
            filelock.release(lk)


def read(pid, sid):
    p = _path(pid, sid)
    if not p.is_file():
        return []
    out = []
    # split("\n") only: splitlines() also breaks on U+2028/U+2029/U+0085, which json.dumps(ensure_ascii=False) emits raw.
    # append writes "\n" only; a stray "\r" is JSON whitespace, so json.loads still accepts it.
    for line in p.read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            out.append(json.loads(line))
        except ValueError:  # a crash can leave one half-written line at the end
            continue
    return out


def _line(e):
    parts = [f"attempt {e.get('n', '?')} {e.get('status', '?')}"]
    if e.get("backend"):
        parts.append(f"via {e['backend']}")
    if e.get("failed"):
        parts.append("failed: " + ", ".join(e["failed"]))
    if e.get("files"):
        parts.append("files: " + ", ".join(e["files"][:10]))
    if e.get("drift"):
        parts.append("drift: " + ", ".join(e["drift"][:10]))
    if e.get("error"):
        parts.append("error: " + e["error"][:120])
    if e.get("reflection"):
        parts.append(e["reflection"])
    return " | ".join(parts)


def brief(pid, sid, limit=1200):
    """Compact text of the earlier attempts, newest whole lines first, at most `limit` UTF-8 bytes."""
    lines = [_line(e) for e in read(pid, sid)]
    kept, used = [], 0
    for line in reversed(lines):
        size = len(line.encode("utf-8")) + 1
        if used + size > limit:
            break
        kept.append(line)
        used += size
    if not kept and lines:  # one line alone is over the limit: cut it on a character boundary
        kept = [lines[-1].encode("utf-8")[:limit].decode("utf-8", errors="ignore")]
    return "\n".join(reversed(kept))
