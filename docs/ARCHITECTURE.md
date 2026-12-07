# ARCHITECTURE — FLOW_SKILL / Close_workflow
## Open-source Closed-Loop Task Engine

**Version:** 1.0-draft · **Date:** 2026-12-07 · **Basis:** SRS.md (đã duyệt qua discovery 6 phần)

---

## 1. Tổng quan hệ thống

Closed-loop task engine: task vào (Redis queue hoặc file `incoming_tasks/`), worker AI rẻ chạy, state vào Redis, log JSON vào `logs/`, memory vào Agent_system (SQLite). поверх: agentic plan flow 16 bước với gates, sandbox, budget, bench harness.

```mermaid
flowchart LR
    U[User / CLI flow-task] -->|enqueue| R[(Redis<br/>task:* taskstate:*)]
    U -->|plan create| P[plans/pid/plan.json]
    F[incoming_tasks/*.txt] -->|listener poll| R
    R --> L[listener / runner]
    L --> W[worker backends<br/>claude / agy / opencode / api]
    W -->|gates| G[gate.py: acceptance, constraints,<br/>secrets, blast_radius]
    G -->|pass| M[merge flow/pid branch]
    G -->|fail| J[journal + reflection recipe]
    M --> S[SHIP personas → GO/NO-GO]
    L --> LOG[logs/flow_engine.log JSONL]
    L --> MEM[(Agent_system SQLite memory)]
    S --> RPT[plans/pid/report.md]
```

## 2. Tech stack (hiện trạng, giữ nguyên hướng)
- **Python stdlib core** (requires-python >=3.9), setuptools, pytest (~60 test files, 797 pass).
- **Redis** qua RESP2 socket tự viết (`flow_engine/resp.py`) — không dependency redis-py.
- **SQLite** = Agent_system memory (fastembed vectors + BM25, hybrid RRF).
- **bwrap** sandbox (Linux), **gitleaks** secrets gate (+ regex fallback fail-closed).
- **GitHub Actions** CI: ubuntu+windows, py3.9/3.12, gitleaks job.
- Backends: claude CLI, agy, opencode (key hết hạn 401 — giữ ngoài chain), api HTTP (anthropic/openai/gateway).

## 3. Module map (flow_engine/)

| Module | Vai trò | Trạng thái theo SRS |
|---|---|---|
| `engine.py` | tasks, runner, listener, Redis state | giữ, mở rộng namespace per-user + expired |
| `plan.py` (1475 dòng) | plan flow: create/approve/run/integrate/report | refactor được (SRS: làm mới toàn bộ) |
| `agents.py` | backends + retry/backoff/fallback + budget_exhausted callback | giữ hành vi, mở rộng retry classification cấu hình được |
| `gate.py` | 0-token gates trên diff | giữ + thêm gate test-files-modified (BR-2) |
| `method.py` | 16-step method, prompts, SHIP decide | giữ; SHIP blocking khi security critical (BR/SRS §3.4) |
| `interview.py` | step 1, confidence ≥95 | giữ + timeout N ngày → expired (BR-7) |
| `audit.py` | security + code_verify gates | giữ |
| `secrets.py` | SECRET_PATTERNS, redact, no_secret_env | giữ fail-closed, KHÔNG thêm allowlist (BR-3) |
| `sandbox.py` | bwrap wrap | giữ |
| `bench.py` | harness A-D | giữ |
| `bridge.py` | Agent_system recall/learn | giữ |
| `triage.py` | failed → requeue/dead_letter (MAX_RETRIES=2) | giữ; dead-letter review queue = web UI sau (BR-1) |
| `cleanup.py` | archive plans/logs > N ngày vào tar.gz | **SỬA theo BR-6:** cho phép rm qua cấu hình (mặc định giữ hành vi cũ) |
| `orchestrator.py` | WIP | refactor theo chuẩn open-source |
| `api.py`/`apiclient.py`/`apiprice.py` | HTTP backend, breaker, budget | giữ; hard budget cho API mode (BR-4) |
| `claims.py`/`claims_llm.py` | citation claims check | giữ |
| `journal.py` | reflection journal JSONL | giữ |
| `selftest.py` | smoke test thật | giữ |

## 4. Multi-user (flat model — SRS §2)
- **Không roles, không auth bản đầu.** Namespace Redis per-user: `task:<user>:<id>`, `taskstate:<user>:<id>`; không có user → key cũ (backward compat).
- **Approval per-user:** chỉ owner của plan approve được (HARD GATE giữ nguyên, thêm check user).
- **BYO key:** engine không giữ key user; mỗi process/caller mang credential riêng. Secret env không leak vào acceptance (`no_secret_env`) và sandbox (SECRET_ENV/SECRET_DIRS).
- **Rate limit per-user** (NFR mới): chống spam trên shared instance — cơ chế đề xuất: Redis token bucket per user namespace (chi tiết ở DATABASE_DESIGN §4).
- **Audit log** (NFR mới): append-only JSONL `logs/audit.log` — {ts, user, action, target, result}, redact secrets.

## 5. State machines (chi tiết — SRS §3)
Xem mermaid trong SRS.md §3.1–3.3. Điểm kỹ thuật thêm:
- **expired task:** cần scanner (listener loop hoặc `flow-task triage`) phát hiện key queued quá TTL → ghi `taskstate:<user>:<id>` status=expired thay vì để Redis expire mất tiêu.
- **cancel plan:** kill process group (đã có `agent_pgids` + PR_SET_PDEATHSIG trên Linux), giữ branch `flow/<pid>`.
- **reopen plan:** done → approved, reset resumes, chạy lại integration + SHIP; plan_hash freeze lại.
- **step stuck:** cùng lỗi 3 lần liên tiếp → stuck; tự động retry trong budget, vượt budget → dừng hỏi người.

## 6. Security architecture (giữ + mở rộng)
1. **Sandbox:** bwrap cho claude (read-only `/`, chỉ worktree writable); agy/opencode không wrap (residual đã ghi trong AGENTIC_GAPS.md #2 PARTIAL).
2. **Secrets:** fail-closed regex + gitleaks; redact shapes trước khi gửi review/SHIP; không echo secret.
3. **Env isolation:** acceptance chạy với env đã lọc `*KEY*/*TOKEN*/*SECRET*/*PASSW*/*AUTH*`; SECRET_ENV ẩn trong sandbox.
4. **MỚI:** audit log đầy đủ + rate limit per-user (SRS §6.2).
5. **Approval integrity:** plan_hash freeze; sửa plan.json sau approve → từ chối chạy.

## 7. Deployment
- Docker Compose (Redis, password từ `.env`) + `install.py`/`install.sh`/`install.ps1` cross-OS.
- CI: GitHub Actions (test matrix ubuntu/windows × py3.9/3.12, installer smoke, gitleaks).
- Scale ngang: nhiều listener cùng poll 1 Redis (Redis là shared queue sẵn); không cần thành phần mới ở bản đầu.

## 8. License
- **Apache-2.0** (đổi từ MIT theo SRS §6.4 — quyết định cuối cùng thuộc user). Cần cập nhật: `LICENSE`, `pyproject.toml`, README badge, CONTRIBUTING (DCO/CLA nếu cần).

## 9. Việc cần làm để đạt "hoàn chỉnh" (theo SRS §7)
1. ~~Dọn rác: `pixon_review/` (gitignore — NDA), `a.py b.py c.py debug_test*.py`, `.env.bak-*`.~~ **DONE 2026-12-07** (xóa hẳn theo xác nhận user).
2. ~~LICENSE Apache-2.0 + pyproject + README/CONTRIBUTING.~~ **DONE 2026-12-07** (LICENSE verbatim Apache-2.0, pyproject, test_repo_files, CHANGELOG).
3. Examples: quickstart chạy được (`flow-task doctor`, `selftest`, 1 task thật).
4. 5 test failure pre-existing (claims_end_to_end ×2, decide_rescue_budget, allow_outside) — xử lý riêng, không thuộc audit.
5. Docs: SRS.md (xong), ARCHITECTURE.md (file này), DATABASE_DESIGN.md.