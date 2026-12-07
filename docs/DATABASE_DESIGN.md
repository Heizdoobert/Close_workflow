# DATABASE_DESIGN — FLOW_SKILL / Close_workflow
## Open-source Closed-Loop Task Engine

**Version:** 1.0-draft · **Date:** 2026-12-07 · **Basis:** SRS.md §5 (giữ 3 tầng, KHÔNG thêm Postgres)

---

## 1. Tổng quan lưu trữ (3 tầng — ponytail)

| Tầng | Công nghệ | Nội dung | Source of truth? |
|---|---|---|---|
| Queue tạm | **Redis** (RESP2 socket tự viết, `resp.py`) | `task:*` payload (TTL 30d), `taskstate:*` status/cost/tokens | KHÔNG — mất thì listener giữ task queued, plan sống lại từ JSON |
| Memory | **SQLite** (`~/.agent_system/agent_system.db`, WAL) | semantic insights (FTS5 + vector 384-dim, RRF) | CÓ (cho memory) |
| Plan state | **JSON files** (`plans/<pid>/`) | plan.json, state.json, journal/*.jsonl, STATUS.md, report.md | CÓ (cho plan) |

Nguyên tắc: **Redis chỉ là queue/observability tạm; JSON files + SQLite là nguồn thật.** Redis mất dữ liệu → system không mất việc (task queued được listener giữ; plan resume từ state.json + `flow-task recover`).

## 2. Redis keyspace (schema hiện tại + mở rộng per-user)

### 2.1 Keys hiện tại (giữ nguyên, backward compatible)
| Key | Type | TTL | Nội dung |
|---|---|---|---|
| `task:<id>` | string (JSON payload) | 30 ngày | `{task_id, message, status:"queued", timestamp, ...extra}` |
| `taskstate:<id>` | hash | (theo TTL policy) | `status` (queued/running/done/failed), `error`, `finished`, `started`, `model`, `cost_usd`, `attempts`, token fields |

### 2.2 Mở rộng multi-user (SRS §2.2 — Q2.3 = a)
- Namespace per-user: `task:<user>:<id>`, `taskstate:<user>:<id>`.
- **Không có user** (single-user local, hiện tại) → dùng key cũ y nguyên. User chỉ được set khi có auth/multi-user (bản sau) hoặc qua env `FLOW_USER`.
- Version prefix nếu cần (Q5.5 = a): khi schema đổi, thêm prefix `v2:` — KHÔNG đổi key cũ, viết migration script nếu bắt buộc (chưa cần ở bản đầu).

### 2.3 Trạng thái mới (SRS §3.1)
- `expired`: task queued quá TTL 30 ngày không được pick up → scanner ghi `taskstate` status=expired (Redis key đã expire mất → state ghi vào JSON/audit, không phụ thuộc Redis sống).

## 3. JSON plan files (`plans/<pid>/`)

| File | Nội dung | Ghi chú |
|---|---|---|
| `plan.json` | goal, steps[{id,title,reason,deps,files,kind,acceptance}], base, repo, parent_model | freeze bằng `plan_hash` sau approve; sửa sau approve → từ chối chạy |
| `state.json` | status, steps events, calls (token ledger), tokens, scout, security, verify, agent_pgids, heartbeat | redact secrets trước khi ghi |
| `plan.md` / `STATUS.md` | render người đọc | STATUS.md = state + next action |
| `journal/<sid>.jsonl` | mỗi attempt: redacted | reflection; cùng lỗi 3 lần → stuck |
| `report.md` | Việc làm / File / Lý do / Bằng chứng + token theo vai trò + Độ phủ 16 bước | |
| `wt/<sid>/` | git worktree per step | sandbox bwrap |
| `run.lock` | lock chống 2 runner | `engine.try_lock` |

## 4. SQLite — Agent_system memory (giữ nguyên, không sửa schema)
- `~/.agent_system/agent_system.db` (env `AGENT_SYSTEM_DB_DIR`), WAL, busy_timeout=5000.
- Bảng insights: FTS5 keyword + vector arctic-embed-xs 384-dim, hybrid RRF; merge tự khi cosine ≥0.90.
- Engine chỉ đọc/ghi qua `bridge.py` (recall ≤1.2KB vào prompt; learn sau success). **Không đổi schema** — đó là của repo Agent_system.

## 5. Audit log (MỚI — NFR SRS §6.2)
- `logs/audit.log` — JSONL append-only: `{ts, user, action, target, result, detail}`.
- Action: enqueue, approve, reject, cancel, reopen, retry, triage, cleanup, plan create/run.
- Redact secrets trước khi ghi (dùng `secrets.redact_shapes`). Không ghi value của key.

## 6. Rate limit per-user (MỚI — NFR SRS §6.2)
- Cơ chế đề xuất (bản multi-user): Redis token bucket per user namespace — key `rl:<user>` (INCR + EXPIRE cửa sổ). Engine từ chối enqueue khi vượt N task/phút (N cấu hình).
- Bản đầu (flat, 1 máy): không bắt buộc — để schema sẵn, bật khi shared instance.

## 7. Migration & recovery
- **Redis flush/mất:** không mất việc — task queued được listener giữ khi Redis down (đã có); plan resume từ `state.json` + `flow-task recover` (stale heartbeat, orphan pgids).
- **Schema Redis đổi:** version prefix (`v2:`) + script migrate (chưa cần bản đầu).
- **Cleanup (BR-6):** cho phép rm theo cấu hình — mặc định giữ hành vi cũ (chỉ move vào tar.gz, không rm); bật `FLOW_CLEANUP_RM=1` (hoặc config) thì rm sau khi archive. User tự chịu.

## 8. ERD (logic, không phải DB quan hệ)

```mermaid
erDiagram
    USER ||--o{ TASK : "namespace task:<user>:<id>"
    USER ||--o{ PLAN : "owner approve only"
    TASK ||--|| TASKSTATE : "taskstate:<user>:<id>"
    PLAN ||--o{ STEP : "steps[]"
    PLAN ||--|| PLAN_JSON : "plan.json (hash-frozen)"
    PLAN ||--|| STATE_JSON : "state.json"
    STEP ||--o{ JOURNAL : "journal/<sid>.jsonl"
    PLAN ||--o{ WORKTREE : "wt/<sid> (bwrap)"
    USER ||--o{ AUDIT : "logs/audit.log"
    USER ||--o{ MEMORY : "Agent_system SQLite"
```

## 9. Những gì KHÔNG làm (theo quyết định đã chốt)
- KHÔNG Postgres/DB quan hệ (Q5.1 = giữ 3 tầng).
- KHÔNG auth/roles bản đầu (Q2.2 = d, Q2.1 = flat).
- KHÔNG secrets allowlist (BR-3 = fail-closed).
- KHÔNG giới hạn concurrency per-user/per-repo ở engine (Q3.5).