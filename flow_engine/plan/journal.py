"""Gate reporting and reflection helpers: gate lines, failure fingerprints, reflection parsing."""

import hashlib
import re

from flow_engine import journal
from flow_engine.secrets import redact


def _gate_details(g):
    """What the failed gates found (security, code_verify and blast_radius name file:line and rule), so a retry knows what to fix."""
    bits = [f"{n}: {'; '.join(x['findings'][:5])}" for n, x in g["gates"].items() if not x["ok"] and x.get("findings")]
    return ("\nFindings: " + " | ".join(bits))[:900] if bits else ""


def _gate_line(g):
    return " ".join(f"{n}:{'skipped' if x.get('skipped') else ('ok' if x['ok'] else 'FAIL')}" for n, x in g["gates"].items())


def _reflection(text):
    """The 'REFLECTION: ...' line an agent opened its reply with, redacted and cut to 300 chars, or ''."""
    m = re.search(r"^[ \t]*REFLECTION:.*$", text or "", re.M)
    return redact(m.group(0).strip())[:300] if m else ""


def _claim(text):
    """The PASS/FAIL the agent claimed in its last 'CLAIM:' line, or None when it claimed nothing."""
    found = re.findall(r"^[ \t]*CLAIM:[ \t]*(PASS|FAIL)[ \t]*$", text or "", re.M)
    return found[-1] if found else None


def _fail_hash(fb):
    """Identity of a failure: digits stripped, so a line number or a timestamp moving does not make a new failure."""
    return hashlib.sha256(re.sub(r"\d+", "", fb).encode()).hexdigest()[:12]


def _streak(prior):
    """How many identical failures in a row end the journal, and the hash of the last one. Any entry without a hash ends a streak."""
    n, last = 0, None
    for e in prior:
        h = e.get("hash")
        n = (n + 1 if h == last else 1) if h else 0
        last = h or None
    return n, last


def _attempt_failure(ev):
    """Why the newest attempt failed (agent error, failed gates or the acceptance tail), or ''."""
    if not ev.get("attempts"):
        return ""
    a = ev["attempts"][-1]
    if "agent_error" in a:
        return a["agent_error"]
    if not a.get("gates_ok", True):
        return f"gates [{a['gates']}]"
    ac = a.get("acceptance", {})
    if not ac.get("ok", True):
        lines = (ac.get("tail") or "").strip().splitlines()
        return f"acceptance rc={ac.get('rc')} {lines[-1] if lines else ''}"
    return ""


__all__ = ["journal", "_gate_details", "_gate_line", "_reflection", "_claim", "_fail_hash", "_streak", "_attempt_failure"]
