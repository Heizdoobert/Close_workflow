# Quickstart — FLOW_SKILL closed-loop task engine

Five minutes from zero to a running task. Everything below runs on Linux, macOS and Windows with Python 3.10+.

## 1. Install

```bash
git clone https://github.com/Heizdoobert/Close_workflow.git
cd Close_workflow
pip install -e ".[test]"        # or: ./install.sh (Linux/macOS) / .\install.ps1 (Windows)
```

The installer also wires Redis (docker-compose) and the Agent_system memory bridge. `flow-task doctor` tells you what is missing.

## 2. Health check

```bash
flow-task doctor
```

Expected output (abridged):

```
OK   redis        localhost:6379 PING -> PONG
OK   claude       claude CLI present
warn gitleaks     not installed: the secrets gate falls back to the built-in regex scan
models task=haiku default=claude:haiku bench=claude:haiku
```

`OK` = ready. `warn` = usable with a fallback. `FAIL` on a required line = fix before enqueuing.

## 3. Your first task

```bash
flow-task enqueue "summarize README.md" --confirm
# -> task id, e.g. 20261207_123456_1794990203795737631
flow-task status <id>
```

The listener picks the task up, runs it on the configured backend (default: claude haiku), writes the answer to `logs/<id>.md` and the state to Redis `taskstate:<id>`.

Without a listener running, execute inline instead:

```bash
FLOW_EXEC=1 flow-task "summarize README.md"
```

## 4. Your first plan (multi-step, gated)

```bash
flow-task plan "add a slugify module with tests" --model claude-haiku
# -> drafts a plan, prints the steps, status: awaiting_approval
flow-task show <plan>          # read the plan
flow-task approve <plan> --confirm   # freeze by hash, run the steps in parallel worktrees
flow-task where <plan>         # state + next action
flow-task report <plan>        # Việc làm / File / Lý do / Bằng chứng
```

Nothing runs until you approve. The approval freezes the plan by hash: editing `plans/<pid>/plan.json` afterwards makes the runner refuse.

## 5. Prove it works on this machine

```bash
flow-task selftest --confirm
```

Runs the whole plan flow once, for real, in a throwaway git repo (about 0.03 USD): planner, three parallel step agents, review, SHIP. Prints OK/FAIL per check and removes its own plan and repo unless `--keep`.

## Where things live

| What | Where |
| --- | --- |
| Task queue | Redis `task:<id>` (30-day TTL), `taskstate:<id>` |
| Failed tasks | `incoming_tasks/failed/` (triage: `flow-task triage`) |
| Plans | `plans/<pid>/` (plan.json, state.json, journal/, report.md) |
| Logs | `logs/flow_engine.log` (one JSON object per line) |
| Cost per task | `grep '"event": "exec"' logs/flow_engine.log \| jq .cost_usd` |

## Next steps

- [INSTALL.md](../INSTALL.md) — full install, model policy, Agent_system wiring
- [docs/SRS.md](SRS.md) — requirements (open-source direction, Apache-2.0)
- [docs/ARCHITECTURE.md](ARCHITECTURE.md) — module map, state machines
- [docs/harness-dev-guide.md](harness-dev-guide.md) — the bench harness (A-D)