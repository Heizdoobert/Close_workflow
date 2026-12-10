"""plan -> human approval -> sub-agents in isolated git worktrees (parallel where independent) -> evidence report.

This module is a thin facade: the implementation lives in the `flow_engine.plan` package
(lifecycle / execute / budget / journal / ship). It is kept so that old import paths and
internal relative imports keep working unchanged.
"""

from .plan import *
from .plan import (
    ACCEPT_TAIL_BYTES, BILLED_TOKENS, CLEANABLE, Ctx, EARLIER, ID, IDENT, JUNK, PLAN_PROMPT,
    PlanError, REFLECT, SAME_TWICE, STEP_PROMPT, SWALLOWS, TOKEN_SPENT, TRIVIAL_SEGMENT,
    WHERE_LIMIT, WIN_BAD_CHARS, WIN_RESERVED, SECRET_PATTERNS,
    _accept_at, _atomic, _attempt_failure, _claim, _claims_for_decide, _claims_text, _clean_plan,
    _cleanup, _drift, _epoch, _fail_hash, _facts, _gate_details, _gate_line, _hash, _json_call,
    _junk, _kill_group, _kill_orphans, _launchable, _mirror, _mode_lost, _new_group,
    _next_action, _nomode, _reflection, _resume_if_dead, _streak, _sum_tokens, _tail,
    _token_budget, _token_md, _token_summary, _tokens_out, _touched, _track_group, accept,
    accepting, agents, approve, billable, clean, create, do_step, escaping_paths, extract_json,
    git, integrate, latest_here, load, no_secret_env, overlaps, plan_audit, plans_dir, recover,
    redact, redact_obj, redact_shapes, reject, render_md, repo, report, resume_stale, retry,
    review_pass, run, run_claims, scout_pass, show, ship_pass, spawn, status, trivial_acceptance_reason,
    unsafe_path_reason, validate, where, where_text, write_status,
)

__all__ = [
    "ACCEPT_TAIL_BYTES", "BILLED_TOKENS", "CLEANABLE", "Ctx", "EARLIER", "ID", "IDENT", "JUNK",
    "PLAN_PROMPT", "PlanError", "REFLECT", "SAME_TWICE", "SECRET_PATTERNS", "STEP_PROMPT",
    "SWALLOWS", "TOKEN_SPENT", "TRIVIAL_SEGMENT", "WHERE_LIMIT", "WIN_BAD_CHARS", "WIN_RESERVED",
    "_accept_at", "_atomic", "_attempt_failure", "_claim", "_claims_for_decide", "_claims_text",
    "_clean_plan", "_cleanup", "_drift", "_epoch", "_fail_hash", "_facts", "_gate_details", "_gate_line",
    "_hash", "_json_call", "_junk", "_kill_group", "_kill_orphans", "_launchable", "_mirror",
    "_mode_lost", "_new_group", "_next_action", "_nomode", "_reflection", "_resume_if_dead",
    "_streak", "_sum_tokens", "_tail", "_token_budget", "_token_md", "_token_summary", "_tokens_out",
    "_touched", "_track_group", "accept", "accepting", "agents", "approve", "billable", "clean",
    "create", "do_step", "escaping_paths", "extract_json", "git", "integrate", "latest_here", "load",
    "no_secret_env", "overlaps", "plan_audit", "plans_dir", "recover", "redact", "redact_obj",
    "redact_shapes", "reject", "render_md", "repo", "report", "resume_stale", "retry", "review_pass",
    "run", "run_claims", "scout_pass", "show", "ship_pass", "spawn", "status", "trivial_acceptance_reason",
    "unsafe_path_reason", "validate", "where", "where_text", "write_status",
]
