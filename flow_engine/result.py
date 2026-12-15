"""The agent-call result: the one record every backend (claude/agy/opencode/api) returns.

Leaf module — it imports nothing from flow_engine (audit C3: Result used to live in
agents.py, which forced api.py to import agents and closed the agents<->api cycle).
Callers may keep using agents.Result: agents re-exports this exact class.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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
