# FLOW_SKILL: closed-loop task engine

Drop a task, a cheap Claude worker runs it, state goes to Redis, logs go to `logs/flow_engine.log` (JSON lines), and [Agent_system](../Agent_system) gives it memory. Linux, macOS, Windows. **Install: [INSTALL.md](INSTALL.md).** Agent? Read [AGENT_SETUP.md](AGENT_SETUP.md): it installs and wires everything with no manual step.

```
flow-task enqueue "task text"  ->  Redis task:<id>  ->  listener  ->  claude -p (haiku, read-only, ~7k tokens)
                                                                          -> gates (FLOW_GATE=1) -> retry with gate output
                                                                          -> taskstate:<id>, logs/flow_engine.log
```

## Layout
- `flow_engine/` stdlib Python core: `resp.py` (Redis client), `engine.py` (tasks, runner, listener), `gate.py` (0-token gates), `bridge.py` (Agent_system recall/learn), `cli.py` (`flow-task`).
- `flow_engine/sandbox.py` pluggable OS sandbox: `bwrap` (bubblewrap) or `kiri` (local container image via `FLOW_KIRI_IMAGE`). Selected by `FLOW_SANDBOX` / `config.toml [models] sandbox`. No usable backend → runs unsandboxed with the `escaping_paths` post-check as the only write guard.
- `flow_engine/backend_config.py` + `backend_defaults.json` packaged model defaults: `config.toml [models]` keys map to `FLOW_*` env vars (empty value = use packaged default). Real env vars win over `.env`, which wins over `config.toml`.
- `install.py` + `install.sh` / `install.ps1` cross-OS installer. `run_task.sh`, `listener.sh` are shims kept for existing `/usr/local/bin/flow-task` and units.
- `docker-compose.yml` Redis (password from `.env`).
- `tests/` pytest with a fake Redis: `pip install -e . pytest && pytest`. `flow-task selftest` runs the real plan flow once in a throwaway repo (about 0.03 USD).

## Use
```bash
flow-task doctor
flow-task enqueue "summarize README.md" --confirm   # a file dropped into incoming_tasks/ by hand is refused
flow-task status <id>                        # status, cost, tokens, result
```
New here? Start with [examples/quickstart.md](examples/quickstart.md) — install to first plan in five minutes.
Task ids and state: Redis `task:<id>` (queued payload, 30-day TTL) and `taskstate:<id>` (status running/done/failed, cost, tokens, attempts, result). Failed files go to `incoming_tasks/failed/`.

## Configuration (`config.toml`)
Copy `config.toml.example` next to the engine and edit. All keys are optional; empty means "use the packaged default or the env var". Order of precedence: real env var → `.env` → `config.toml`.
- `[models]` — model chains per role: `task`, `default`, `bench`, `backends`, `parent`, plus the flexible keys (`code_model`, `general_model`, `agy_model`, `policy`, `ask_user`, `confirm_model`) and the sandbox keys (`sandbox` = auto/bwrap/kiri/none, `kiri_image`).
- `[routing]` — per-task model routes (planning, coding, math, …); env override `FLOW_ROUTE_<TASK>`.
- Backend spec syntax: `claude:<model>`, `agy:<model-id>`, `opencode[:provider/model]`, `api:<provider>/<model>`. Suffix `!` pins a model (never falls back), `+` retries it longer before falling back.

## Logs
`logs/flow_engine.log`, one JSON object per line. Cost per task: `grep '"event": "exec"' logs/flow_engine.log | jq .cost_usd`. A plan's state: `flow-task where <plan>`.

Settings and the Agent_system wiring are in [INSTALL.md](INSTALL.md).

Tài liệu tiếng Việt: [docs/TONG_QUAN_HE_THONG.md](docs/TONG_QUAN_HE_THONG.md) — tổng quan hệ thống, lệnh cơ bản, troubleshooting.

Quy trình chất lượng (bắt buộc cho mọi thay đổi): [CONSTRAINTS.md](CONSTRAINTS.md) · surface public API được test giữ: [docs/public-api.md](docs/public-api.md)


### Looking up older task IDs

`flow-task status <id>` keeps the existing JSON format. The worker saves task status in
`FLOW_HOME/intake.sqlite3` before updating Redis. Looking up an older ID also preserves
any state still available in Redis. Existing plan IDs continue to resolve from the plan files.

To recover terminal task records from an older execution log, run
`flow-task import-history logs/flow_engine.log`. The command reports matching and skipped
lines and can be repeated. Use a trusted log belonging to your instance. Historical records
without a user tag are attributed to the default namespace, so use an isolated single-user
log for these records. Imported rows include their source and timestamp. An expired ID with
no surviving evidence cannot be reconstructed.

### Review a versioned implementation plan

For a stored task (or a queued inspection that has finished), run
`flow-task plan "fix the reported issue" --task TASK_ID`. Use the same task ID
when asking for a revised draft. Each draft gets its own plan ID. The latest
draft and its review hash appear in `flow-task status TASK_ID`. Inspect the
proposal with `flow-task show PLAN_ID` and approve the reviewed version with
`flow-task approve PLAN_ID --hash REVIEW_HASH --confirm`.

A replacement can supersede a draft awaiting approval. Old plan IDs remain
queryable. If the proposal changes on disk, request a new draft before
approving. Existing standalone plans keep their original approval command.
