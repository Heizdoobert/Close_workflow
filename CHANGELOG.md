# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Human confirmation gate (default ON)** — `flow-task enqueue/approve/exec/submit` now refuse to act until the user confirms: pass `--confirm`, answer `y` at the TTY prompt, or (automation only) set `FLOW_ASK_USER=0`. Non-interactive without confirmation = clean error, no tokens spent. MCP tools `flow_task_submit`/`flow_plan_approve` (Agent_system) require `confirmed=true` (set only after the user's explicit OK) and pass `--confirm` to the CLI.
- **Flexible model selection (no hardcoding left)** — the previously hardcoded model defaults are now env/config-overridable: `FLOW_CODE_MODEL` (hands-on work, was `gpt-oss-120b-medium`), `FLOW_GENERAL_MODEL` (planner/review fallback, was `gemini-3.8-flash-low`), `FLOW_AGY_MODEL` (agy default), `FLOW_POLICY=off` (disable the caller-model policy entirely). Exposed in `config.toml [models]` as `code_model`/`general_model`/`agy_model`/`policy`/`ask_user`; `flow-task doctor` prints them. Any model id (e.g. `qwen3.8:27B-256K`) works without code changes.
- Tests: `tests/test_confirm_gate.py` (gate refuse/confirm/typed-answer/env-override) and `tests/test_config_models.py` (config.toml wiring + env-wins + bad-key rejection).
- H0: gates and acceptance run without secrets and in bwrap (claude=False); tests gate timeout from FLOW_GATE_TESTS_TIMEOUT, timeouts reported as `timeout after N s`; accept and tests share FLOW_MAX_AGENTS slots; `bench run` refuses a foreign flow_engine; the three test files are tests/test_h0_*.py.
- `config.toml` (`[models]`: `task`, `default`, `bench`, `backends`, `parent`, `code_model`, `general_model`, `agy_model`, `policy`, `ask_user`) picks the models without env vars; see `config.toml.example`. `FLOW_DEFAULT_BACKEND` is the default chain for plans and the interview. `flow-task doctor` prints the models in effect.
- `LICENSE` (MIT), `SECURITY.md`, `CHANGELOG.md` and `CONTRIBUTING.md`.
- `tests/test_repo_files.py` checks that these files exist and carry their required content.
- `flow-task bench run`, `compare`, `analyze` and `change`: stream-json tool events in `run_claude`, a manifest with 4 fields, and rollback on regression.
- `flow-task bench`: Bash tool events carry `cmd` (the first 120 characters of the command).

### Changed

- `flow-task bench` trace events carry `error` and `denied` from the tool results, so a refused call is no longer mistaken for a real one.
- `flow-task bench run` records `turns` and `denied` per task; `change` takes `--predict none` and `--risk`; `compare` prints cost and turn totals, splits expected and unexpected regressions and warns when a newer run is incomplete.
- `flow-task bench analyze` groups failing tasks by turn, labels refused calls and names a saturated bench when no task fails.

- Claims layer (anti-lying) before SHIP: step PASS/FAIL claims rerun at the step commit, `analysis.md` hash checked, one LLM cross-check; an unrun check is NO-GO (`FLOW_CLAIMS`, `FLOW_CLAIMS_USD`).
- `pyproject.toml` declares the MIT license.

### Security

- Sandbox: commit and tag signing is off inside bwrap (a copy of the global git config with signing off is bound over it), so sandboxed agents cannot sign as the user and `git commit` no longer fails on the hidden signing key.
- Bench needs the bwrap sandbox (`FLOW_BENCH_UNSANDBOXED=1` opts out) and runs `accept.sh` with a scrubbed environment.
- Bench: corrupt results, trace or manifest files and symlinked component paths now give `bench error` instead of a traceback or an outside-repo read.
- Sub-agents (claude, agy, opencode) no longer inherit environment variables whose names match SECRET_ENV (FLOW_AGENT_ENV_KEEP keeps a name). For claude sub-agents under bwrap, ~/.ssh, ~/.netrc, the opencode auth file and similar secret paths and the engine .env are hidden; agy, opencode and runs without bwrap can still read them.

### Removed

- Loki, Promtail and Grafana (`docker-compose-logging.yml`, `loki/`, `promtail/`, `grafana/`, `install.py --no-central-log`). Logs stay in `logs/flow_engine.log` as JSON lines.
- `legacy/` and its layout test. Git history keeps the files.
- CI matrix cut from 7 legs to 3 (ubuntu 3.12, windows 3.12, ubuntu-22.04 3.9); macOS and 3.10 legs dropped. Dependabot no longer watches pip (no runtime dependencies).

## [0.5.0]

### Added

- Closed-loop task engine: Redis queue, `claude -p` worker, scripted gates and Loki/Grafana logs.
- Agentic plan flow with parallel sub-agents in git worktrees, reports and reflection journal.
- `flow-task selftest` and the adoption ladder in `AGENT_SETUP.md`.
