"""plan -> human approval -> sub-agents in isolated git worktrees (parallel where independent) -> evidence report.

Layout, per plan: <ROOT>/plans/<pid>/{plan.json, plan.md, state.json, STATUS.md, run.log, run.lock, report.md, report.json, journal/, wt/}
Git: branch flow/<pid> holds the merged result; each step works on flowstep/<pid>/<step> in its own worktree and is merged
only after its gates and acceptance command pass. Nothing touches your current branch: you review and merge flow/<pid>.
state.json is the source of truth (Redis is a best-effort mirror), so a crashed runner can be resumed.
journal/<sid>.jsonl keeps one line per attempt, so a retried or resumed step knows what it already tried.
"""

from .lifecycle import (
    ACCEPT_TAIL_BYTES, EARLIER, ID, IDENT, JUNK, PLAN_PROMPT, REFLECT, SAME_TWICE, STEP_PROMPT,
    SWALLOWS, TRIVIAL_SEGMENT, WHERE_LIMIT, WIN_BAD_CHARS, WIN_RESERVED, CLEANABLE,
    PlanError, _atomic, _clean_plan, _epoch, _hash, _mirror, _mode_lost, _nomode, _sum_tokens,
    approve, clean, create, escaping_paths, extract_json, git, load, overlaps, plans_dir, render_md,
    reject, repo, retry, show, spawn, trivial_acceptance_reason, unsafe_path_reason, validate)
from .execute import (
    Ctx, _cleanup, _drift, _junk, _kill_group, _kill_orphans, _launchable, _new_group,
    _resume_if_dead, _tail, _touched, _track_group, accept, accepting, do_step, recover,
    resume_stale, run, status)
from .budget import BILLED_TOKENS, TOKEN_SPENT, _token_budget, _token_summary, billable
from .journal import (
    _attempt_failure, _claim, _fail_hash, _gate_details, _gate_line, _reflection, _streak)
from .ship import (
    _accept_at, _claims_for_decide, _claims_text, _facts, _json_call, _next_action, _token_md,
    _tokens_out, integrate, latest_here, plan_audit, report, review_pass, run_claims, scout_pass,
    ship_pass, where, where_text, write_status)
from flow_engine import agents
from flow_engine.secrets import SECRET_PATTERNS, no_secret_env, redact, redact_obj, redact_shapes

# Re-exported modules: tests (and callers) historically patched `plan.subprocess`, `plan.os` and
# `plan.agents`. Keep those names pointing at the real module objects after the split.
import os as _os
import subprocess as _subprocess

os = _os
subprocess = _subprocess

__all__ = [
    "ACCEPT_TAIL_BYTES", "BILLED_TOKENS", "CLEANABLE", "Ctx", "EARLIER", "ID", "IDENT", "JUNK",
    "PLAN_PROMPT", "PlanError", "REFLECT", "SAME_TWICE", "STEP_PROMPT", "SWALLOWS", "TOKEN_SPENT",
    "TRIVIAL_SEGMENT", "WHERE_LIMIT", "WIN_BAD_CHARS", "WIN_RESERVED",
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
    "unsafe_path_reason", "validate", "where", "where_text", "write_status", "SECRET_PATTERNS",
]
