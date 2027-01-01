# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- When a plan run ends, the steps that count as done without evidence (the tests gate was skipped, or there is no acceptance command) are listed under "Chưa kiểm chứng" in `report.md` and on the runner's stderr, and saved as `unverified` in `state.json`. No result, retry or status changes.

### Fixed

- **A retry says what failed.** The retry prompt of a task or a plan step names each failed gate with its findings, files or the end of the test output, and the acceptance output of stdout is no longer pushed out by a noisy stderr.
- Step agents get the whole spec and the confirmed requirements; a text that still has to be cut ends in ` [cut]`.
- Recalled lessons keep their result instead of being cut at 200 characters.
- A cut review diff names the files it does not show.
- A long agent error keeps its start and its end, where the cause often is, and is classified as transient or permanent from the text before the cut.

### Changed

- The `gate` field of the task status (`flow-task status`) now holds `ok`, the state of each gate and `failures`, as valid JSON within 1000 characters. It was the gate output cut at 1000 characters.

### Known gaps

- Windows: file ACLs are not enforced (the owner is checked only on files opened for writing), `plan_submit` is not ported and `flowexec` is Linux only.
- The approval hardening applies on Linux too. A budget raised too high cannot be lowered, a second runner may see "plan is done", retry, reject, cancel and expire write no ledger row, and on Windows a failed `state.json` write can leave a duplicate approval row. The last commit of that change (b9e4b90) has not had a second review.

### Repository

- `.agent/*.db*` and `*.aof` are ignored by git, so local databases are not committed by accident.

### Security

- **Approving needs a human grant inside the engine, not only in the CLI.** `plan.approve`, `plan.retry`, `engine.enqueue` and `selftest.run` refuse unless the CLI opened a grant (`flow_engine/human.py`) after `--confirm` or a typed yes. `flow-task retry` and `flow-task selftest` now ask too, and `FLOW_ASK_USER=0` no longer skips the question.
- **Breaking: the listener refuses a file nobody approved.** Only a task queued with `flow-task enqueue` runs; a file dropped into `incoming_tasks/` by hand, a task stored without `enqueue`, and a task queued before this version go to `incoming_tasks/failed/`.
- The secrets gate now shows gitleaks the step's own added lines. It used to run gitleaks over the commit history, so a key in the uncommitted change was missed and an old key in the history failed every step.
- **`flow-task reopen` no longer approves a plan.** Reopening an expired or superseded plan that nobody approved set it to `approved` and started the runner. It now goes back to `awaiting_approval` and prints the approve command; only a plan whose current content was approved runs again. A finished plan edited after its approval cannot be reopened, and auto-revise leaves a reopened plan alone. `run` also refuses a plan that says `approved` or `running` but has no approval hash, and returns it to `awaiting_approval`.
- `reopen`, `reject`, `retry`, `cancel`, `expire` and `recover` take the plan's `run.lock` and re-read its state before writing, and auto-revise no longer rewrites the old plan's state, so none of them can overwrite an approval, a cancel or a reopen that landed first.
- Plan approve and reopen, route confirm and model confirm each write a row to the `approval` ledger before they take effect; if the row cannot be written, the action is refused. `flow-task budget --raise` rejects NaN, infinite and non-positive amounts and amounts below the current cap, and repeating the latest raise adds no second row. A runner that cannot be started is reported as such instead of "Failed to reach Redis".

### Changed

- **Python 3.9 is no longer supported; the floor is 3.10.** pytest 9.0.3, the first version with the fix for CVE-2025-71176 (GHSA-6w46-j5rx-g56g, unsafe `/tmp/pytest-of-<user>` handling), needs Python 3.10, so `uv.lock` had to keep pytest 8.4.2 for 3.9. The `test` extra now asks for `pytest>=9.0.3`, the CI floor leg runs 3.10, and the installers and `flow-task doctor` check for 3.10.
- **License: MIT → Apache-2.0** (patent grant, for the open-source release). `LICENSE` replaced with the verbatim Apache-2.0 text; `pyproject.toml` declares `license = {text = "Apache-2.0"}`; `tests/test_repo_files.py` updated to assert the Apache license.
- Repo hygiene for the public release: removed debug scratch files (`a.py`, `b.py`, `c.py`, `debug_test*.py`), stale `.env.bak-*` backups (they held the live Redis password) and `pixon_review/` (internal PixOn game-test code — NDA, must never be published).

### Added

- Windows: `agent-bridge status` and `ledger verify` and the ledger work under `%LOCALAPPDATA%\agent-bridge`; `approve` and grants are refused. File permissions (ACLs) are not enforced.
- **B2 trust boundary: `flowexec` runner and `agent-bridge` CLI** (PR #27). Linux only; nothing existing calls it until `deploy/b2/b2_setup.sh --apply` is run on a host.
  - `flow_engine/agentbridge/`: plan schema and write-once `plan_submit` (the only write path an agent has into the plans directory, also served as an MCP stdio server), hash-chained ledger, single-use grants, and `agent-bridge approve|status|ledger verify` for the human (approval needs a real tty, see `tty.py`).
  - `flow_engine/flowexec/`: the runner (job states, child slots, per-repo checkouts, budgets with a 150k context cut, script handover and quota markers), hash-verified inputs, a bwrap worker sandbox, and a secret scan of reports and of each commit before it is pushed to the staging repo.
  - `deploy/b2/`: `b2_setup.sh` / `b2_undo.sh` (run from a root-owned staged copy, dry-run by default), `flowexec.service`, `flowexec-listen.service`, the `agent-bridge` wrapper, and on-host probes P1..P22 in `deploy/b2/probes/`.
  - Tests: `tests/agentbridge/` and `tests/flowexec/` (547 at merge), plus `demo/b2-demo-1r/` and `demo/b2-demo-2/`, the files the two acceptance demo plans committed through flowexec.
  - CI: the `test` job installs bubblewrap on Linux runners (the sandbox tests run the real `bwrap`), and `tests/conftest.py` does not collect `tests/flowexec` and `tests/agentbridge` off Linux.
  - See `INSTALL.md` section 4 for how this connects to Agent_system.
- H0: gates and acceptance run without secrets and in bwrap (claude=False); tests gate timeout from FLOW_GATE_TESTS_TIMEOUT, timeouts reported as `timeout after N s`; accept and tests share FLOW_MAX_AGENTS slots; `bench run` refuses a foreign flow_engine; the three test files are tests/test_h0_*.py.
- `config.toml` (`[models]`: `task`, `default`, `bench`, `backends`, `parent`) picks the models without env vars; see `config.toml.example`. `FLOW_DEFAULT_BACKEND` is the default chain for plans and the interview. `flow-task doctor` prints the models in effect.
- **Human confirmation gate (default ON)** — `flow-task enqueue/approve/exec/submit` now refuse to act until the user confirms: pass `--confirm`, answer `y` at the TTY prompt, or (automation only) set `FLOW_ASK_USER=0`. The MCP tools `flow_task_submit` and `flow_plan_approve` require `confirmed=true`.
- **Flexible model selection (no code change to swap models)** — `code_model` / `general_model` / `agy_model` in `config.toml [models]` or env `FLOW_CODE_MODEL` / `FLOW_GENERAL_MODEL` / `FLOW_AGY_MODEL` (defaults unchanged: gpt-oss-120b-medium, gemini-3.8-flash-low, gpt-oss-120b-medium); `FLOW_POLICY=off` disables the parent-model rewrite; `flow-task doctor` shows the models in effect.
  - Tests: `tests/test_confirm_gate.py` (gate refuse/confirm/typed-answer/env-override) and `tests/test_config_models.py` (config.toml wiring + env-wins + bad-key rejection).
- `LICENSE` (Apache-2.0), `SECURITY.md`, `CHANGELOG.md` and `CONTRIBUTING.md`.
- `tests/test_repo_files.py` checks that these files exist and carry their required content.
- `flow-task bench run`, `compare`, `analyze` and `change`: stream-json tool events in `run_claude`, a manifest with 4 fields, and rollback on regression.
- `flow-task bench`: Bash tool events carry `cmd` (the first 120 characters of the command).

### Changed

- `flow-task bench` trace events carry `error` and `denied` from the tool results, so a refused call is no longer mistaken for a real one.
- `flow-task bench run` records `turns` and `denied` per task; `change` takes `--predict none` and `--risk`; `compare` prints cost and turn totals, splits expected and unexpected regressions and warns when a newer run is incomplete.
- `flow-task bench analyze` groups failing tasks by turn, labels refused calls and names a saturated bench when no task fails.
- Structure audit 2026-12-10 (C2): mypy **strict** on the pure-stdlib subset `flow_engine.{secrets, claims, cost, apiprice}` — `[tool.mypy]` in pyproject.toml, annotations added with no behavior change (921 passed / 6 skipped before and after), new CI job pinned to mypy 1.20.2 (mypy 2.x dropped Python 3.9 targets).
- Structure audit 2026-12-10 (C3): all 12 import cycles in `flow_engine` broken — new leaf module `flow_engine/planbase.py` (`PlanError`, `extract_json`, `repo()`, re-exported by `plan` so the public names are unchanged) plus call-time seams: `engine.set_engine_root` / `engine.set_log_sink` (used by `backup`, `notify`, `sandbox`, `api`), `agents.set_root`, `journal.set_plans_dir`, `interview.set_create`, `engine.set_plan_maintenance`. `tests/test_import_acyclic.py` is the standing guard: the import graph (top-level and lazy imports) must have no strongly connected component of more than one module, and the cut edges stay cut.
- Structure audit 2026-12-10 (C5): `CONSTRAINTS.md` (quality bar, defaults confirmed 2026-12-11), `docs/public-api.md` (46 de-facto public names exercised only by tests — do not rename), and `INSTALL.md` section 7 (runtime SQLite files at the repo root: `intake.sqlite3`, `queue.sqlite3` are engine state; `q.sqlite3` is a bench byproduct).
- Structure audit 2026-12-11 (R1): mypy strict expansion — `result`, `apilog`, `resp`, `notify`, `method` annotated and gated in CI (clean transitive closures); `auditlog`, `cleanup`, `triage` annotated but gated only once `engine.py` itself is strict-clean (they import engine); `engine.user/now/redis` typed. Annotations only, zero runtime change; whole-package mypy error count 1489 -> 1239; pytest 924 passed / 5 skipped before and after.
- Structure audit 2026-12-11 (R2): `flow_engine/plan.py` god module split (1869 -> 1724 lines) into leaf modules `planprompts` (LLM prompt strings), `plantokens` (token budget), `plangit` (git plumbing + repo-scoped lock); `plan.py` re-exports every moved name, so the public surface is unchanged (pytest 924/5 before and after). The runner/store clusters stay in `plan.py`: tests monkeypatch `plan.git/spawn/accept/_kill_group/_mode_lost/create/_publish_version` and the call sites must read those module globals — splitting them further requires migrating test patch targets (deferred, see audit report).
- Structure audit 2026-12-11 (R3): adopted two working files as tracked convention files — `.agent/process_stuck_tasks.py` (process stuck incoming tasks via `engine.execute`, joins the tracked `.agent/` ops scripts) and `tasks/plan.md` (Sprint 3 approved diff plan record, joins tracked `tasks/todo.md`).

- Claims layer (anti-lying) before SHIP: step PASS/FAIL claims rerun at the step commit, `analysis.md` hash checked, one LLM cross-check; an unrun check is NO-GO (`FLOW_CLAIMS`, `FLOW_CLAIMS_USD`).
- `pyproject.toml` declares the Apache-2.0 license.

### Fixed

- `agent-bridge approve` crashed on a real tty ("File or stream is not seekable"): `/dev/tty` is now opened in binary mode (`r+b`, unbuffered) and encoded and decoded by hand in `flow_engine/agentbridge/tty.py`. The old test mocked `open` and missed it; `test_read_tty_real_dev_tty_via_pty` uses a real pty (PR #28).
- `flowexec` workers ended `FAILED_WORKER` (`push: CalledProcessError`) because the `--receive-pack` child of `push_branch` had no `safe.directory` and refused the root-owned staging repo ("dubious ownership"). It now gets `-c safe.directory=<realpath(staging)>` (shlex-quoted); the test only asserts the command carries it, the fix itself was proven in the real demo runs on a host (PR #29).

### Security

- Sandbox: commit and tag signing is off inside bwrap (a copy of the global git config with signing off is bound over it), so sandboxed agents cannot sign as the user and `git commit` no longer fails on the hidden signing key.
- Bench needs the bwrap sandbox (`FLOW_BENCH_UNSANDBOXED=1` opts out) and runs `accept.sh` with a scrubbed environment.
- Bench: corrupt results, trace or manifest files and symlinked component paths now give `bench error` instead of a traceback or an outside-repo read.
- Sub-agents (claude, agy, opencode) no longer inherit environment variables whose names match SECRET_ENV (FLOW_AGENT_ENV_KEEP keeps a name). For claude sub-agents under bwrap, ~/.ssh, ~/.netrc, the opencode auth file and similar secret paths and the engine .env are hidden; agy, opencode and runs without bwrap can still read them.

### Removed

- Loki, Promtail and Grafana (`docker-compose-logging.yml`, `loki/`, `promtail/`, `grafana/`, `install.py --no-central-log`). Logs stay in `logs/flow_engine.log` as JSON lines.
- `legacy/` and its layout test. Git history keeps the files.
- CI matrix cut from 7 legs to 3 (ubuntu 3.12, windows 3.12, ubuntu-22.04 3.9); macOS and 3.10 legs dropped. Dependabot no longer watches pip (no runtime dependencies).
- Dead code removed with reference proof (structure audit 2026-12-10): `flow_engine.cost.sum_tokens` and `flow_engine.bench._denied_at` had zero references anywhere in the repo (code, tests, harness, docs).

## [0.5.0]

### Added

- Closed-loop task engine: Redis queue, `claude -p` worker, scripted gates and Loki/Grafana logs.
- Agentic plan flow with parallel sub-agents in git worktrees, reports and reflection journal.
- `flow-task selftest` and the adoption ladder in `AGENT_SETUP.md`.
