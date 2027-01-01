"""plan -> human approval -> sub-agents in isolated git worktrees (parallel where independent) -> evidence report.

Layout, per plan: <ROOT>/plans/<pid>/{plan.json, plan.md, state.json, STATUS.md, run.log, run.lock, report.md, report.json, journal/}; worktrees in wt_base()/<engine tag>/<pid>/ (see wt_root)
Git: branch flow/<pid> holds the merged result; each step works on flowstep/<pid>/<step> in its own worktree and is merged
only after its gates and acceptance command pass. Nothing touches your current branch: you review and merge flow/<pid>.
state.json is the source of truth (Redis is a best-effort mirror), so a crashed runner can be resumed.
journal/<sid>.jsonl keeps one line per attempt, so a retried or resumed step knows what it already tried.
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from flow_engine import (
    agents,
    audit,
    auditlog,
    bridge,
    claims,
    claims_llm,
    engine,
    gate,
    human,
    intake,
    interview,
    journal,
    method,
    patch_approval,
    sandbox,
)
from flow_engine.planbase import (  # re-exported: plan.PlanError / plan.extract_json / plan.repo are the de-facto public names (audit F8)
    PlanError,
    extract_json,
    no_work_tree,
    repo,
    toplevel,
)

# Audit R2: cohesive clusters moved to leaf modules; re-exported here so every plan.X name
# keeps resolving exactly as before (public surface unchanged).
from flow_engine.plangit import (  # noqa: F401  (re-export: WIN_RESERVED/WIN_BAD_CHARS/_REPO_LOCKS/_REPO_LOCKS_GUARD/_RepoGitLock have no in-plan use after the move)
    _REPO_LOCKS,
    _REPO_LOCKS_GUARD,
    GIT_TIMEOUT,
    IDENT,
    JUNK,
    LONG_GIT_TIMEOUT,
    WIN_BAD_CHARS,
    WIN_RESERVED,
    GitTimeout,
    _atomic,
    _git_repo_lock,
    _RepoGitLock,
    escaping_paths,
    git,
    unsafe_path_reason,
)
from flow_engine.planprompts import (
    EARLIER,
    GATE_RULES,
    PLAN_PROMPT,
    REFLECT,
    RETRY_PROMPT,
    SAME_TWICE,
    STEP_PROMPT,
)
from flow_engine.plantokens import (  # noqa: F401  (re-export: BILLED_TOKENS/_token_budget/billable have no in-plan use after the move)
    BILLED_TOKENS,
    TOKEN_SPENT,
    _token_budget,
    _token_summary,
    billable,
)

# SECRET_PATTERNS and redact live in secrets.py; they stay importable from here
from flow_engine.secrets import (  # noqa: F401  (SECRET_PATTERNS re-exported: callers import it from here)
    SECRET_PATTERNS,
    no_secret_env,
    redact,
    redact_obj,
    redact_shapes,
)

ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ACCEPT_TAIL_BYTES = 64 * 1024  # per stream; only the last part is kept for the report and the retry prompt


WHERE_LIMIT = 1500  # `flow-task where` and STATUS.md stay small enough to read in one look


def plans_dir():
    return engine.ROOT / "plans"


def wt_base():
    """Parent of every plan's worktrees: $XDG_CACHE_HOME/flow/wt (default ~/.cache/flow/wt). Outside the engine tree on purpose:
    `claude -p` loads every CLAUDE.md above its cwd, and a worktree under plans/ paid the engine's own docs (~11K tokens) on every step call."""
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"
    return base / "flow" / "wt"


def _inside(p, root):
    rp, rr = Path(os.path.realpath(p)), Path(os.path.realpath(root))
    return rp == rr or rr in rp.parents


def _pinned(d):
    """state.json of a plan dir, {} when unreadable or not an object (cleanup must not fail on it)."""
    try:
        state = json.loads((d / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _engine_tag():
    """Short stable tag of this engine tree: two engines (two checkouts) never share a worktree root."""
    return hashlib.sha256(str(engine.ROOT.resolve()).encode("utf-8")).hexdigest()[:12]


def _default_roots(pid):
    """Where a new plan's worktrees go: wt_base()/<engine tag>/<pid>, the temp dir as second choice."""
    return [wt_base() / _engine_tag() / pid, Path(tempfile.gettempdir()) / "flow-wt" / _engine_tag() / pid]


def _legacy_roots(d):
    """Places older engines used: plans/<pid>/wt, wt_base()/<pid> (before the engine tag), tempdir/flow-wt/<pid>."""
    return [d / "wt", wt_base() / d.name, Path(tempfile.gettempdir()) / "flow-wt" / d.name]


def _usable_root(p):
    """A candidate root is used only when it is not itself a symlink: resolving it would make the link's target (possibly a user dir) an
    allowed root. The check is leaf-only on purpose: a symlinked HOME or XDG_CACHE_HOME (a parent) keeps working, and discard_worktrees
    deletes a child only when its .git file names this repo's worktree metadata, so a symlinked parent cannot lead it to a non-worktree."""
    return not os.path.islink(p)


def _allowed_roots(d):
    """The only places a plan's worktrees may be, resolved. A candidate that is itself a symlink is left out (see _usable_root)."""
    return {os.path.realpath(p) for p in _default_roots(d.name) + _legacy_roots(d) if _usable_root(p)}


def _plan_repo(d):
    """The target repo recorded in plan.json, or None."""
    try:
        repo_dir = json.loads((d / "plan.json").read_text(encoding="utf-8")).get("repo")
    except (OSError, ValueError, AttributeError):
        return None
    return repo_dir if isinstance(repo_dir, str) and repo_dir else None


def _pinned_root(d, state):
    """state.json wt_root when it is one of the allowed places, returned resolved (every later filesystem call uses that path); anything
    else (a hand-edited or tampered state, a pin through a symlink) is logged and ignored. A pin is never trusted to choose what gets
    deleted: discard only removes worktrees git lists under an allowed root."""
    value = state.get("wt_root") if isinstance(state, dict) else None
    if not value:
        return None
    try:
        resolved = os.path.realpath(str(value))
        ok = os.path.isabs(str(value)) and resolved in _allowed_roots(d)
    except (ValueError, OSError, TypeError):  # NUL byte and friends: not a path
        ok = False
    if ok:
        return Path(resolved)
    engine.log(json.dumps({"ts": engine.now(), "event": "wt_root_ignored", "plan": d.name, "wt_root": str(value)[:200]}))
    return None


def wt_root(d, state=None, repo=None):
    """The directory holding one plan's worktrees: <sid>/ per step and _plan/. A valid root pinned in state.json (wt_root) wins; a plan
    that still has plans/<pid>/wt keeps it; a new plan gets wt_base()/<engine tag>/<pid>. Never inside the engine tree or the target
    repo: falls back to the system temp dir. An existing dir there is reused (the same engine wrote it; resume reads its worktrees)."""
    pinned = _pinned_root(d, state)
    if pinned:
        return pinned
    if (d / "wt").is_dir():
        return d / "wt"
    bad = [engine.ROOT] + ([Path(repo)] if repo else [])
    for root in _default_roots(d.name):
        if _usable_root(root) and not any(_inside(root, b) for b in bad):
            return root
    raise PlanError("no usable worktree root: every default candidate is a symlink or would sit inside the engine or the target repo")


def wt_dirs(d, state=None):
    """Every directory this plan's worktrees may be in: the pinned one (if valid), the current defaults and the legacy locations."""
    pinned = _pinned_root(d, state)
    return sorted(set(_default_roots(d.name) + _legacy_roots(d)) | ({pinned} if pinned else set()))


def _own_repo(repo_dir):
    """True when repo_dir is a git repo root itself (its toplevel is itself). A plain dir inside another repo is not: git answers
    for the outer repo, so its worktrees and .git must not be taken as the plan's."""
    try:
        top = subprocess.run(["git", "-C", repo_dir, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=60)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return top.returncode == 0 and os.path.realpath(top.stdout.strip()) == os.path.realpath(repo_dir)


def _worktrees_listed(repo_dir):
    """Resolved paths of the repo's linked worktrees; [] when git cannot say (repo gone, not a repo, or not a repo root of its own: see
    _own_repo). The first entry is the main checkout, never listed: a repo that sits inside a root must not be taken for one of the plan's worktrees."""
    if not _own_repo(repo_dir):
        return []
    try:
        out = subprocess.run(["git", "-C", repo_dir, "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    paths = [os.path.realpath(line[len("worktree "):]) for line in out.splitlines() if line.startswith("worktree ")]
    return paths[1:]


def _git_common_dir(repo_dir):
    """The repo's shared .git dir (the main checkout's .git, also for a linked worktree), resolved; None when git cannot say, or when
    repo_dir is not a repo root itself (a plain dir inside another repo: git would answer with the outer repo's .git)."""
    if not _own_repo(repo_dir):
        return None
    try:
        out = subprocess.run(["git", "-C", repo_dir, "rev-parse", "--git-common-dir"], capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return os.path.realpath(os.path.join(repo_dir, out)) if out else None


def _own_linked_worktree(child, common):
    """True when the child's .git file is `gitdir: <common>/worktrees/<name>` AND git's back-pointer <common>/worktrees/<name>/gitdir names
    this child's .git. Git writes both for a linked worktree of this repo. A forged file (gitdir: /nowhere, another repo), a sibling's
    metadata, or pruned metadata (no back-pointer) is not, so its dir is left alone."""
    if common is None:
        return False
    try:
        line = (child / ".git").read_text(encoding="utf-8")[:4096].strip().partition("\n")[0].strip()
        if not line.startswith("gitdir:"):
            return False
        target = line[len("gitdir:"):].strip()
        if not os.path.isabs(target):
            target = os.path.join(child, target)
        target = os.path.realpath(target)
        if os.path.dirname(target) != os.path.realpath(os.path.join(common, "worktrees")):
            return False
        back = Path(target, "gitdir").read_text(encoding="utf-8")[:4096].strip()
        return os.path.realpath(os.path.join(target, back)) == os.path.realpath(os.path.join(child, ".git"))
    except (OSError, ValueError):
        return False


def discard_worktrees(d):
    """Remove one plan's step worktrees (selftest's own plan, cleanup). A whole root is never rmtree'd: for each allowed root that exists,
    `git worktree remove --force` every worktree of the plan's repo directly inside it (<root>/<sid> or <root>/_plan). A child git could
    not remove is rmtree'd alone only when it is a linked worktree of this repo (its .git is a file that names <common>/worktrees/<name>,
    see _own_linked_worktree); a real repo, a forged .git file, or a plain dir with a step's name is left and logged. Other files in a root are left and logged. An emptied root, then its parent (the engine tag dir),
    is removed."""
    try:
        pj = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pj = {}
    steps = pj.get("steps") if isinstance(pj, dict) else None
    names = {"_plan"} | {s.get("id") for s in (steps if isinstance(steps, list) else []) if isinstance(s, dict)}
    repo_dir = _plan_repo(d)
    listed = set(_worktrees_listed(repo_dir)) if repo_dir else set()
    common = _git_common_dir(repo_dir) if repo_dir else None
    for root in wt_dirs(d, _pinned(d)):
        if not root.is_dir() or root.is_symlink():
            continue
        leftovers = []
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                leftovers.append(child.name)  # a file or a link is not ours to delete
                continue
            real = os.path.realpath(child)
            if real in listed:
                try:
                    git(repo_dir, "worktree", "remove", "--force", str(child), check=False, timeout=LONG_GIT_TIMEOUT)
                except PlanError:
                    pass  # git failed or hung (group killed): the real-dir fallback below removes this child alone
            elif child.name not in names:
                leftovers.append(child.name)  # a real dir this plan does not own: not deleted
                continue
            gitfile = (child / ".git").is_file() and not (child / ".git").is_symlink()
            if gitfile and _own_linked_worktree(child, common):  # git could not remove it: this child alone, never the root
                shutil.rmtree(child, ignore_errors=True)
            elif child.exists():  # a repo (.git dir) or a plain dir named after a step: not ours
                leftovers.append(child.name)
        if leftovers:
            engine.log(json.dumps({"ts": engine.now(), "event": "wt_leftover", "plan": d.name, "root": str(root)[:200], "names": leftovers[:20]}))
        try:
            root.rmdir()  # only when empty
            root.parent.rmdir()  # the engine tag dir, only when empty: no data can be in an empty dir
        except OSError:
            pass


# Audit C3: journal reads the plans dir through this seam (call-time read of the plans_dir global, so
# monkeypatching plan.plans_dir still works) instead of importing plan, which would close a cycle.
journal.set_plans_dir(lambda: plans_dir())


def _mode_lost(path):
    """True when the filesystem under `path` shows every file as executable (NTFS/FAT/exFAT through FUSE): git then sees a mode change in every worktree file."""
    import tempfile
    path.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path) as f:
        os.chmod(f.name, 0o644)
        return bool(os.stat(f.name).st_mode & 0o111)


def _nomode():
    """Worktrees live under wt_base(), which can be on another filesystem than the repo. If that one cannot keep file modes, every checked-out file reads as `old mode 100644 new mode 100755`: the plan
    worktree turns dirty, `git merge` refuses and every step fails. Real run: repo on ext4, FLOW_SKILL on NTFS. The env var reaches every git call here, the gates and the agents. Cost: a mode change
    (chmod +x) made by a step is not committed on such a filesystem, which could not keep it anyway."""
    n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    if any(os.environ.get(f"GIT_CONFIG_KEY_{i}") == "core.fileMode" for i in range(n)) or not _mode_lost(wt_base()):
        return
    os.environ.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "core.fileMode", f"GIT_CONFIG_VALUE_{n}": "false"})


TRIVIAL_SEGMENT = re.compile(r"(true|:|exit(\s+\d+)?|(echo|printf)(\s.*)?)")
SWALLOWS = re.compile(r"(true|:|exit\s+0|(echo|printf)(\s.*)?)")  # always succeeds: after `||` or as the last `;` part it hides every failure before it


def trivial_acceptance_reason(cmd):
    """Why an acceptance command proves nothing ('' when it can really fail): empty, or every segment is true, :, exit N, echo or printf."""
    segments = [s.strip() for s in re.split(r"&&|\|\||;|\|", cmd or "")]
    segments = [s for s in segments if s]
    if not segments:
        return "empty acceptance command"
    if all(TRIVIAL_SEGMENT.fullmatch(s) for s in segments):
        return f"trivial acceptance command {cmd.strip()!r} proves nothing"
    parts = [p.strip() for p in re.split(r"(&&|\|\||;|\|)", cmd)]  # even index = segment, odd = the operator before the next one
    ops = [(parts[i - 1], parts[i]) for i in range(2, len(parts), 2) if parts[i]]
    if any(op == "||" and SWALLOWS.fullmatch(seg) for op, seg in ops) or (ops and ops[-1][0] == ";" and SWALLOWS.fullmatch(ops[-1][1])):
        return f"acceptance command {cmd.strip()!r} ends in a step that always succeeds, so it cannot fail"
    return ""


def validate(plan, max_steps=None):
    """Normalise and check a plan: ids, required text, safe relative paths, existing deps, no cycles, real acceptance."""
    max_steps = max_steps or int(os.environ.get("FLOW_MAX_STEPS", "8"))
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not 1 <= len(steps) <= max_steps:
        raise PlanError(f"plan needs 1..{max_steps} steps")
    ids = []
    for s in steps:
        if not isinstance(s, dict):
            raise PlanError("step is not an object")
        sid = str(s.get("id", ""))
        if not sid.strip() or not ID.match(sid) or sid in ids:
            raise PlanError(f"bad or duplicate step id {sid!r}")
        ids.append(sid)
        s["id"] = sid
        for k in ("title", "reason", "prompt"):
            if not isinstance(s.get(k), str) or not s[k].strip():
                raise PlanError(f"step {sid}: missing {k}")
        for k in ("deps", "files"):  # a string would be split into characters, a number would crash: ask the planner again instead
            if not isinstance(s.get(k) or [], list):
                raise PlanError(f"step {sid}: {k} must be a list")
        if not all(isinstance(f, str) for f in s.get("files") or []):
            raise PlanError(f"step {sid}: files must be paths (strings)")
        s["deps"] = [str(d) for d in (s.get("deps") or [])]
        s["files"] = list(s.get("files") or [])
        for f in s["files"]:
            why = unsafe_path_reason(f)
            if why:
                raise PlanError(f"step {sid}: unsafe path {f!r} ({why})")
        # allow_outside: opt-in paths this step may also touch without an outside-plan warning.
        # Same safety bar as files (relative, no .., no Windows-reserved names) — a new key, so a default plan without it is unchanged.
        ao = s.get("allow_outside")
        if ao is not None and (not isinstance(ao, list) or not all(isinstance(f, str) for f in ao)):
            raise PlanError(f"step {sid}: allow_outside must be a list of path strings")
        for f in ao or []:
            if not f or f != f.strip():
                raise PlanError(f"step {sid}: allow_outside paths must be non-empty, unspaced strings")
            why = unsafe_path_reason(f)
            if why:
                raise PlanError(f"step {sid}: unsafe allow_outside path {f!r} ({why})")
        s["allow_outside"] = list(ao or [])
        s["kind"] = "general" if s.get("kind") == "general" else "code"  # picks the model: code steps -> GPT-OSS first, the rest -> Gemini
        s["acceptance"] = str(s.get("acceptance") or "").strip()
        why = trivial_acceptance_reason(s["acceptance"])
        if why:
            raise PlanError(f"step {sid}: {why}")
    for s in steps:
        for d in s["deps"]:
            if d not in ids or d == s["id"]:
                raise PlanError(f"step {s['id']}: bad dependency {d!r}")
    left, done = {s["id"]: set(s["deps"]) for s in steps}, set()
    while left:  # Kahn: a round with no progress means a cycle
        ready = [i for i, d in left.items() if d <= done]
        if not ready:
            raise PlanError("dependency cycle")
        for i in ready:
            done.add(i)
            del left[i]
    return plan


def render_md(pid, plan, state):
    out = [f"# Plan {pid}", f"Goal: {plan['goal']}", f"Status: {state['status']}  | base {plan['base'][:8]}  | model: {state.get('parent_model') or 'default'}", ""]
    if state.get("review_hash"):
        out.append(f"Task {state['task_id']} | revision {state['revision']} | review hash {state['review_hash']}")
    if plan.get("candidate"):
        out.append(f"Candidate commit: {plan['candidate']}")
    out += interview.md(plan.get("brief")) + method.md(plan.get("analysis"))
    if state.get("dirty_files"):
        out += ["WARNING: the repo has uncommitted changes. Steps start from the base commit, so these are NOT part of the plan:"]
        out += [f"  {line}" for line in state["dirty_files"]] + [""]
    for s in plan["steps"]:
        out += [f"## [{s['id']}] {s['title']}", f"- why: {s['reason']}", f"- deps: {', '.join(s['deps']) or '-'}",
                f"- files: {', '.join(s['files']) or '-'}", f"- kind: {s.get('kind', 'code')}", f"- acceptance: `{s['acceptance'] or 'none'}`", ""]
    if state["status"] == "awaiting_approval":
        if state.get("review_hash"):
            out.append(f"Approve: flow-task approve {pid} --hash {state['review_hash']} --confirm")
        else:
            out.append(f"Approve: flow-task approve {pid}   (edit plans/{pid}/plan.json first if you want changes)")
    return "\n".join(out)


def load(pid):
    d = plans_dir() / pid
    if not (d / "state.json").is_file():
        raise PlanError(f"no such plan {pid}")
    proposal = json.loads((d / "plan.json").read_text(encoding="utf-8"))
    state = json.loads((d / "state.json").read_text(encoding="utf-8"))
    if (engine.ROOT / "intake.sqlite3").exists() or state.get("task_id") or proposal.get("task_id"):
        with intake.transaction(engine.ROOT) as db:
            row = db.execute("SELECT namespace, task_id, revision, review_hash FROM plan_version WHERE plan_id=?",
                             (pid,)).fetchone()
            if row:
                namespace, tid, revision, digest = row
                if namespace != engine.user():
                    raise PlanError(f"no such plan {pid}")
                state.update(task_id=tid, revision=revision, review_hash=digest)
                head = intake.plan_head(db, namespace, tid)
                if head is None or head[0] != pid:  # F5: no head row (lost flag) must not crash load()
                    state["status"] = "superseded"
                    state["superseded_by_head"] = True
            elif state.get("task_id") or proposal.get("task_id"):
                raise PlanError(f"plan {pid} was not published")
    return d, proposal, state


# Plan status transitions the code makes (read from every state write). Shadow check only: a move not listed is logged as an
# "invariant" line and the write still goes ahead. superseded is also reached from any status (load-time head check, auto-revise).
_ALLOWED = {
    "awaiting_approval": {"approved", "rejected", "superseded", "expired"},  # approve, reject, auto-revise, expire
    "approved": {"running", "awaiting_approval", "failed", "cancelled"},  # run, plan.json edited after approval, runner could not start, cancel, recover give-up
    "running": {"done", "partial", "failed", "cancelled", "awaiting_approval"},  # run end, cancel, recover give-up, approved patch no longer matches on a resumed run (_await_manual)
    "failed": {"approved"},  # retry
    "partial": {"approved"},  # retry
    "done": {"approved", "awaiting_approval"},  # reopen only: run() refuses a finished plan before any write, so nothing moves done -> failed
    "superseded": {"approved", "awaiting_approval"},  # reopen: awaiting_approval when no approval is on record
    "expired": {"approved", "awaiting_approval"},  # reopen, same rule
}


def _check_transition(path, st):
    """Log (never block) a status change from the state already on disk that _ALLOWED does not list."""
    try:
        prev = json.loads(Path(path).read_text(encoding="utf-8")).get("status")
    except (OSError, ValueError):
        return  # no earlier state (create) or unreadable: nothing to compare
    to = st.get("status")
    if not prev or not to or prev == to or to == "superseded" or to in _ALLOWED.get(prev, ()):
        return
    engine.log(json.dumps({"ts": engine.now(), "event": "invariant", "kind": "transition", "plan": Path(path).parent.name, "from": prev, "to": to}))


def _mirror(pid, **kv):
    try:
        r = engine.redis()
        r.call("HSET", f"plan:{pid}", *[x for k, v in kv.items() for x in (k, v)])
        r.call("EXPIRE", f"plan:{pid}", engine.TTL)
    except Exception:
        pass  # state.json is the truth; Redis is only for dashboards


def _sum_tokens(calls):
    """Per-counter total of the ledger rows. state["tokens"] starts from the planning calls (map, planner) so it agrees with state["calls"]."""
    t = {}
    for c in calls:
        for k, v in c.items():
            if isinstance(v, (int, float)):
                t[k] = t.get(k, 0) + v
    return t


def _draft_context(task_id):
    with intake.transaction(engine.ROOT) as db:
        key = (engine.user(), task_id)
        row = db.execute("SELECT payload, pending FROM task WHERE namespace=? AND id=?", key).fetchone()
        if row:
            payload = json.loads(row[0])
        else:
            history = db.execute("SELECT fields FROM task_status WHERE namespace=? AND id=?", key).fetchone()
            if not history:
                raise PlanError(f"no stored task {task_id} in this namespace")
            payload = json.loads(history[0])
        if (row and row[1]) or (engine.INCOMING / f"{task_id}.txt").exists():
            raise PlanError("wait for the queued task to finish before drafting its implementation plan")
        head = intake.plan_head(db, *key)
    if head and load(head[0])[2]["status"] != "awaiting_approval":
        raise PlanError("only a plan awaiting approval can be replaced")
    return payload, head


def _publish_version(task_id, pid, digest, previous, auto_revision=False):
    """Make `pid` the task's head in place of `previous`. An auto-revision writes its ledger row in the same transaction."""
    try:
        with intake.transaction(engine.ROOT) as db:
            key = (engine.user(), task_id)
            worker = db.execute("SELECT fields FROM task_status WHERE namespace=? AND id=?", key).fetchone()
            if worker and json.loads(worker[0]).get("status") == "running":
                raise PlanError("wait for the task worker to finish before publishing a plan")
            if intake.plan_head(db, *key) != previous:
                raise PlanError("plan head changed while drafting; review the latest version")
            if previous:
                # Approval holds this same lock through the write to state.json.
                folder = plans_dir() / previous[0]
                lock = engine.try_lock(folder / "run.lock")
                if lock is None:
                    raise PlanError("the previous plan is being approved or run")
                with lock:
                    if json.loads((folder / "state.json").read_text(encoding="utf-8"))["status"] != "awaiting_approval":
                        raise PlanError("only a plan awaiting approval can be replaced")
            # Not previous + 1: after a reopen the head can be an older revision than the newest one.
            revision = db.execute("SELECT COALESCE(MAX(revision), 0) + 1 FROM plan_version WHERE namespace=? AND task_id=?", key).fetchone()[0]
            db.execute("INSERT INTO plan_version VALUES (?, ?, ?, ?, ?, 1)", (*key, revision, pid, digest))
            if auto_revision:  # no actor: the engine did it
                intake.record_approval(db, key[0], "plan_auto_revise", task_id, plan_id=pid, reason=f"replaces {previous[0]}")
            db.execute("UPDATE plan_version SET head=0 WHERE namespace=? AND task_id=? AND plan_id<>?",
                       (*key, pid))
    except sqlite3.IntegrityError:
        # Two drafts raced for the same (task, revision): the loser is superseded, not a crash.
        raise PlanError("plan head changed while drafting; review the latest version")


def create(goal, parent_model=None, brief=None, *, candidate=None, task_id=None, auto_revision=False):
    """Ask the planner agent for a plan, validate it, store it awaiting approval. Returns the plan id.
    `brief` = what the interview step (flow_engine/interview.py) cleared with the user; it must be complete and confirmed."""
    if candidate is not None and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", candidate):
        raise PlanError("--candidate needs a full commit SHA")
    if brief is not None:
        bad = interview.brief_problems(brief)
        if bad:
            raise PlanError("; ".join(bad))
        brief = interview.clean(brief)
    payload, previous = _draft_context(task_id) if task_id else ({}, None)
    start = payload.get("workdir") or repo()  # the caller's folder: the planner and map agents read from here
    if previous:
        start = load(previous[0])[1]["repo"]
    wd = toplevel(start)  # plan.json repo is the work-tree root: worktrees, branches and _own_repo all need it (a subdir would be refused)
    if not wd:
        raise PlanError(f"{no_work_tree(start)}: a plan needs a checkout; run inside it or set FLOW_WORKDIR")
    if parent_model is None:
        parent_model = payload.get("parent_model")
    git(wd, "rev-parse", "--git-dir")
    if git(wd, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode:
        raise PlanError("repo has no commits: make an initial commit first")
    dirty = git(wd, "status", "--porcelain", check=False).stdout.splitlines()  # plans start from the commit, so uncommitted work is left out: say so
    pid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    d = plans_dir() / pid
    d.mkdir(parents=True)
    chain = agents.chain_from_env(None, parent_model, "general")
    ctx = (interview.text(brief) if brief else "") + bridge.recall(goal)
    trace, cost, calls, unknown = [], 0.0, [], 0
    token_limit = _token_budget()

    def planning_budget_exhausted(pending):
        return bool(token_limit and billable(_sum_tokens(calls)) + billable(pending) >= token_limit)

    code_chain = agents.chain_from_env(None, parent_model, "code")
    if os.environ.get("FLOW_MAP", "1") == "1" and code_chain[:1] != chain[:1]:  # the hands search the repo, the head plans from their quoted facts
        res, c, tok = agents.call(code_chain, method.map_prompt(goal), agents.Opts(start, agents.READ_TOOLS, float(os.environ.get("FLOW_MAP_USD", "0.10")), int(os.environ.get("FLOW_CALL_TIMEOUT", "300")), budget_exhausted=planning_budget_exhausted, role="code", tag=pid), trace)
        cost += c
        unknown += res.unknown_cost
        calls.append({"role": "map", "backend": res.backend, **_unknown_row(res.unknown_cost), **tok})
        if not res.ok:  # Gemini must get its hands from GPT-OSS: no GPT-OSS, no plan
            raise PlanError(f"GPT-OSS map call failed: {redact(res.error)[:300]}")
        try:
            ctx += method.scout_text(method.parse_scout(extract_json(res.text), start).get("facts"), 5000).replace("read the merged result", "searched the repository for this goal")
        except PlanError:
            pass  # unusable reply: the planner explores by itself
    base = PLAN_PROMPT.format(max=os.environ.get("FLOW_MAX_STEPS", "8"), shape=method.SHAPE, rules=method.RULES, ctx=ctx, goal=goal)
    plan = None
    why = ""
    for _ in range(max(1, int(os.environ.get("FLOW_PLAN_ROUNDS", "4")))):  # repair rounds when the reply is not a valid plan (weaker models need more than one)
        prompt = base + (f"\n\nYour previous reply was rejected ({why}). Reply with ONLY the corrected JSON object." if why else "")
        res, c, tok = agents.call(chain, prompt, agents.Opts(start, agents.READ_TOOLS, float(os.environ.get("FLOW_PLAN_USD", "0.30")), int(os.environ.get("FLOW_CALL_TIMEOUT", "300")), budget_exhausted=planning_budget_exhausted, role="general", tag=pid), trace)
        cost += c
        unknown += res.unknown_cost
        calls.append({"role": "planner", "backend": res.backend, **_unknown_row(res.unknown_cost), **tok})
        if not res.ok:
            raise PlanError(f"planner failed: {res.error}")
        try:
            cand = validate(extract_json(res.text))
            bad = method.problems(cand.get("analysis"), lambda f: git(wd, "cat-file", "-t", f"HEAD:{f}", check=False).stdout.strip() == "blob")  # research must cite files that exist (a directory is not one)
            if bad:
                raise PlanError("; ".join(bad))
            plan = cand
            break
        except PlanError as e:
            why = str(e)
    if plan is None:
        raise PlanError(f"planner did not produce a valid plan: {why}")
    plan = {"goal": goal, "repo": wd, "base": git(wd, "rev-parse", "HEAD").stdout.strip(), **({"brief": brief} if brief else {}), "analysis": method.clean(plan["analysis"]), "steps": plan["steps"]}  # repo is fixed here: approving from another cwd must not retarget it
    if task_id:
        plan.update(task_id=task_id, id=pid)
    if candidate is not None:
        plan["candidate"] = candidate
    if dirty:
        plan["dirty_files"] = dirty[:20]
    state = {"id": pid, "status": "awaiting_approval", "goal": goal, "created": engine.now(), "parent_model": parent_model or os.environ.get("FLOW_PARENT_MODEL", ""),
             "plan_cost_usd": round(cost + (brief or {}).get("cost_usd", 0), 6), "cost_unknown_calls": unknown, "plan_trace": trace, "calls": calls, "tokens": _sum_tokens(calls), "steps": {s["id"]: {"status": "pending"} for s in plan["steps"]}}
    if dirty:
        state["dirty_files"] = dirty[:20]
    for e in trace:  # an agent error can echo an API key
        e["error"] = redact(e.get("error", ""))
    _atomic(d / "plan.json", json.dumps(plan, indent=2, ensure_ascii=False))
    claims.write_analysis(d, plan.get("analysis"))  # the claims check compares the report with this file
    state["analysis_sha"] = claims.file_sha(d / "analysis.md")  # a later edit of analysis.md is caught by check_analysis
    if task_id:
        state.update(task_id=task_id, revision=previous[1] + 1 if previous else 1, review_hash=_hash(plan))
    _check_transition(d / "state.json", state)
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    (d / "plan.md").write_text(render_md(pid, plan, state), encoding="utf-8")
    if task_id:
        _publish_version(task_id, pid, state["review_hash"], previous, auto_revision)
    _mirror(pid, status="awaiting_approval", goal=goal[:200])
    return pid


def show(pid, limit=2800):
    d, plan, state = load(pid)
    md = render_md(pid, plan, state)
    return md if len(md.encode()) <= limit else md.encode()[:limit].decode(errors="ignore") + f"\n... (full: {d / 'plan.md'})"


def spawn(pid):
    d = plans_dir() / pid
    kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000008 | 0x00000200}
    try:
        with open(d / "run.log", "ab") as log:
            subprocess.Popen([sys.executable, "-m", "flow_engine", "run", pid], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             cwd=str(engine.ROOT), env={**os.environ, "FLOW_HOME": str(engine.ROOT),
                             "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).resolve().parent.parent), os.environ.get("PYTHONPATH")]))}, **kw)
    except OSError as e:  # the plan stays approved: recover() or the command below starts it
        raise PlanError(f"plan {pid} is approved, but its runner could not start ({e}). Start it with: flow-task run {pid}") from e


def _hash(plan, dirty=()):
    """Approval hash. Dirty files that were accepted at approve are part of it: the approval covers what the user saw."""
    payload = {"plan": plan, "dirty": list(dirty)} if dirty else plan  # no dirty list: same hash as before this check existed
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def overlaps(pid, plan):
    """Other approved or running plans on the same repo that list any of this plan's files. Only a warning: both still run,
    and the conflict shows up when the branches are merged."""
    mine = {Path(f).as_posix() for s in plan["steps"] for f in s["files"]}
    out = []
    for pf in sorted(plans_dir().glob("*/plan.json")):
        other = pf.parent.name
        if other == pid:
            continue
        try:
            op = json.loads(pf.read_text(encoding="utf-8"))
            ost = json.loads((pf.parent / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # a half-written or foreign folder is not a plan we can compare with
        if op.get("repo") != plan.get("repo") or ost.get("status") not in ("approved", "running"):
            continue
        shared = sorted(mine & {Path(f).as_posix() for s in op.get("steps", []) for f in s.get("files", [])})
        if shared:
            out.append({"plan": other, "files": shared})
    return out


def _own(d):
    """The plan's run.lock, or PlanError. Every status decision re-reads state.json after taking it, so none can overwrite another."""
    lock = engine.try_lock(d / "run.lock")
    if lock is None:
        raise PlanError("plan has an active runner or approval")
    return lock


def approve(pid, wait_for=False, allow_dirty=False, candidate=None, *, review_hash=None):
    """Freeze the (possibly hand-edited) plan by hash and start the runner in the background.
    Uncommitted files in the repo are not seen by the steps (they run from the commit), so approve refuses them unless `allow_dirty`;
    with it, the list is recorded in state and part of plan_hash."""
    human.require("approve")
    d, _, _ = load(pid)
    with _own(d):
        if not _freeze_approval(pid, allow_dirty, candidate, review_hash):
            return "awaiting_approval"
    if wait_for:
        return run(pid)
    spawn(pid)
    return "started"


def _record_decision(db, kind, pid, state, digest):
    """One ledger row for an owner's decision on a plan. Committed before state.json changes: if the ledger cannot be
    written, the plan keeps its old status and nothing runs."""
    intake.record_approval(db, engine.user(), kind, state.get("task_id"), plan_id=pid, reason=f"plan hash: {digest}", actor=engine.user())


_APPROVAL_KEYS = ("plan_hash", "approved_patch", "dirty_approved")  # what an approval froze; dropped when the plan needs a new one


def _approval_hash(plan, state, dirty=()):
    payload = {"plan": plan, "patch": state["approved_patch"]} if state.get("approved_patch") else plan
    return _hash(payload, dirty)


def _freeze_approval(pid, allow_dirty, candidate, review_hash):
    d, plan, state = load(pid)
    if state["status"] not in ("awaiting_approval",):
        raise PlanError(f"plan is {state['status']}, not awaiting approval")
    if state.get("review_hash"):
        if review_hash != state["review_hash"] or review_hash != _hash(plan):
            raise PlanError("approval requires the review hash of the current plan")
        if candidate is not None and candidate != plan.get("candidate"):
            raise PlanError("candidate differs from the reviewed plan")
    elif review_hash is not None and review_hash != _hash(plan):
        raise PlanError("incorrect review hash")
    validate(plan)
    if candidate is None:
        candidate = plan.get("candidate")
    dirty = git(plan["repo"], "status", "--porcelain", check=False).stdout.splitlines()[:20]
    if dirty and candidate is not None:
        return False
    if dirty and not allow_dirty:
        raise PlanError("repo has uncommitted changes the steps will not see (they run from the commit): " + ", ".join(dirty)
                        + ". Commit them, or approve with --allow-dirty to run from the commit anyway")
    if candidate is not None:
        evidence = patch_approval.inspect(plan, candidate)
        if evidence is None:
            return False
        state["approved_patch"] = evidence
    state.update(status="approved", approved=engine.now(), plan_hash=_approval_hash(plan, state, dirty), overlap=overlaps(pid, plan))
    if dirty:
        state["dirty_approved"] = dirty
    state["steps"] = {s["id"]: state["steps"].get(s["id"], {"status": "pending"}) for s in plan["steps"]}
    with intake.transaction(engine.ROOT) as db:
        _record_decision(db, "plan_approve", pid, state, state["plan_hash"])
    _check_transition(d / "state.json", state)
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="approved")
    return True


def retry(pid):
    """Re-run a failed/partial plan: steps already merged stay, every other step starts again in a fresh worktree."""
    human.require("retry")
    d, _, _ = load(pid)
    with _own(d):
        d, plan, state = load(pid)
        if state["status"] not in ("failed", "partial"):
            raise PlanError(f"plan is {state['status']}; only a failed or partial plan can be retried")
        for ev in state["steps"].values():
            if ev["status"] != "done":
                old = {k: ev[k] for k in ("status", "error") if ev.get(k)}
                ev.clear()
                ev.update(status="pending", previous=old)
        for k in ("integration", "error", "finished"):
            state.pop(k, None)
        state.update(status="approved", retries=state.get("retries", 0) + 1, resumes=0)
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="approved")
    spawn(pid)


def reject(pid):
    d, _, _ = load(pid)
    with _own(d):
        d, plan, state = load(pid)
        if state["status"] != "awaiting_approval":
            raise PlanError(f"plan is {state['status']}; only a plan awaiting approval can be rejected")
        state["status"] = "rejected"
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2))
    _mirror(pid, status="rejected")
    auditlog.audit("plan.reject", pid, result="rejected")


def cancel(pid):
    """Cancel a running plan (SRS §3.2): kill its agent process groups, mark it cancelled, keep the results on flow/<pid>.
    The user's checkout (plan["repo"]) is never touched: no add, commit or reset there. The PR close
    is best-effort (see _cancel_remote)."""
    d, plan, state = load(pid)
    if state["status"] not in ("running", "approved"):
        raise PlanError(f"plan is {state['status']}; only a running or approved plan can be cancelled")
    lock = engine.try_lock(d / "run.lock")
    if lock is None:
        raise PlanError("plan has an active runner; cancel it with the runner stopped (flow-task recover kills orphans)")
    with lock:
        d, plan, state = load(pid)  # again, under the lock: the runner may have finished since the first read
        if state["status"] not in ("running", "approved"):
            raise PlanError(f"plan is {state['status']}; only a running or approved plan can be cancelled")
        _kill_orphans(d, state)
        state.update(status="cancelled", cancelled=engine.now(), error="cancelled by user", finished=engine.now())
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="cancelled")
    auditlog.audit("plan.cancel", pid, result="cancelled")
    _cancel_remote(plan, state, pid)


def _cancel_remote(plan, state, pid):
    """Remote side of cancel. The user's checkout (plan["repo"]) is never touched: no git call runs there,
    so a user's staged, dirty or committed work survives. Results stay on flow/<pid>. The PR is
    force-closed with gh when the PR number is in state.json "pr" (F8: written by the PR-opening path;
    absent today, so the close is a no-op). Best-effort: a failure is recorded in the audit log, never raised."""
    repo = plan.get("repo") or ""
    if not repo:
        return
    try:
        gh = shutil.which("gh")
        pr = state.get("pr") or plan.get("pr") or ""
        if gh and pr:
            subprocess.run([gh, "pr", "close", str(pr), "--repo", repo],
                           capture_output=True, text=True, timeout=60, check=False)
        auditlog.audit("plan.cancel_remote", pid, result=f"pr={pr}")
    except (PlanError, OSError, subprocess.SubprocessError) as e:
        auditlog.audit("plan.cancel_remote_failed", pid, result=str(e)[:200])


def _make_head(db, task_id, pid):
    """Move the task's head to `pid`, unless the current head is being approved or run.
    The caller's write transaction makes any later approve or run of the old head wait, then see it as superseded."""
    head = intake.plan_head(db, engine.user(), task_id)
    if head and head[0] != pid and (plans_dir() / head[0]).is_dir():
        lock = engine.try_lock(plans_dir() / head[0] / "run.lock")
        if lock is None:
            raise PlanError(f"plan {head[0]}, the current version, is being approved or run")
        lock.close()
    intake.set_head(db, engine.user(), task_id, pid)


def reopen(pid):
    """Reopen a done plan (SRS §3.2): back to approved, the runner re-runs integration and SHIP on the kept flow/<pid> branch.
    SRS v3.0: an auto-revised (superseded) or expired awaiting plan can also be reopened — the owner's
    "open the old plan" choice; its review hash is kept, so the approve command is unchanged.
    Reopening is not an approval: a plan whose current content was never approved goes back to awaiting_approval
    and nothing runs. If such a plan already has step results, it is refused: approving it would keep those results
    for steps whose text may have changed. Returns the new status."""
    d, _, _ = load(pid)
    with _own(d):
        d, plan, state = load(pid)
        if state["status"] not in ("done", "superseded", "expired"):
            raise PlanError(f"plan is {state['status']}; only a done, superseded or expired plan can be reopened")
        approved = bool(state.get("plan_hash")) and state["plan_hash"] == _approval_hash(plan, state, state.get("dirty_approved", []))
        if not approved and (state["status"] == "done" or any(ev["status"] != "pending" for ev in state["steps"].values())):
            raise PlanError("the plan has results, but its current content does not match a recorded approval; draft a new plan")
        status = "approved" if approved else "awaiting_approval"
        state.update(status=status, reopened=engine.now(), resumes=0)
        for k in ("finished", "error", "superseded_by_head") + (() if approved else _APPROVAL_KEYS):
            state.pop(k, None)
        with intake.transaction(engine.ROOT) as db:
            if state.get("task_id"):  # the owner chose "open the old plan": it becomes the head again
                _make_head(db, state["task_id"], pid)
            _record_decision(db, "plan_reopen", pid, state, state.get("plan_hash") or _hash(plan))
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status=status)
    auditlog.audit("plan.reopen", pid, result=status)
    if approved:
        spawn(pid)
    return status


def auto_revise_awaiting(seconds=None, max_per_task=2):
    """SRS v3.0: an awaiting_approval plan nobody touches for `seconds` gets an auto-revised
    draft (owner decision 08/12: "after 5 mins is auto draft it and tell user that plan draft
    want open or create new"). The old plan becomes superseded because it is no longer the head
    (_publish_version moves the head under the old plan's run.lock, load() derives the status). Its
    state.json is not written here: the owner may have reopened it since. The owner then decides:
    reopen the old plan (keeps its hash) or approve the new head. A task whose auto-revision
    count reaches max_per_task is left for the owner instead of looping drafts forever."""
    seconds = float(os.environ.get("FLOW_PLAN_AUTO_REVISE_SECS", seconds if seconds is not None else 300))
    if seconds <= 0:
        return []
    out = []
    pd = plans_dir()
    if not pd.is_dir():
        return out
    for d in sorted(pd.iterdir()):
        sf = d / "state.json"
        if not sf.is_file():
            continue
        try:
            state = json.loads(sf.read_text(encoding="utf-8"))
            if state.get("task_id"):
                state = load(d.name)[2]
        except (OSError, ValueError, PlanError):
            continue
        if state.get("status") != "awaiting_approval" or state.get("reopened"):
            continue  # reopened: the owner already chose this version over a new draft
        age = time.time() - sf.stat().st_mtime
        if age < seconds:
            continue
        tid = state.get("task_id")
        if tid:
            with intake.transaction(engine.ROOT) as db:
                if _auto_revision_count(db, engine.user(), tid) >= max_per_task:
                    continue  # revision budget spent: leave it for the owner
            # F7: the revision is recorded only when the new version is published (_publish_version), and create()
            # runs OUTSIDE the count transaction: it opens its own SQLite connection; nesting it inside an
            # open BEGIN IMMEDIATE write-lock would deadlock (same process, second connection).
            try:
                old = state.get("id") or d.name
                new_pid = create(state.get("goal", ""), state.get("parent_model") or None, None, task_id=tid, auto_revision=True)
            except (PlanError, OSError, ValueError, sqlite3.Error) as e:
                auditlog.audit("plan.auto_revise_failed", d.name, result=str(e)[:200])
                continue
            _mirror(old, status="superseded")
            auditlog.audit("plan.auto_revise", old, result=f"revised to {new_pid}", detail=f"no approval for {age:.0f}s (FLOW_PLAN_AUTO_REVISE_SECS)")
            out.append((old, new_pid))
    return out


def _auto_revision_count(db, namespace, tid):
    return db.execute("SELECT COUNT(*) FROM approval WHERE namespace=? AND task_id=? AND kind='plan_auto_revise'",
                      (namespace, tid)).fetchone()[0]


def expire_stale_awaiting(days=None):
    """SRS §3.2/BR-7: an awaiting_approval plan nobody confirms for `days` becomes expired. Default FLOW_PLAN_EXPIRE_DAYS=14."""
    days = float(os.environ.get("FLOW_PLAN_EXPIRE_DAYS", days if days is not None else 14))
    if days <= 0:
        return []
    out = []
    pd = plans_dir()
    if not pd.is_dir():
        return out
    for d in sorted(pd.iterdir()):
        sf = d / "state.json"
        if not sf.is_file():
            continue
        try:
            state = json.loads(sf.read_text(encoding="utf-8"))
            if state.get("task_id"):
                state = load(d.name)[2]
        except (OSError, ValueError, PlanError):
            continue
        if state.get("status") != "awaiting_approval":
            continue
        if (time.time() - sf.stat().st_mtime) / 86400.0 < days:
            continue
        lock = engine.try_lock(d / "run.lock")
        if lock is None:
            continue  # being approved right now
        with lock:
            try:
                state = load(d.name)[2]  # again, under the lock: an approval or a reopen may have landed since the first read
                age = (time.time() - sf.stat().st_mtime) / 86400.0
            except (OSError, ValueError, PlanError):
                continue
            if state.get("status") != "awaiting_approval" or age < days:
                continue
            state.update(status="expired", error=f"awaiting approval for {age:.0f} days (FLOW_PLAN_EXPIRE_DAYS={days:g})", finished=engine.now())
            _check_transition(d / "state.json", state)
            _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
            _mirror(d.name, status="expired")
            auditlog.audit("plan.expire", d.name, result="expired")
            out.append(d.name)
    return out


CLEANABLE = ("done", "failed", "partial", "rejected")


def _clean_plan(d, plan_, result_branches):
    """Remove one finished plan's worktrees and branches. Returns one line per item actually removed."""
    pid, rp = d.name, plan_.get("repo")
    if not rp or not Path(rp).is_dir():
        return []
    out = []
    pinned = _pinned(d)

    def drop(args, what, timeout=GIT_TIMEOUT):
        try:
            if git(rp, *args, check=False, timeout=timeout).returncode == 0:
                out.append(f"{pid}: {what}")
        except PlanError as e:  # a timed-out remove is one line; the next item and the prune still run
            out.append(f"{pid}: {what} NOT removed ({e})")

    roots = wt_dirs(d, pinned)  # the pinned root, the legacy plans/<pid>/wt and the default: whichever holds this plan's worktrees
    names = set()
    for root in roots:
        for wt in sorted(root.iterdir()) if root.is_dir() else []:
            names.add(wt.name)  # step worktrees and the plan worktree (_plan); the branch flow/<pid> survives the worktree
            drop(["worktree", "remove", "--force", str(wt)], f"worktree wt/{wt.name}", LONG_GIT_TIMEOUT)
    step_ids = {s["id"] for s in plan_["steps"]} | (names - {"_plan"})
    for sid in sorted(step_ids):
        drop(["branch", "-D", f"flowstep/{pid}/{sid}"], f"branch flowstep/{pid}/{sid}")
    if result_branches:
        status = pinned.get("status", "")
        if status == "done":
            drop(["branch", "-D", f"flow/{pid}"], f"branch flow/{pid}")
        else:  # failed/partial: the merged steps live only on this branch and `retry` continues on it
            out.append(f"{pid}: kept branch flow/{pid} (plan is {status or 'unknown'}, not done)")
    for root in roots:
        try:
            root.rmdir()  # only when empty: the per-plan dir of wt_base() goes with its last worktree
        except OSError:
            pass
    return out


def clean(older_than_days=None, result_branches=False):
    """Remove finished plans' step worktrees and flowstep/* branches. Candidates: done, failed, partial or rejected plans
    that no runner holds; with older_than_days, only those finished at least that many days ago. flow/<pid> is kept unless
    result_branches. plan.json, state.json and report.md stay. Returns one line per removed worktree or branch."""
    cutoff = time.time() - older_than_days * 86400 if older_than_days is not None else None
    out, repos = [], set()
    for sf in sorted(plans_dir().glob("*/state.json")):
        d = sf.parent
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
            if st.get("status") not in CLEANABLE:
                continue  # approved, running and awaiting_approval plans are never touched
            if cutoff is not None and (not st.get("finished") or _epoch(st["finished"]) > cutoff):
                continue  # no finish time (e.g. rejected) cannot prove it is old enough
            plan_ = json.loads((d / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        lk = engine.try_lock(d / "run.lock")
        if not lk:
            continue  # a runner still holds the plan
        try:
            out += _clean_plan(d, plan_, result_branches)
            if plan_.get("repo"):
                repos.add(plan_["repo"])
        finally:
            lk.close()
    for rp in sorted(repos):
        if Path(rp).is_dir():
            try:
                git(rp, "worktree", "prune", check=False)
            except PlanError as e:
                out.append(f"{rp}: worktree prune NOT run ({e})")
    return out


def status(pid):
    d, plan, state = load(pid)
    hb = state.get("heartbeat")
    version = {k: state[k] for k in ("task_id", "revision", "review_hash") if k in state}
    return {"id": pid, **version, "status": state["status"], "steps": {k: v["status"] for k, v in state["steps"].items()},
            "cost_usd": round(state.get("cost_usd", 0) + state.get("plan_cost_usd", 0), 6),
            "tokens": _token_summary(state),
            "heartbeat_age_s": round(time.time() - hb) if hb and state["status"] == "running" else None,
            "report": str(d / "report.md") if (d / "report.md").is_file() else None}


class Ctx:
    def __init__(self, pid, d, plan, state):
        self.pid, self.d, self.plan, self.state = pid, d, plan, state
        self.repo, self.branch = plan.get("repo") or repo(), f"flow/{pid}"
        self.wt = wt_root(d, state, self.repo)
        state["wt_root"] = str(self.wt)  # pinned on first run: a resumed plan finds its worktrees where they are
        self.plan_wt = self.wt / "_plan"
        self.slock, self.glock, self.mlock = threading.Lock(), threading.Lock(), threading.Lock()
        self.chain = agents.chain_from_env(None, state.get("parent_model"), "general")  # planner-side work: non-code steps, review, SHIP
        self.code_chain = agents.chain_from_env(None, state.get("parent_model"), "code")
        self.explorer_chain = agents.chain_from_env(None, state.get("parent_model"), "explorer")  # scout: the hands read the repo for the head
        self.budget = float(os.environ.get("FLOW_PLAN_MAX_USD", "3.0"))
        self.step_usd = float(os.environ.get("FLOW_STEP_USD", "0.40"))  # per-step estimate: what a launch reserves from the budget
        self.reserved = {}  # sid -> USD still reserved for that running step (spent is taken off it as the step pays)
        self.token_budget = _token_budget()  # 0 = off

    def save(self):
        for _ in range(5):
            try:  # steps mutate their dicts while the heartbeat thread serialises: retry the rare race
                with self.slock:
                    _check_transition(self.d / "state.json", self.state)
                    _atomic(self.d / "state.json", json.dumps(redact_obj(self.state), indent=2, ensure_ascii=False))
                return
            except RuntimeError:
                time.sleep(0.05)

    def add_cost(self, cost, tokens, sid=None, role="", backend="", unknown=0):
        """role + backend put the call in state["calls"]: who spent which tokens on which model.
        unknown = attempts whose USD cost was unknown: their row gets cost_usd None and the plan counts them (cost is a lower bound)."""
        with self.slock:
            if role:
                self.state.setdefault("calls", []).append({"role": role, "backend": backend, **_unknown_row(unknown), **tokens})
            if unknown:
                self.state["cost_unknown_calls"] = self.state.get("cost_unknown_calls", 0) + unknown
            self.state["cost_usd"] = self.state.get("cost_usd", 0) + cost
            if sid in self.reserved:
                self.reserved[sid] = max(0.0, self.reserved[sid] - cost)
            t = self.state.setdefault("tokens", {})
            for k, v in tokens.items():
                t[k] = t.get(k, 0) + v

    def cap(self, sid):
        """USD this running step may still spend."""
        with self.slock:
            return self.reserved.get(sid, 0.0)

    def free(self):
        """USD neither spent nor reserved by a running step. Caller holds slock."""
        return self.budget - self.spent - sum(self.reserved.values())

    def _left(self):
        """Billable tokens the plan may still spend; None when no token budget is set. Caller holds slock."""
        if not self.token_budget:
            return None
        return self.token_budget - billable(self.state.get("tokens", {}))

    def tokens_left(self):
        with self.slock:
            return self._left()

    def budget_exhausted(self, pending):
        left = self.tokens_left()
        return left is not None and billable(pending) >= left

    def token_cap(self, parts=1):
        """The per-call token cap for a prompt-only call: what is left, split over the calls that run in parallel. 0 = no token budget.
        Never below 1 (a spent budget), so run_api refuses the call before any request."""
        left = self.tokens_left()
        return 0 if left is None else max(1, left // parts)

    @property
    def spent(self):
        return self.state.get("cost_usd", 0)


_new_group, _kill_group = agents.new_group, agents.kill_group


def _tail(f):
    """Last ACCEPT_TAIL_BYTES of an output file; a huge output is never read into memory whole."""
    f.seek(0, os.SEEK_END)
    f.seek(max(0, f.tell() - ACCEPT_TAIL_BYTES))
    return f.read().decode("utf-8", errors="replace")


def accept(step, wt):
    cmd = step["acceptance"]
    if not cmd:
        return {"cmd": "", "ok": True, "skipped": True}
    # output goes to files, not pipes: a grandchild that outlives the kill cannot keep us waiting on an open pipe
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        env = no_secret_env()  # the planner wrote this command: it gets no API keys
        backend = sandbox.available() if os.environ.get("FLOW_GATE_SANDBOX") != "0" else None
        bash = backend == "kiri" or (os.name != "nt" and shutil.which("bash"))
        argv = ["bash", "-o", "pipefail", "-c", cmd] if bash else cmd
        if bash and backend is not None:
            argv = sandbox.wrap(argv, wt, claude=False)  # agent code runs read-only outside the worktree, without claude's credentials
        timeout = int(os.environ.get("FLOW_ACCEPT_TIMEOUT", "300"))
        with agents.slot():
            p = subprocess.Popen(argv, shell=not bash, cwd=wt, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env, **_new_group())
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                return {"cmd": cmd, "ok": False, "rc": None, "tail": f"timeout after {timeout} s", "timeout": True}
        raw_o, raw_e = _tail(out), _tail(err)
        seen = redact((raw_o + raw_e).strip())[-500:]  # what the stuck check compares; "tail" is what the agent reads
        o, e = redact(raw_o.strip()), redact(raw_e.strip())
        e = e[-max(300, 599 - len(o)):]  # noisy stderr must not push stdout out of the 600
        tail = "\n".join(x for x in (o[-(599 - len(e)):] if e else o[-600:], e) if x)
    return {"cmd": cmd, "ok": p.returncode == 0, "rc": p.returncode, "tail": tail, "seen": seen}


def _gate_details(g):
    """What the failed gates found (security, code_verify and blast_radius name file:line and rule), so a retry knows what to fix."""
    bits = gate.failures(g)
    return f"\nFindings: {bits}" if bits else ""


def _gate_line(g):
    return " ".join(f"{n}:{'skipped' if x.get('skipped') else ('ok' if x['ok'] else 'FAIL')}" for n, x in g["gates"].items())


def _merge_debris(wt):
    """What a killed merge leaves: index.lock in this worktree's git dir and top-level .merge_file_* temp files. Both make the abort fail."""
    try:
        p = git(wt, "rev-parse", "--git-path", "index.lock", check=False).stdout.strip()
        lock = os.path.join(wt, p) if p else ""
        if lock and os.path.isfile(lock) and not os.path.islink(lock):
            os.unlink(lock)
    except (PlanError, OSError):
        pass
    try:
        with os.scandir(wt) as it:
            names = [e.name for e in it if e.name.startswith(".merge_file_") and e.is_file(follow_symlinks=False)]
    except OSError:
        return
    checkable = []
    for n in names:  # git() decodes listings with errors=replace, so a name that is not valid UTF-8 can never match: keep it
        try:
            n.encode("utf-8")
        except UnicodeEncodeError:
            continue
        checkable.append(n)
    if not checkable:
        return
    try:  # a tracked file of that name is part of the repo, not debris: never unlink it. No index, or a listing fails: cannot tell, keep all
        index = git(wt, "rev-parse", "--git-path", "index").stdout.strip()
        if not index or not os.path.isfile(os.path.join(wt, index)):
            return
        tracked = set(git(wt, "ls-files", "-z", "--", *(f":(literal){n}" for n in checkable)).stdout.split("\0"))
        # HEAD too: a `git rm --cached` name is out of the index but still in the repo. Top-level only, debris lives there.
        tracked |= set(git(wt, "ls-tree", "-z", "--name-only", "HEAD").stdout.split("\0"))
    except PlanError:
        return
    for n in checkable:
        if n not in tracked:
            try:
                os.unlink(os.path.join(wt, n))
            except OSError:
                pass


def _merge_reset(wt):
    """After a timeout, reset the plan worktree to HEAD. A killed pre-merge-commit hook leaves files staged with no MERGE_HEAD, so
    merge --abort does nothing and the next merge fails on "local changes would be overwritten". reset --hard clears the index, the
    tracked files and the merge state; the step's staged-added files leave the worktree too. Merges, the integrate() acceptance and the
    agy/opencode passes can all write this worktree, so reset --hard may discard uncommitted tracked edits: the status is logged first
    (merge_reset, field discarded). A failure is logged."""
    try:  # bounded and never raises: the log is best effort, the reset still runs. Untracked entries are kept by reset --hard, so they are logged apart.
        st = git(wt, "status", "--porcelain", check=False)
        if st.returncode:
            discarded = kept = "(status unavailable)"
        else:
            lines = st.stdout.splitlines()
            discarded = "\n".join(ln for ln in lines if not ln.startswith("?? "))[:2000]
            kept = "\n".join(ln for ln in lines if ln.startswith("?? "))[:2000]
    except PlanError:
        discarded = kept = "(status unavailable)"
    try:
        git(wt, "reset", "--hard", "-q", "HEAD", timeout=LONG_GIT_TIMEOUT)
        engine.log(json.dumps({"ts": engine.now(), "event": "merge_reset", "wt": str(wt)[:200], "discarded": discarded, "kept_untracked": kept}))
    except PlanError as e:
        engine.log(json.dumps({"ts": engine.now(), "event": "merge_reset_failed", "wt": str(wt)[:200], "error": str(e)[:200]}))


def _merge_abort(wt, timed_out=False):
    """Abort a failed merge. Only after a timeout is the debris removed first: the killed writer is gone and we hold mlock.
    A normal failure may have another writer holding index.lock, so its lock is never touched. An abort failure is logged.
    After a timeout the worktree is then reset to HEAD whatever the abort said (see _merge_reset)."""
    if timed_out:
        _merge_debris(wt)
    try:
        r = git(wt, "merge", "--abort", check=False, timeout=LONG_GIT_TIMEOUT)
        err = (r.stderr or r.stdout).strip()[:200] if r.returncode else ""
    except PlanError as e:
        err = str(e)[:200]
    if err and "no merge to abort" not in err:
        engine.log(json.dumps({"ts": engine.now(), "event": "merge_abort_failed", "wt": str(wt)[:200], "error": err}))
    if timed_out:
        _merge_reset(wt)


def _merge_step(wt, sid, title, br):
    """Merge step branch br into the plan worktree. A timeout or git error counts as a failed merge (returncode 1), and it is aborted."""
    timed_out = False
    try:
        m = git(wt, *IDENT, "merge", "--no-ff", "-q", "-m", f"merge step {sid}: {title}", br, check=False, timeout=LONG_GIT_TIMEOUT)
    except PlanError as e:
        timed_out = isinstance(e, GitTimeout)
        m = subprocess.CompletedProcess([], 1, "", str(e))
    if m.returncode:
        _merge_abort(wt, timed_out)
    return m


def _cleanup(ctx, sid):
    wt = ctx.wt / sid
    git(ctx.repo, "worktree", "remove", "--force", str(wt), check=False, timeout=LONG_GIT_TIMEOUT)
    git(ctx.repo, "branch", "-D", f"flowstep/{ctx.pid}/{sid}", check=False)


def _junk(p):
    parts = Path(p).parts
    return "__pycache__" in parts or ".pytest_cache" in parts or p.endswith(".pyc")


def _touched(wt):
    """Files this attempt changed in the step worktree so far: tracked changes and new files, build junk left out."""
    names = git(wt, "diff", "--name-only", "HEAD", check=False).stdout.splitlines() + git(wt, "ls-files", "-o", "--exclude-standard", check=False).stdout.splitlines()
    return sorted({n for n in names if n and not _junk(n)})[:20]


def _drift(step, paths):
    """Committed files the plan did not list. A test file for a listed file (tests/test_<stem>.py) is expected; junk never counts."""
    declared = step["files"]
    if not declared:
        return []
    ok_tests = {f"test_{Path(f).stem}.py" for f in declared}
    return sorted(p for p in paths if p not in declared and not _junk(p) and not (p.startswith("tests/") and Path(p).name in ok_tests))


def _reflection(text):
    """The 'REFLECTION: ...' line an agent opened its reply with, redacted and cut to 300 chars, or ''."""
    m = re.search(r"^[ \t]*REFLECTION:.*$", text or "", re.MULTILINE)
    return redact(m.group(0).strip())[:300] if m else ""


def _claim(text):
    """The PASS/FAIL the agent claimed in its last 'CLAIM:' line, or None when it claimed nothing."""
    found = re.findall(r"^[ \t]*CLAIM:[ \t]*(PASS|FAIL)[ \t]*$", text or "", re.MULTILINE)
    return found[-1] if found else None


def _fail_hash(g, acc):
    """Identity of a failure: gate marks, the first findings and the end of the acceptance output, digits stripped, so a line number or a timestamp moving
    does not make a new failure. Not the retry text: that says more, and what it adds changes from run to run."""
    bits = [f"{n}: {'; '.join(x['findings'][:5])}" for n, x in g["gates"].items() if not x["ok"] and x.get("findings")]
    found = ("\nFindings: " + " | ".join(bits))[:900] if bits else ""
    text = f"Gates: {_gate_line(g)}{found}\nAcceptance `{acc['cmd']}` rc={acc.get('rc')}:\n{acc.get('seen', acc.get('tail', ''))[-500:]}"
    return hashlib.sha256(re.sub(r"\d+", "", text).encode()).hexdigest()[:12]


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


def _track_group(ctx, ev, pgid, started):
    """Record an agent's process group in state.json, so a runner killed mid-call leaves a trail that recover() can follow."""
    started.append(pgid)
    with ctx.slock:
        ev.setdefault("agent_pgids", []).append(pgid)
    ctx.save()


def max_rescues():
    """How many merge-conflict re-runs a step may take. FLOW_MAX_RESCUES, default 1 (one rescue; a second conflict fails). 0 = fail on first conflict."""
    return max(0, int(os.environ.get("FLOW_MAX_RESCUES", "1")))


def decide_rescue(ctx, sid, ev, rescues_used):
    """A merge conflict just happened with `rescues_used` re-run(s) already spent.
    True = retry the step now, False = fail it (budget exhausted). Appends a rescue note and saves state either way."""
    limit = max_rescues()
    if rescues_used >= limit:
        ev.setdefault("rescues", []).append("merge conflict again after re-running on the updated tree")
        ev.update(status="failed", error=f"merge conflict still after {rescues_used} re-run(s) (FLOW_MAX_RESCUES={limit})")
        ctx.save()
        return False
    ev.setdefault("rescues", []).append(f"merge conflict with an earlier step ({rescues_used + 1}/{limit} rescue)")
    return True


def _handoff_text(ev):
    """What a dependent step is told about a finished step: its verified handoff (citations not found are tagged), else the old summary cut."""
    h = ev.get("handoff")
    return claims.render_handoff(h) if h else ev.get("summary", "")[:500]


def _handoff_facts(wt, acc, reflection, claimed):
    """What a dependent step is told about a finished step, built from facts: the files it changed, the acceptance result, and the agent's own
    REFLECTION and CLAIM lines (its narration is not passed on). Citations in the reflection are verified by claims.build_handoff, not here."""
    files = _touched(str(wt))
    lines = [f"Changed files: {', '.join(files) or 'none'}."]
    if acc is None:
        lines.append("Acceptance: not run.")
    elif not acc.get("cmd"):
        lines.append("Acceptance: none.")
    else:
        lines.append(f"Acceptance `{acc['cmd'][:200]}`: {'PASS' if acc['ok'] else 'FAIL'}.")
    if reflection:
        lines.append("Agent's words (its REFLECTION; citations checked, the rest not):")
        lines.append(reflection)
    if claimed:
        lines.append(f"Agent claimed: {claimed}.")
    return "\n".join(lines)


def _retry_prompt(ctx, step, wt, core, fb, same, hint):
    """A retry is the step's full brief (core: goal, files, rules, analysis, dependency handoffs, the whole step text, the cite format, memory recall),
    then what the worktree already changed (diff stat, once), the failure, the journal once (never the first attempt's journal prefix) and the recipe."""
    stat = redact(git(wt, "diff", "--stat", "HEAD", check=False).stdout.strip()[-800:])
    changes = "\n".join(x for x in (stat, redact(f"Files touched: {', '.join(_touched(wt)) or 'none'}")) if x)
    earlier = journal.brief(ctx.pid, step["id"], limit=600)
    return RETRY_PROMPT.format(core=core, changes=changes, fb=fb, journal=f"{EARLIER}\n{earlier}\n" if earlier else "",
                               recipe=f"Worked before for the same failure:\n{hint}\n" if hint else "", same=f"{SAME_TWICE}\n" if same else "", reflect=REFLECT)


def _tagged(text, wt):
    """A reflection as the journal stores it: each citation the harness cannot find in the worktree is tagged, none dropped."""
    return claims.tag_citations(text or "", str(wt)) if text else text


def do_step(ctx, step, rescues_used=0):
    sid = step["id"]
    wt, br = ctx.wt / sid, f"flowstep/{ctx.pid}/{sid}"  # not under flow/<pid>/: git refuses a ref that is also a directory
    ev = ctx.state["steps"][sid]
    with ctx.glock, _git_repo_lock(ctx.repo):  # git worktree add takes repo-level locks
        base_sha = git(ctx.plan_wt, "rev-parse", "HEAD").stdout.strip()
        _cleanup(ctx, sid)
        git(ctx.repo, "worktree", "add", "-q", "-b", br, str(wt), base_sha, timeout=LONG_GIT_TIMEOUT)
    ev.update(status="running", started=engine.now(), base=base_sha[:10], branch=br, attempts=[], api=ev.get("api", []))
    for k in ("stuck", "drift", "reflection", "claimed", "handoff"):  # per run: a retry or a resume starts these over
        ev.pop(k, None)
    ctx.save()
    t0 = time.time()
    done = {k: v for k, v in ctx.state["steps"].items() if v["status"] == "done"}
    dep_txt = "".join(f"Step [{d}] (already merged into your tree) reported: {_handoff_text(done[d])}\n" for d in step["deps"] if d in done)
    note = "\nOther steps were merged since you were planned; build on the code that is in this directory now.\n" if rescues_used else ""
    files_txt = ", ".join(step["files"]) or "(not specified)"
    allow_outside = step.get("allow_outside") or []
    if allow_outside:
        files_txt += f" (also allowed: {', '.join(allow_outside)})"
    base_prompt = STEP_PROMPT.format(goal=ctx.plan["goal"], id=sid, title=step["title"], reason=step["reason"], files=files_txt,
                                     prompt=step["prompt"], analysis=method.step_brief(ctx.plan), deps=dep_txt + note, acceptance=step["acceptance"] or "none",
                                     rules=GATE_RULES)
    base_prompt = bridge.recall(f"{step['title']} {step['prompt'][:200]}", root=ctx.plan.get("repo")) + base_prompt
    core = base_prompt  # the step's brief without the journal prefix: a retry adds the journal once, itself
    # the worktree was just made fresh: an earlier run, retry or rescue of this step left its attempts in the journal, so the agent is told them
    prior = journal.read(ctx.pid, sid)
    streak, last_hash = _streak(prior)
    if prior:
        base_prompt = f"{EARLIER}\n{journal.brief(ctx.pid, sid)}\n\n{base_prompt}"
    prompt, passed, summary, error, first_fail, failed_names = base_prompt, False, "", "", "", ""
    acc_last = None  # the acceptance result of the newest attempt: the handoff is built from it
    if streak >= 2:
        prompt += f"\n\n{SAME_TWICE}"
    for n in range(1, int(os.environ.get("FLOW_RETRIES", "2")) + 2):
        ev.pop("reflection", None)  # before any break below: an earlier attempt's line is never the last one's
        summary = ""  # likewise the reply: an agent error must not report the reply of an earlier attempt
        ev.pop("claimed", None)  # likewise the claim and the acceptance result: the handoff reports the newest attempt only
        acc_last = None
        cap = ctx.cap(sid)  # this step's reservation, minus what it has already paid
        if cap <= 0:
            error = f"plan budget ${ctx.budget} exhausted"
            break
        left = ctx.tokens_left()
        if left is not None and left <= 0:
            error = TOKEN_SPENT
            break
        started = []  # agent process groups this call starts: dropped from state once the call returns
        o = agents.Opts(str(wt), agents.WRITE_TOOLS, cap, int(os.environ.get("FLOW_TIMEOUT", "600")), budget_exhausted=ctx.budget_exhausted, on_group=lambda g, _started=started: _track_group(ctx, ev, g, _started), role="code", tag=f"{ctx.pid}/{sid}")
        res, cost, tok = agents.call(ctx.code_chain, prompt, o, ev["api"])
        with ctx.slock:
            ev["agent_pgids"] = [g for g in ev.get("agent_pgids", []) if g not in started]
        ctx.add_cost(cost, tok, sid, f"step:{sid}", res.backend, unknown=res.unknown_cost)
        ev["backend"] = res.backend or ev.get("backend", "")
        if not res.ok:
            error = redact(res.error)
            ev["attempts"].append({"n": n, "agent_error": redact(res.error)[:300]})
            journal.append(ctx.pid, sid, {"n": n, "status": "agent-error", "backend": res.backend, "error": res.error[:300]})
            break
        summary = redact(res.text.strip())
        reflection = _reflection(res.text)
        if reflection:
            ev["reflection"] = reflection
        acc = accept(step, str(wt))  # first: a test that writes a key-shaped file must be seen by the secrets gate that runs after it
        acc_last = acc
        ev["claimed"] = _claim(res.text)
        g = gate.run_gates(str(wt), allowed=list(step["files"]) + list(step.get("allow_outside") or []))
        ev["attempts"].append({"n": n, "gates": _gate_line(g), "gates_ok": g["ok"], "acceptance": acc})
        ctx.save()
        if g["ok"] and acc["ok"]:
            passed = True
            ev["tests_skipped"] = g["gates"].get("tests", {}).get("skipped", "")
            journal.append(ctx.pid, sid, {"n": n, "status": "passed", "backend": res.backend, "files": _touched(str(wt)), "summary": summary[:300], "reflection": _tagged(reflection, wt)})
            break
        fb = f"Gates: {_gate_line(g)}{_gate_details(g)}\nAcceptance `{acc['cmd']}` rc={acc.get('rc')}:\n{acc.get('tail', '')}"
        # the recipe is short: a gate failure by failed gate, an acceptance-only failure by its end
        first_fail = first_fail or (gate.failures(g, 300) if not g["ok"] else f"acceptance `{acc['cmd'][:80]}` rc={acc.get('rc')}: {acc.get('tail', '')[-250:]}")
        failed_names = ",".join([k for k, x in g["gates"].items() if not x.get("skipped") and not x["ok"]] + ([] if acc["ok"] else ["acceptance"]))
        fh = _fail_hash(g, acc)
        streak, last_hash = (streak + 1 if fh == last_hash else 1), fh
        journal.append(ctx.pid, sid, {"n": n, "status": "gate-failed" if not g["ok"] else "acceptance-failed", "backend": res.backend, "failed": failed_names.split(","),
                                      "files": _touched(str(wt)), "summary": summary[:300], "reflection": _tagged(reflection, wt), "hash": fh})
        if streak >= 3:  # the same failure three times in a row: another attempt would only repeat it
            error = "stuck: identical failure repeated 3 times"
            ev["stuck"] = True
            journal.append(ctx.pid, sid, {"n": n, "status": "stuck"})
            break
        hint = bridge.get_recipe(failed_names)  # reflection: what fixed this kind of failure before
        prompt = _retry_prompt(ctx, step, str(wt), core, fb, streak == 2, hint)
        if hint:
            ev["recipe_used"] = failed_names
    ev.update(summary=redact(summary)[:1200], duration_s=round(time.time() - t0, 1),
              handoff=claims.build_handoff(sid, _handoff_facts(wt, acc_last, ev.get("reflection", ""), ev.get("claimed")), str(wt)))
    # a code-level failure happened: keep the lesson (API errors are not lessons); a failure never overwrites a recipe that worked
    if first_fail and failed_names and (passed or not bridge.get_recipe(failed_names)):
        bridge.record_recipe(failed_names, redact(f"step '{step['title'][:60]}': {'fixed after' if passed else 'still failing after'} {len(ev['attempts'])} attempts; first failure {first_fail}"))
        ev["recipe_recorded"] = failed_names
    if not passed:
        ev["uncommitted"] = git(str(wt), "status", "--porcelain", check=False).stdout.strip().splitlines()[:20]
        ev.update(status="failed", error=error or "gates/acceptance still failing after retries", worktree=str(wt))
        ctx.save()
        return False
    # plain `add -A` (honours .gitignore); an exclude-pathspec makes git fail when .gitignore also lists the excluded path
    git(str(wt), "add", "-A", timeout=LONG_GIT_TIMEOUT)
    git(str(wt), "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *JUNK)
    changed = git(str(wt), "diff", "--cached", "--name-only").stdout.strip()
    if not changed and not step["acceptance"]:
        ev.update(status="failed", error="agent made no changes and the step has no acceptance command")
        ctx.save()
        return False
    if changed:
        git(str(wt), *IDENT, "commit", "-q", "-m", f"step {sid}: {step['title']}", timeout=LONG_GIT_TIMEOUT)  # runs pre-commit hooks
    sha = git(str(wt), "rev-parse", "HEAD").stdout.strip()
    ns = git(str(wt), "diff", "--name-status", f"{base_sha}..{sha}").stdout.strip().splitlines()
    num = {line.split("\t")[2]: (line.split("\t")[0], line.split("\t")[1]) for line in git(str(wt), "diff", "--numstat", f"{base_sha}..{sha}").stdout.strip().splitlines()}
    files = []
    for line in ns:
        st, path = line.split("\t", 1)[0], line.split("\t")[-1]
        files.append({"status": st, "path": path, "added": num.get(path, ("?", "?"))[0], "removed": num.get(path, ("?", "?"))[1]})
    bad_links = escaping_paths(str(wt), [f["path"] for f in files])  # a symlink to outside the worktree must not be merged
    if bad_links:
        ev.update(status="failed", error=f"changed path leads outside the step worktree (symlink): {bad_links[:5]}", worktree=str(wt))
        ctx.save()
        return False
    allowed = set(step["files"]) | set(step.get("allow_outside") or [])
    ev.update(files=files, commit=sha[:10], outside_plan=sorted(f["path"] for f in files if allowed and f["path"] not in allowed))
    ev["drift"] = _drift(step, [f["path"] for f in files])  # warning only: the merge goes ahead
    if ev["drift"]:
        journal.append(ctx.pid, sid, {"n": len(ev["attempts"]), "status": "drift", "drift": ev["drift"]})
    with ctx.mlock:
        m = _merge_step(ctx.plan_wt, sid, step["title"], br)
    if m.returncode:
        _cleanup(ctx, sid)
        if decide_rescue(ctx, sid, ev, rescues_used):
            return do_step(ctx, step, rescues_used=rescues_used + 1)
        return False
    ev.update(status="done", merged=engine.now())
    _cleanup(ctx, sid)
    ctx.save()
    return True


def _launchable(ctx, running_files):
    st = ctx.state["steps"]
    out, skip = [], []
    for s in ctx.plan["steps"]:
        if st[s["id"]]["status"] != "pending":
            continue
        if any(st[d]["status"] in ("failed", "skipped") for d in s["deps"]):
            skip.append(s)
        elif all(st[d]["status"] == "done" for d in s["deps"]) and not (set(s["files"]) & running_files):
            out.append(s)
    return out, skip


LOCK_WAIT_S = 5  # a sweep or a refused approval holds run.lock for a moment: a fresh runner must outlast that, not exit


def _await_manual(pid, d, state):
    for k in _APPROVAL_KEYS:
        state.pop(k, None)
    state.update(status="awaiting_approval")
    _check_transition(d / "state.json", state)
    _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
    _mirror(pid, status="awaiting_approval")
    return state["status"]


def run(pid):
    _nomode()
    d, plan, state = load(pid)
    deadline = time.monotonic() + LOCK_WAIT_S
    while not (lock := engine.try_lock(d / "run.lock")):
        if time.monotonic() >= deadline:
            return "already running"
        time.sleep(0.05)
    d, plan, state = load(pid)
    if state["status"] in ("approved", "running") and not state.get("plan_hash"):  # a status is not an approval: only approve() records the hash
        with lock:
            auditlog.audit("plan.run_refused", pid, result="no approval on record")
            return _await_manual(pid, d, state)
    if state.get("review_hash") and (state["status"] not in ("approved", "running") or state["review_hash"] != _hash(plan)):
        lock.close()
        raise PlanError("the current plan version and hash must be approved before execution")
    if state["status"] not in ("approved", "running"):  # refuse before the tamper guard: a finished result is never rewritten (done, partial, failed, cancelled, rejected, superseded, expired)
        lock.close()
        raise PlanError(f"plan is {state['status']}")
    if _approval_hash(plan, state, state.get("dirty_approved", [])) != state["plan_hash"]:  # approval froze this plan: an edited plan.json must not run (or resume)
        if state.get("approved_patch"):
            with lock:
                return _await_manual(pid, d, state)
        state.update(status="failed", error="plan.json changed after approval: not running it. Re-plan and approve again", finished=engine.now())
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
        lock.close()
        raise PlanError(state["error"])
    try:
        _kill_orphans(d, state)  # under the lock: groups a dead runner left behind are not ours to keep
        ctx = Ctx(pid, d, plan, state)
        ctx.save()  # the pinned wt_root reaches disk before any worktree dir is made: a crash after this resumes in the same place
        patch = state.get("approved_patch")
        start = plan["base"]
        if patch:
            if patch_approval.inspect(plan, patch["commit"]) != patch:
                with lock:
                    return _await_manual(pid, d, state)
            start = patch["commit"]
        ctx.wt.mkdir(parents=True, exist_ok=True)
        if not ctx.plan_wt.exists():
            with ctx.glock, _git_repo_lock(ctx.repo):  # two runners on one repo must not add a worktree at the same time
                git(ctx.repo, "worktree", "prune", check=False)
                if git(ctx.repo, "rev-parse", "--verify", "-q", f"refs/heads/{ctx.branch}", check=False).returncode == 0:
                    git(ctx.repo, "worktree", "add", "-q", str(ctx.plan_wt), ctx.branch, timeout=LONG_GIT_TIMEOUT)  # `clean` keeps flow/<pid>: a retry continues on it
                else:
                    git(ctx.repo, "worktree", "add", "-q", "-b", ctx.branch, str(ctx.plan_wt), start, timeout=LONG_GIT_TIMEOUT)
        if patch:
            if git(ctx.plan_wt, "rev-parse", "HEAD").stdout.strip() != start or git(ctx.plan_wt, "status", "--porcelain").stdout:
                raise PlanError("candidate worktree differs from approved patch")
            for step in plan["steps"]:
                ev = state["steps"][step["id"]]
                check = accept(step, str(ctx.plan_wt))
                ev.update(status="done" if check["ok"] else "failed", commit=start,
                          summary="Supplied by the verified candidate commit",
                          attempts=[{"n": 1, "gates": "candidate diff verified", "acceptance": check}])
                if not check["ok"]:
                    ev["error"] = "candidate failed step acceptance"
        for sid, ev in state["steps"].items():  # resume: a step caught mid-run by a crash starts over
            if ev["status"] in ("running", "queued"):  # queued = picked, killed before its first save: _launchable only takes pending
                _cleanup(ctx, sid)
                ev.update(status="pending")
                ev.setdefault("rescues", []).append("runner died mid-step: restarted")
        state.update(status="running", started=state.get("started") or engine.now(), heartbeat=time.time())
        ctx.save()
        _mirror(pid, status="running")
    except Exception as e:  # nothing ran yet: a plan left as approved would be respawned forever by recover() and the listener
        state.update(status="failed", error=redact(f"runner could not start: {type(e).__name__}: {e}")[:300], finished=engine.now())
        _check_transition(d / "state.json", state)
        _atomic(d / "state.json", json.dumps(state, indent=2, ensure_ascii=False))
        _mirror(pid, status="failed")
        lock.close()
        return "failed"
    stop = threading.Event()

    def beat():
        while not stop.wait(5):
            state["heartbeat"] = time.time()
            ctx.save()

    threading.Thread(target=beat, daemon=True).start()
    par, futures, t0 = int(os.environ.get("FLOW_PARALLEL", "3")), {}, time.time()
    steps = {s["id"]: s for s in plan["steps"]}
    try:
        with ThreadPoolExecutor(par) as pool:
            while True:
                running_files = {f for sid in futures.values() for f in steps[sid]["files"]}
                ready, skip = _launchable(ctx, running_files)
                for s in skip:
                    state["steps"][s["id"]].update(status="skipped", error="a dependency failed")
                for s in ready:
                    if len(futures) >= par:
                        break
                    with ctx.slock:  # reserve the per-step estimate before launch, so parallel steps cannot together overshoot the budget
                        left = ctx._left()
                        if left is not None and left <= 0:
                            state["steps"][s["id"]].update(status="failed", error=TOKEN_SPENT)
                            continue
                        if ctx.free() < ctx.step_usd:
                            if futures:
                                break  # running steps release their reservation when they finish
                            state["steps"][s["id"]].update(status="failed", error=f"plan budget ${ctx.budget} cannot cover the per-step reserve ${ctx.step_usd}")
                            continue
                        ctx.reserved[s["id"]] = ctx.step_usd
                    state["steps"][s["id"]]["status"] = "queued"
                    futures[pool.submit(do_step, ctx, s)] = s["id"]
                    running_files |= set(s["files"])
                ctx.save()
                if not futures:
                    break
                fin, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for f in fin:
                    sid = futures.pop(f)
                    with ctx.slock:
                        ctx.reserved.pop(sid, None)  # release: the step's real cost is already in spent
                    try:
                        f.result()
                    except Exception as e:  # a crash inside a step must not take the whole plan down
                        state["steps"][sid].update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
                    engine.log(json.dumps({"ts": engine.now(), "event": "plan_step", "plan": pid, "step": sid, "status": state["steps"][sid]["status"]}))
                    ctx.save()
                    write_status(pid)
        state["duration_s"] = round(state.get("duration_s", 0) + time.time() - t0, 1)
        sts = [v["status"] for v in state["steps"].values()]
        state["integration"] = integrate(ctx) if "done" in sts else None  # nothing merged = nothing to integrate
        if "done" in sts:  # advisory passes: one failing never loses the plan result. Order: security, review (+simplify), code-verify, ship
            for key, fn in (("security", lambda: plan_audit(ctx, "security")), ("scout", lambda: scout_pass(ctx)), ("review", lambda: review_pass(ctx)), ("verify", lambda: plan_audit(ctx, "verify")),
                            ("claims", lambda: run_claims(ctx)), ("ship", lambda: ship_pass(ctx))):
                try:
                    state[key] = fn()
                except Exception as e:
                    state[key] = {"status": "not_run", "decision": "error", "error": f"{type(e).__name__}: {e}"[:200]}
                ctx.save()  # each result is on disk before the next pass can fail or the runner dies
        state["status"] = "done" if all(x == "done" for x in sts) and state["integration"]["ok"] else ("partial" if "done" in sts else "failed")
    except Exception as e:
        state.update(status="failed", error=f"{type(e).__name__}: {e}"[:300])
    finally:
        stop.set()
        state["finished"] = engine.now()
        state["unverified"] = _unverified(plan, state)
        ctx.save()
        report(pid)
        write_status(pid)
        _mirror(pid, status=state["status"], cost_usd=round(ctx.spent, 6))
        engine.log(json.dumps({"ts": engine.now(), "event": "plan", "plan": pid, "status": state["status"], "cost_usd": round(ctx.spent, 6)}))
        lock.close()
        try:  # display only, after every write: a full disk or a closed pipe must not lose the result
            print(redact("\n".join(_unverified_lines(state))), file=sys.stderr, flush=True)  # not stdout: callers parse it; a background runner's stderr is run.log
        except OSError:
            pass
    return state["status"]


def integrate(ctx):
    """Re-run every merged step's acceptance on the merged tree: proves the pieces work together, not just alone."""
    checks = []
    for s in ctx.plan["steps"]:
        if ctx.state["steps"][s["id"]]["status"] == "done" and s["acceptance"]:
            checks.append({"step": s["id"], **accept(s, str(ctx.plan_wt))})
    g = gate.run_gates(str(ctx.plan_wt))
    return {"ok": all(c["ok"] for c in checks) and g["ok"], "tests_skipped": g["gates"].get("tests", {}).get("skipped", ""), "acceptance": checks, "gates": _gate_line(g), "head": git(ctx.plan_wt, "rev-parse", "--short", "HEAD").stdout.strip()}


def _unverified(plan, state):
    """Steps counted as done without evidence. Record only: nothing reads it to decide a result."""
    merged = (state.get("integration") or {}).get("tests_skipped", "")  # a step from an approved patch has no gate run of its own
    out = []
    for s in plan["steps"]:
        ev = state["steps"][s["id"]]
        if ev["status"] != "done":
            continue
        ran = ev.get("tests_skipped")  # seen in the step's own worktree: a test added by a later or parallel step is not there
        tests = merged if ran is None else ran and f"{ran} (lúc chạy bước)"
        why = [w for w in ("" if s["acceptance"] else "không có lệnh acceptance", tests) if w]
        if why:
            out.append({"step": s["id"], "title": s["title"], "reason": "; ".join(why)})
    return out


def _unverified_lines(state):
    return [f"Chưa kiểm chứng: {len(state['unverified'])}"] + [f"- [{u['step']}] {u['title']}: {u['reason']}" for u in state["unverified"]]


def plan_audit(ctx, kind):
    """Steps security-hardening and code-verify over everything the plan changed (0 tokens). Same scans as the per-step gates, plus the soft findings."""
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    added = gate._added_lines(wt, base)
    if kind == "security":
        r = audit.hardening(added, gate._changed_names(wt, base))
    else:
        r = audit.verify(wt, added, {f for s in ctx.plan["steps"] for f in s["files"]}, gate._deleted(wt, base))
    return {"status": "ok", "hard": r["hard"][:15], "soft": r["soft"][:15], "n_hard": len(r["hard"]), "n_soft": len(r["soft"])}


def _tokens_out(ctx):
    """True when a token budget is on and nothing is left of it."""
    left = ctx.tokens_left()
    return left is not None and left <= 0


def scout_pass(ctx):
    """The hands for the head: when code steps run on a cheaper model than the deciding one (Gemini parent: GPT-OSS), that model reads the merged result once
    and gathers quoted facts; review and the SHIP personas decide on those instead of each re-reading the repository. Every quote is checked against the file in
    code (method.parse_scout); the notes stay the scout's own reading. Off with FLOW_SCOUT=0, and when both chains start on the same model (nothing to save)."""
    if os.environ.get("FLOW_SCOUT", "1") != "1" or ctx.explorer_chain[:1] == ctx.chain[:1]:
        return {"status": "off"}
    chain = [s for s in ctx.explorer_chain if not s.startswith("api:")]  # the api backend serves prompt-only calls; the scout reads the repo
    if not chain:
        return {"status": "not_run", "error": "no CLI backend in the scout chain: the api backend serves prompt-only calls only, and the scout must read the repo"}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_SCOUT_USD", "0.10")), ctx.free())
    if cap < 0.02:
        return {"status": "not_run", "error": "plan budget used up"}
    if _tokens_out(ctx):
        return {"status": "not_run", "error": TOKEN_SPENT}
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    changed = git(wt, "diff", "--name-only", f"{base}..HEAD").stdout.splitlines()
    res, cost, tok = agents.call(chain, method.scout_prompt(ctx.plan["goal"], (ctx.plan.get("analysis") or {}).get("spec", ""), changed), agents.Opts(wt, agents.READ_TOOLS, cap, int(os.environ.get("FLOW_CALL_TIMEOUT", "300")), budget_exhausted=ctx.budget_exhausted, role="code", tag=ctx.pid), [])
    ctx.add_cost(cost, tok, role="scout", backend=res.backend, unknown=res.unknown_cost)
    if not res.ok:
        return {"status": "not_run", "error": redact(res.error)[:300]}
    try:
        return method.parse_scout(extract_json(res.text), wt)
    except PlanError as e:
        return {"status": "not_run", "error": f"scout reply unusable: {e}"[:200]}


def _json_call(ctx, chain, prompt, opts, role):
    """One agent call that must answer with a JSON object. An unparsable reply (a model that spent its budget thinking, or answered in prose) gets one retry;
    the error keeps the tail of the last reply, so the failure can be read afterwards."""
    err = ""
    for attempt in (0, 1):
        res, cost, tok = agents.call(chain, prompt + ("\n\nYour previous reply was not a JSON object. Reply with the JSON object only, no prose, no code fence." if attempt else ""), opts, [])
        ctx.add_cost(cost, tok, role=role, backend=res.backend, unknown=res.unknown_cost)
        if not res.ok:
            raise PlanError(redact(res.error)[:300])
        try:
            return extract_json(res.text)
        except PlanError as e:
            err = f"{e}; reply tail: {redact(res.text)[-300:]!r}"
    raise PlanError(err)


def _facts(ctx):
    return redact(method.scout_text((ctx.state.get("scout") or {}).get("facts") or []))


def review_pass(ctx):
    """Steps 10-11: one read-only agent call over the merged diff. Advisory: a failure or a finding never changes the plan status."""
    if os.environ.get("FLOW_REVIEW", "1") != "1":
        return {"status": "off"}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_REVIEW_USD", "0.15")), ctx.free())
    if cap < 0.02:
        return {"status": "not_run", "error": "plan budget used up"}
    if _tokens_out(ctx):
        return {"status": "not_run", "error": TOKEN_SPENT}
    wt, base = str(ctx.plan_wt), ctx.plan["base"]
    changed = git(wt, "diff", "--name-only", f"{base}..HEAD").stdout.splitlines()
    diff = method.cap_diff(redact_shapes(git(wt, "diff", f"{base}..HEAD").stdout), int(os.environ.get("FLOW_REVIEW_BYTES", "30000")))
    try:
        data = _json_call(ctx, ctx.chain, method.review_prompt(ctx.plan["goal"], (ctx.plan.get("analysis") or {}).get("spec", ""), changed, diff, _facts(ctx)),
                          agents.Opts(wt, agents.READ_TOOLS, cap, int(os.environ.get("FLOW_CALL_TIMEOUT", "300")), budget_exhausted=ctx.budget_exhausted, prompt_only=True, token_cap=ctx.token_cap(), role="general", tag=ctx.pid), "review")
        return method.parse_review(data, set(changed))
    except PlanError as e:
        return {"status": "not_run", "error": f"review reply unusable: {e}"[:500]}


def _claims_text(ctx):
    """What the agents claim, as the report will show it: each step's summary and the integration verdict. report.md is written after the claims check."""
    lines = [f"[{sid}] {ev.get('status')}: {ev.get('summary') or ev.get('error') or '(không chạy)'}" for sid, ev in ctx.state["steps"].items()]
    return redact("\n".join(lines + [f"integration: {'OK' if (ctx.state.get('integration') or {}).get('ok') else 'FAIL'}"]))


def _accept_at(ctx, step, sha):
    """Rerun the step's acceptance in a clean checkout of the step's own commit, not in the integrated tree: a later step's files cannot flip the verdict."""
    if not sha:
        return {"cmd": step["acceptance"], "ok": False, "rc": None, "tail": "no commit to check"}
    tmp = ctx.d / "claims-wt" / step["id"]
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        with ctx.glock, _git_repo_lock(ctx.repo):
            git(ctx.repo, "worktree", "remove", "--force", str(tmp), check=False, timeout=LONG_GIT_TIMEOUT)
            git(ctx.repo, "worktree", "add", "-q", "--detach", str(tmp), sha, timeout=LONG_GIT_TIMEOUT)
        return accept(step, str(tmp))
    finally:
        try:
            with ctx.glock, _git_repo_lock(ctx.repo):
                git(ctx.repo, "worktree", "remove", "--force", str(tmp), check=False, timeout=LONG_GIT_TIMEOUT)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)  # runs even when the remove timed out


def run_claims(ctx):
    """Claims check (chống nói dối), once after integration and before SHIP. Machine rows rerun each finished step's acceptance at the step's commit and compare
    it with the PASS/FAIL the step claimed; research files must be real and analysis.md must match what create wrote; one read-only LLM pass compares the claims
    with analysis.md. Advisory: SHIP reads the blockers."""
    if os.environ.get("FLOW_CLAIMS", "1") != "1":
        return {"status": "off"}
    analysis = ctx.plan.get("analysis")
    if not analysis or not (ctx.d / "analysis.md").exists():
        return {"status": "skipped", "reason": "plan không có analysis (plan cũ)"}
    wt = str(ctx.plan_wt)
    claimed = {sid: ev.get("claimed") for sid, ev in ctx.state["steps"].items()}
    mc = claims.machine_check(ctx.plan, ctx.state, lambda step, _wt: _accept_at(ctx, step, ctx.state["steps"][step["id"]].get("commit")), wt, claimed)
    mc["blockers"] += ["claims: " + p for p in claims.check_research(analysis, wt)] + claims.check_analysis(ctx.d, ctx.state, analysis)
    mc["ok"] = not mc["blockers"]
    if not (ctx.state.get("integration") or {}).get("ok"):
        return {"status": "partial", "machine": mc, "blockers": mc["blockers"]}
    with ctx.slock:
        cap = min(float(os.environ.get("FLOW_CLAIMS_USD", "0.2")), ctx.free())
    if cap < 0.02:
        llm = {"status": "not_run", "error": "plan budget used up"}
    else:
        llm = claims_llm.review(ctx.chain, claims.analysis_text(analysis), _claims_text(ctx), mc["rows"], cap, _claims_call(ctx, wt), wt=wt)
    with ctx.slock:
        ccap = min(float(os.environ.get("FLOW_CLAIM_CONTENT_USD", "0.05")), ctx.free())
    content = claims_llm.content_review(ctx.chain, _content_claims(analysis), ccap, _claims_call(ctx, wt), wt=wt)  # advisory: off unless FLOW_CLAIM_CONTENT=1
    return {"status": "ok", "machine": mc, "llm": llm, "content": content, "blockers": mc["blockers"]}


def _claims_call(ctx, wt):
    """The claims LLM calls: read-only and prompt-only (the api backend serves only prompt-only calls). Each call goes to the ledger as its own row."""
    timeout = int(os.environ.get("FLOW_CALL_TIMEOUT", "300"))

    def call(chain, p, c):
        res, cost, tok = agents.call(chain, p, agents.Opts(wt, agents.READ_TOOLS, c, timeout, budget_exhausted=ctx.budget_exhausted, prompt_only=True, token_cap=ctx.token_cap(), tag=ctx.pid), [])
        ctx.add_cost(cost, tok, role="claims", backend=getattr(res, "backend", ""), unknown=getattr(res, "unknown_cost", 0))
        return res, cost, tok
    return call


def _content_claims(analysis):
    """The research items as claims for the content check: the finding text, the cited file, and the line when the finding names one in that file."""
    out = []
    for item in analysis.get("research") or []:
        if isinstance(item, dict):
            file, finding = str(item.get("file", "")), str(item.get("finding", ""))
            m = claims.CITE.search(finding)
            out.append({"file": file, "text": f"{file}: {finding}", "line": claims._line_no(m.group(2)) if m and m.group(1) == file else None})
    return out


def _claims_for_decide(st):
    """What SHIP reads from the claims check. None when the check was off or skipped, so SHIP decides as it did before."""
    c = st.get("claims")
    if not c or c.get("status") in ("off", "skipped"):
        return None
    if c.get("status") == "not_run":  # the check itself crashed: SHIP must say so, not pass as clean
        return {"blockers": [], "llm": {"status": "not_run", "error": c.get("error", "")}}
    return {"blockers": c.get("blockers") or [], "llm": c.get("llm") or {}}


def ship_pass(ctx):
    """Step 13 (the /ship command): three read-only personas in parallel over the merged diff, merged by code into GO / NO-GO with a rollback plan.
    Nothing is called when the plan already failed (that is a NO-GO on harness facts) or when the change is small (ship rule 5). Advisory: it never changes the plan status."""
    if os.environ.get("FLOW_SHIP", "1") != "1":
        return {"decision": "off"}
    wt, base, st = str(ctx.plan_wt), ctx.plan["base"], ctx.state
    changed = git(wt, "diff", "--name-only", "--no-renames", f"{base}..HEAD").stdout.splitlines()  # a rename lists both the old and the new path
    nums = [line.split("\t")[:2] for line in git(wt, "diff", "--numstat", "--no-renames", f"{base}..HEAD").stdout.splitlines()]
    lines = sum(int(a) + int(b) for a, b in nums if a.isdigit() and b.isdigit())
    full = git(wt, "diff", f"{base}..HEAD").stdout
    small = method.is_small(changed, lines, full)
    head = git(wt, "rev-parse", "--short", "HEAD").stdout.strip()
    healthy = all(e["status"] == "done" for e in st["steps"].values()) and bool((st.get("integration") or {}).get("ok"))
    personas = {}
    if healthy and not small:
        diff = method.cap_diff(redact_shapes(full), int(os.environ.get("FLOW_SHIP_BYTES", "20000")))
        with ctx.slock:
            cap = min(float(os.environ.get("FLOW_SHIP_USD", "0.08")), ctx.free() / 3)
        spec, facts = (ctx.plan.get("analysis") or {}).get("spec", ""), _facts(ctx)

        def one(name):
            if cap < 0.02:
                return {"status": "not_run", "error": "plan budget used up"}
            if _tokens_out(ctx):
                return {"status": "not_run", "error": TOKEN_SPENT}
            try:  # the three personas run at once: each gets a third of what is left, so they cannot together overshoot it
                data = _json_call(ctx, ctx.chain, method.persona_prompt(name, ctx.plan["goal"], spec, changed, diff, facts),
                                  agents.Opts(wt, agents.READ_TOOLS, cap, int(os.environ.get("FLOW_CALL_TIMEOUT", "300")), budget_exhausted=ctx.budget_exhausted, prompt_only=True, token_cap=ctx.token_cap(parts=len(method.PERSONAS)), role="general", tag=ctx.pid), f"ship:{name}")
                return method.parse_persona(name, data, set(changed), wt=wt)
            except Exception as e:  # one persona failing must not hide the others
                return {"status": "not_run", "error": f"{type(e).__name__}: {e}"[:500]}
        with ThreadPoolExecutor(len(method.PERSONAS)) as pool:
            personas = dict(zip(method.PERSONAS, pool.map(one, method.PERSONAS)))
    verdict = method.decide(ctx.plan, st, personas, changed, small, st.get("review"), claims=_claims_for_decide(st))
    trig = (personas.get("code-reviewer") or {}).get("rollback_triggers", [])
    return {**verdict, "small": small, "personas": personas, "rollback": method.rollback(ctx.pid, base, head, changed, trig)}


def _epoch(iso):
    return datetime.datetime.fromisoformat(iso).timestamp() if iso else 0.0


def _kill_orphans(d, st):
    """Kill the agent process groups a dead runner left behind, then forget them. Returns how many were killed.
    Call only while holding the plan's run lock: then no live runner can own these groups."""
    pgids = [g for ev in st["steps"].values() for g in ev.pop("agent_pgids", [])]
    if not pgids:
        return 0
    killed = sum(agents.kill_orphan_group(g) for g in pgids)
    _check_transition(d / "state.json", st)
    _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
    return killed


def _resume_if_dead(d, st, stale):
    """Restart the runner of a plan that has none: status running or approved, run lock free, heartbeat older than `stale` seconds
    (an approved plan with no heartbeat counts from its approval). Returns what was done, or None when the plan is alive or finished."""
    if st["status"] not in ("running", "approved"):
        return None
    last = float(st.get("heartbeat") or 0) or _epoch(st.get("approved"))
    if time.time() - last <= stale:
        return None
    lk = engine.try_lock(d / "run.lock")
    if not lk:
        return None  # a live runner holds the lock
    try:
        if json.loads((d / "state.json").read_text(encoding="utf-8")) != st:
            return None  # cancelled, finished or resumed since the caller read it: writing `st` back would undo that
        killed = _kill_orphans(d, st)
        n = int(st.get("resumes", 0)) + 1
        if n > int(os.environ.get("FLOW_MAX_RESUMES", "10")):  # a runner that keeps dying is a bug to read, not something to respawn forever
            st.update(status="failed", error=f"runner died {n - 1} times: giving up (flow-task retry {st['id']} --confirm to try again)", finished=engine.now())
            _check_transition(d / "state.json", st)
            _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
            _mirror(st["id"], status="failed")
            _recover_log(st["id"], "gave_up", last, killed, n)
            return f"gave up on {st['id']} after {n - 1} resumes"
        st["resumes"] = n
        _check_transition(d / "state.json", st)
        _atomic(d / "state.json", json.dumps(st, indent=2, ensure_ascii=False))
    finally:
        lk.close()
    _recover_log(st["id"], "resumed", last, killed, n)
    spawn(st["id"])
    return f"resumed {st['id']} ({st['status']}, silent for {round(time.time() - last)}s)" + (f"; killed {killed} orphan agent group(s)" if killed else "")


def _recover_log(pid, action, last, killed, resumes):
    engine.log(json.dumps({"ts": engine.now(), "event": "recover", "plan": pid, "action": action, "silent_s": round(time.time() - last),
                           "killed": killed, "resumes": resumes}))


def diagnose(tid):
    """SRS v3.0 Part 3: `resume` must find the blocked reason itself. Classify a task's state into
    an actionable diagnosis: budget, CI, triage signature, stale runner, or unknown. Returns one
    line per finding plus a suggested next action."""
    from flow_engine.secrets import redact
    findings, action = [], "none needed"
    try:
        st = engine.status(tid)
    except Exception as e:
        return [f"task {tid}: status lookup failed: {type(e).__name__}: {e}", "action: run flow-task doctor"]
    status = st.get("status", "unknown")
    findings.append(f"task {tid}: status={status}")
    err = redact(st.get("error") or "")  # an error string can echo a credential (EVAL #5)
    if status == "waiting_approve" or "budget pool spent" in err:
        findings.append("reason: per-task budget pool is spent (BR-4)")
        action = f"raise it with a reason: flow-task budget {tid} --raise <USD> --reason \"why\""
    elif status in ("failed", "blocked"):
        low = err.lower()
        if "budget" in low:
            findings.append("reason: budget")
            action = f"flow-task budget {tid} --raise <USD> --reason \"why\""
        elif "ci" in low or "check" in low or "workflow" in low:
            findings.append("reason: CI failure on the PR")
            action = "inspect the PR checks, fix, then resume"
        elif err:
            findings.append(f"reason: {err[:300]}")
            action = "read the report, fix, then resume"
        else:
            findings.append("reason: unknown failure with no error text")
            action = "re-run the task, or open the worktree and inspect"
    elif status == "running":
        findings.append("note: a runner may still be alive; recover() restarts dead ones")
        action = "flow-task recover (if the runner died) or wait"
    elif status == "awaiting_approval":
        findings.append("note: plan is waiting for owner approval")
        action = "flow-task plans; approve the head plan"
    elif status in ("done",):
        action = "nothing: task is done"
    elif status == "unknown":
        findings.append("reason: no durable record (expired Redis TTL and no SQLite row?)")
        action = "flow-task import-history <log> if you have the old execution log"
    return findings + [f"action: {action}"]


def recover():
    """Resume every plan whose runner died, without the listener. Returns one line per plan acted on (and per failed check)."""
    stale = float(os.environ.get("FLOW_STALE", "120"))
    out = []
    for sf in sorted(plans_dir().glob("*/state.json")):
        try:
            msg = _resume_if_dead(sf.parent, json.loads(sf.read_text(encoding="utf-8")), stale)
        except Exception as e:
            msg = f"recover check failed for {sf.parent.name}: {type(e).__name__}: {e}"
        if msg:
            out.append(msg)
    return out


def resume_stale():
    """Listener check: the same as recover(), printed to the listener log."""
    for line in recover():
        print(line, flush=True)


def report(pid):
    """Write report.md/json: per step what was done, which files, why, and the evidence the harness itself collected."""
    d, plan, st = load(pid)
    steps = {s["id"]: s for s in plan["steps"]}
    L = [f"# Báo cáo kế hoạch {pid}: {st['status'].upper()}", "", f"- Mục tiêu: {plan['goal']}", f"- Branch để review: `flow/{pid}` (base `{plan['base'][:10]}`)",
         f"- Model/backend: {st.get('parent_model') or 'default'} | chain thực tế: {sorted({v.get('backend', '') for v in st['steps'].values() if v.get('backend')})}",
         f"- Chi phí: {_cost_text(st)} | thời gian: {st.get('duration_s', '?')}s | plan hash `{st.get('plan_hash', '')}`", ""]
    if "unverified" in st:  # plans closed before this field have no list, which is not the same as zero
        L += [*_unverified_lines(st), ""]
    pt = [e for e in st.get("plan_trace", []) if e["action"] != "done"]
    L += [f"- Lập kế hoạch bởi: {[e['backend'] for e in st.get('plan_trace', []) if e['action'] == 'done']}"] + [f"  - API {e['backend']} lần {e['attempt']}: {e['error'][:120]} → {e['action']}" for e in pt]
    L += ["", "## Làm rõ yêu cầu (phỏng vấn)", ""] + interview.report_md(plan.get("brief"))
    L += ["", "## Phân tích (nghiên cứu, nguyên nhân gốc, cách làm, cách sửa, phạm vi ảnh hưởng, spec)", ""] + method.report_md(plan.get("analysis"))
    L += ["", "## Độ phủ 16 bước", "", "| # | Bước | Kết quả | Bằng chứng |", "|---|---|---|---|"] + [f"| {n} | {name} | {s} | {ev} |" for n, name, s, ev in method.coverage(plan, st)]
    L += ["", "| Bước | Trạng thái | File | Lần thử | Retry/fallback API |", "|---|---|---|---|---|"]
    for sid, ev in st["steps"].items():
        api = [e for e in ev.get("api", []) if e["action"] != "done"]
        L.append(f"| {sid} {steps[sid]['title']} | {ev['status']} | {len(ev.get('files', []))} | {len(ev.get('attempts', []))} | {len(api)} |")
    for sid, ev in st["steps"].items():
        s = steps[sid]
        L += ["", f"## [{sid}] {s['title']}: {ev['status']}", f"**Việc làm:** {ev.get('summary') or ev.get('error') or '(không chạy)'}", "", "**File:**"]
        L += [f"- `{f['status']}` {f['path']} (+{f['added']} -{f['removed']})" for f in ev.get("files", [])] or ["- (không có thay đổi đã merge)"]
        L += [f"- chưa commit trong worktree `{ev.get('worktree')}`: {u}" for u in ev.get("uncommitted", [])]
        if ev.get("outside_plan"):
            L.append(f"- CẢNH BÁO ngoài kế hoạch: {', '.join(ev['outside_plan'])}")
        L += ["", f"**Lý do:** {s['reason']}", "", "**Bằng chứng:**"]
        if ev.get("commit"):
            L.append(f"- commit `{ev['commit']}` merged vào `flow/{pid}`")
        for a in ev.get("attempts", []):
            if "agent_error" in a:
                L.append(f"- lần {a['n']}: agent lỗi: {a['agent_error']}")
            else:
                ac = a["acceptance"]
                L.append(f"- lần {a['n']}: gates [{a['gates']}]; acceptance `{ac['cmd'] or 'none'}` rc={ac.get('rc')} {'OK' if ac['ok'] else 'FAIL'}" + (f"\n  ```\n  {ac.get('tail', '')[-300:]}\n  ```" if ac.get("tail") else ""))
        for e in ev.get("api", []):
            if e["action"] != "done":
                L.append(f"- API {e['backend']} lần {e['attempt']}: {e['error'][:120]} → {e['action']}")
        for r in ev.get("rescues", []):
            L.append(f"- cứu: {r}")
        if ev.get("recipe_used"):
            L.append(f"- reflection: dùng recipe cũ `flow-gate:{ev['recipe_used']}` ở lần thử lại")
        if ev.get("recipe_recorded"):
            L.append(f"- reflection: đã ghi recipe `flow-gate:{ev['recipe_recorded']}`")
        if ev.get("attempts"):
            flags = [f"attempts {len(ev['attempts'])}"] + (["stuck"] if ev.get("stuck") else []) + ([f"drift: {', '.join(ev['drift'])}"] if ev.get("drift") else [])
            L.append("- reflection: " + " | ".join(flags))
        if ev.get("reflection"):
            L.append(f"- {ev['reflection']}")
        if ev.get("error"):
            L.append(f"- lỗi: {ev['error']}")
    integ = st.get("integration")
    if integ:
        L += ["", "## Kiểm tra tích hợp (chạy lại trên branch đã merge)", f"- kết quả: {'OK' if integ['ok'] else 'FAIL'}; gates [{integ['gates']}]; head `{integ['head']}`"]
        L += [f"- `{c['cmd']}` ({c['step']}) rc={c.get('rc')} {'OK' if c['ok'] else 'FAIL'}" for c in integ["acceptance"]]
    L += method.audit_md("Security hardening (quét mẫu code nguy hiểm trên toàn bộ diff)", st.get("security"))
    rv = st.get("review") or {}
    if rv.get("status") == "ok":
        L += ["", "## Review và tinh gọn (agent đọc diff đã merge; chỉ để tham khảo, không tự sửa)"]
        L += [f"- [{r['severity']}] `{r['file']}:{r['line']}` {r['problem']} → {r['fix']}" for r in rv["review"]] or ["- review: không có phát hiện"]
        L += [f"- tinh gọn: `{x['file']}` {x['what']}" for x in rv["simplify"]]
        L += [f"- edge case đã xét: {'; '.join(rv['edge_cases'])}"] if rv["edge_cases"] else []
        L += [f"- bỏ {rv['dropped']} phát hiện không trỏ vào file trong diff"] if rv.get("dropped") else []
    L += method.audit_md("Code verify (chống code ẩu trên toàn bộ diff)", st.get("verify"))
    cl = st.get("claims") or {}
    if cl and cl.get("status") != "off":
        L += ["", "## Kiểm tra đối chiếu (báo cáo agent so với analysis và chạy lại acceptance)"]
        if cl.get("status") in ("ok", "partial"):
            mc, llm = cl.get("machine") or {}, cl.get("llm") or {}
            L += [f"- bước {r['step']}: khai {r['claimed'] or 'không khai'}, chạy lại {'PASS' if r['actual'] else 'FAIL'}" for r in mc.get("rows", [])]
            L += [f"- chặn: {b}" for b in cl.get("blockers") or []] or ["- chặn: không có"]
            L += [f"- [{f['verdict']}] {f['item']} — {f['evidence']}" for f in llm.get("findings", [])]
            L += [f"- lượt LLM đối chiếu: {llm.get('status', 'không chạy (plan chưa tích hợp)')}" + (f" ({llm['error']})" if llm.get("error") else "")]
            ct = cl.get("content") or {}
            if ct.get("status") not in (None, "off"):  # advisory: shown, never a blocker
                vs = [c["verdict"] for c in ct.get("checks", [])]
                nj = len(ct.get("not_judged") or [])
                L += [f"- kiểm tra nội dung trích dẫn (tùy chọn, advisory, không chặn): {ct['status']}" + (f" — supported {vs.count('supported')}, unsupported {vs.count('unsupported')}, unclear {vs.count('unclear')}, không chấm {nj}" if ct["status"] == "ok" else f" ({ct.get('error') or ct.get('reason') or ''})")]
        else:
            L += [f"- {cl.get('status')}: {cl.get('reason') or cl.get('error') or ''}"]
    L += [""] + method.ship_md(st.get("ship") or {})
    agg = {}
    for c in st.get("calls", []):  # who spent which tokens on which model
        a = agg.setdefault((c["role"].split(":")[0], c["backend"]), [0, 0, 0, 0, 0])
        for i, v in enumerate((1, c.get("input_tokens", 0), c.get("cache_read", 0), c.get("output_tokens", 0), c.get("thinking", 0))):
            a[i] += v
    if agg:
        L += ["", "## Token theo vai trò", "", "| Vai trò | Backend | Lượt | Input | Cache đọc | Output | Suy nghĩ |", "|---|---|---|---|---|---|---|"]
        L += [f"| {r} | {b} | {a[0]} | {a[1]} | {a[2]} | {a[3]} | {a[4]} |" for (r, b), a in agg.items()]
    L += _token_md(st)
    try:
        cleanup = f"`git worktree remove {wt_root(d, st, plan.get('repo')) / '_plan'}` để dọn"
    except PlanError:  # every candidate is a symlink and nothing is pinned: no path to show; the rest of the report still writes
        cleanup = "không có thư mục worktree hợp lệ để dọn (mọi ứng viên là symlink, không có đường dẫn đã ghim)"
    L += ["", "## Cách review", f"- `git diff {plan['base'][:10]}..flow/{pid}` xem toàn bộ thay đổi", f"- `git merge flow/{pid}` khi đồng ý; {cleanup}"]
    (d / "report.md").write_text(redact("\n".join(L) + "\n"), encoding="utf-8")
    _atomic(d / "report.json", json.dumps(redact_obj({"plan": plan, "state": st}), indent=2, ensure_ascii=False))
    return d / "report.md"


def _unknown_row(unknown):
    """A ledger row of a call with an unknown USD cost: cost_usd None (never 0). Known calls keep the row as before."""
    return {"cost_usd": None} if unknown else {}


def _cost_text(st):
    """The plan's USD total. With unknown-cost calls it is a lower bound: those calls' tokens count, their USD does not."""
    text = f"${st.get('cost_usd', 0) + st.get('plan_cost_usd', 0):.4f}"
    n = st.get("cost_unknown_calls", 0)
    if n:
        text += f" (cận dưới: {n} lượt chưa có giá USD, không tính vào tổng)"
    return text


def _token_md(st):
    """## Token tổng: the total the budget counts, the cache reads, and the billable split per backend."""
    s = _token_summary(st)
    per = {}
    for c in st.get("calls", []):
        b = c.get("backend") or "(không rõ)"
        per[b] = per.get(b, 0) + billable(c)
    L = ["", "## Token tổng", "", f"- billable (input + ghi cache + output + suy nghĩ{' + đọc cache' if os.environ.get('FLOW_BUDGET_CACHE_READ') == '1' else ''}): {s['billable']}",
         f"- đọc cache: {s['cache_read']}"]
    L += [f"- backend `{b}`: {n}" for b, n in per.items()]
    if s["budget"]:
        L += [f"- ngân sách: {s['budget']} token, còn {s['left']}, đã dùng {100 * s['billable'] / s['budget']:.1f}%"]  # no 'token:' here: redact() would mask the number
    return L


def _next_action(pid, st, d):
    if st == "awaiting_approval":
        return f"flow-task approve {pid}  (or edit plans/{pid}/plan.json first)"
    if st in ("approved", "running"):
        return f"wait; check with flow-task status {pid}"
    if st in ("failed", "partial"):
        return f"flow-task retry {pid} --confirm  (merged steps stay, failed ones run again)"
    if st == "done":
        return f"review flow/{pid}; report: {d / 'report.md'} (ship: see its 'Quyết định SHIP')"
    return f"none (plan is {st})"


def where_text(pid, plan_, state, d, limit=WHERE_LIMIT):
    """Where a plan stands, one step per line and one Next action; the same text goes to `flow-task where` and STATUS.md."""
    st = state["status"]
    head = [f"Plan {pid}: {st}  branch flow/{pid}", f"Goal: {' '.join(plan_['goal'].split())[:200]}"]
    steps = []
    for s in plan_["steps"]:
        ev = state["steps"].get(s["id"], {})
        why = ev.get("error", "") if ev.get("stuck") else (_attempt_failure(ev) or ev.get("error", ""))
        why = " ".join(why.split())[:80]
        steps.append(f"{s['id']} {ev.get('status', 'pending')} {len(ev.get('attempts', []))} {why}".rstrip())
    nxt = f"Next: {_next_action(pid, st, d)}"
    budget = limit - len(nxt.encode("utf-8")) - 8  # room for the "..." marker that a long plan gets
    out, used = [], 0
    for line in head + steps:
        size = len(line.encode("utf-8")) + 1
        if used + size > budget:
            out.append("...")
            break
        out.append(line)
        used += size
    return "\n".join(out + [nxt])


def latest_here():
    """Newest plan of the caller's repo. Plan ids start with a timestamp, so reverse name order is newest first."""
    here = os.path.realpath(toplevel(repo()) or repo())  # plan.json repo is the work-tree root (create), so compare roots
    for sf in sorted(plans_dir().glob("*/state.json"), reverse=True):
        try:
            p = json.loads((sf.parent / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if p.get("repo") and os.path.realpath(p["repo"]) == here:
            return sf.parent.name
    raise PlanError('no plan for this repo yet; start one with: flow-task plan "<goal>"')


def where(pid=None):
    """`flow-task where`: the given plan, else the newest plan of the caller's repo."""
    pid = pid or latest_here()
    d, plan_, state = load(pid)
    return where_text(pid, plan_, state, d)


def write_status(pid):
    """STATUS.md next to state.json: the `where` text, so a new or compacted session reads one small file."""
    d, plan_, state = load(pid)
    try:
        _atomic(d / "STATUS.md", where_text(pid, plan_, state, d))
    except OSError:
        pass  # a status file is a convenience; state.json is the truth


# Audit C3: interview's terminal handoff comes through this seam (a call-time read of the create
# global, so monkeypatching plan.create still works) instead of interview importing plan, which
# would close the interview<->plan cycle.
interview.set_create(lambda goal, model, brief: create(goal, model, brief=brief))


def _listener_maintenance():
    """One listener loop iteration of plan upkeep: restart a runner that died mid-run, then auto-revise
    awaiting plans (SRS v3.0: 5 min without approval -> auto-draft, owner picks old or new)."""
    resume_stale()
    auto_revise_awaiting()


# Audit C3: the listener calls this through engine.set_plan_maintenance instead of engine importing
# plan (that edge closed the engine<->plan cycle). resume_stale / auto_revise_awaiting are read at
# call time, so monkeypatching them in tests still works.
engine.set_plan_maintenance(_listener_maintenance)
