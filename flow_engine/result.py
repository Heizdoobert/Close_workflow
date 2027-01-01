"""The agent-call result: the one record every backend (claude/agy/opencode/api) returns.

Leaf module — it imports only the leaf secrets from flow_engine (audit C3: Result used to live in
agents.py, which forced api.py to import agents and closed the agents<->api cycle).
Callers may keep using agents.Result: agents re-exports this exact class.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from flow_engine import secrets

# errors no retry can fix: fail loudly instead of looping forever
PERMANENT = re.compile(r"\b(401|403)\b|api key|unauthori[sz]ed|forbidden|expired|invalid (model|argument)|(model|command) .{0,40}not found|unknown model|unsupported model|billing|"
                       r"OCI runtime|no such file or directory|exec failed|permission denied|docker daemon|not found in \$PATH", re.IGNORECASE)

# a stored error is head + mark + tail, 300 characters in all: plan.py keeps the first 300, and the cause is often at the end
_ERR_HEAD, _ERR_MARK, _ERR_TAIL = 146, " [...] ", 147
# how much is classified. Text that can hold the agent's own answer or a transcript: only the start, so words of the answer decide nothing.
# A real error stream (stderr, CLI error event, exception, HTTP error): this much of each end, the cause is often last
_ERR_SCAN_ANSWER, _ERR_SCAN = 400, 2000


@dataclass
class Result:
    ok: bool
    text: str = ""
    cost: float | None = 0.0  # None = unknown (the model has no known price): never a guessed number
    tokens: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    transient: bool = False
    backend: str = ""
    session: str = ""  # agy conversation id, for explicit caller-requested continuation
    over_budget: bool = False  # the call's cost exceeded its budget: never retried, never handed to another backend
    retry_after: float = 0.0  # seconds the server asked us to wait (HTTP Retry-After); call() waits at least this long, still under its ceiling
    budget: bool = False  # the plan's token budget refused this call: no later backend may take it over, a CLI call cannot be capped
    unknown_cost: int = 0  # attempts behind this result whose USD cost was unknown (no price): their tokens count, their USD is not in cost
    permanent: bool | None = None  # did PERMANENT match the classified text, before cut and redaction; None = never classified


def cut_error(msg: str | None, stream: bool = False) -> tuple[str, str, bool]:
    """(text to store, text to classify, is it permanent) for a backend error. stream: msg is a real error stream, not answer text."""
    msg = (msg or "unknown error").strip()
    if not stream:
        seen = msg[:_ERR_SCAN_ANSWER]
    else:
        seen = msg if len(msg) <= 2 * _ERR_SCAN else f"{msg[:_ERR_SCAN]}\n{msg[-_ERR_SCAN:]}"
    msg = secrets.redact(msg)  # redact first: a cut token would escape the pattern
    if len(msg) > _ERR_HEAD + len(_ERR_MARK) + _ERR_TAIL:
        msg = msg[:_ERR_HEAD] + _ERR_MARK + msg[-_ERR_TAIL:]
    return msg, seen, PERMANENT.search(seen) is not None
