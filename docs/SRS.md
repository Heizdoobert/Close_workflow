# SRS — Software Requirements Specification
## FLOW_SKILL / Close_workflow — Open-source Closed-Loop Task Engine

**Version:** 1.0-draft · **Date:** 2026-12-07 · **Status:** ĐÃ DUYỆT QUA INTERACTIVE DISCOVERY (6 phần)
**Author:** Principal Solution Architect & Senior BA (Pixi) · **Final decision:** User (Huy)

---

## 1. Vision & Scope (Part 1 — đã chốt)

### 1.1 Mục tiêu kinh doanh
Đưa Close_workflow từ **công cụ cá nhân của Huy** (1 Redis local, 1 người dùng) thành **open-source product công khai** — ai cũng cài được, tự vận hành instance của mình.

### 1.2 Phạm vi bản public (deliverable hiện tại)
- Bộ tài liệu chuẩn: SRS (file này), ARCHITECTURE, DATABASE_DESIGN.
- Dọn rác repo (file debug, `.env.bak-*`, `pixon_review/`).
- Chuẩn bị repo public: LICENSE, CONTRIBUTING, examples, CI.

### 1.3 Roadmap mở rộng (ghi vào SRS, CHƯA làm ở bản đầu)
| Mở rộng | Ghi chú |
|---|---|
| Web UI / dashboard | Giám sát task-plan, dead-letter review queue |
| Multi-user / multi-tenant | Flat model (xem §3), namespace per-user |
| Scheduling / cron | Task định kỳ |
| Reporting & metrics | Chi phí, token, success rate |

### 1.4 Ranh giới giữ / xây lại
**Quyết định: LÀM MỚI TOÀN BỘ theo chuẩn open-source** (CI, docs, examples, license). Không đóng băng module nào cả; code hiện có là baseline hành vi, refactor được khi cần nhưng không phá vỡ hợp đồng đã chốt trong tài liệu này.

### 1.5 Xử lý tài liệu nội bộ (NDA)
- `pixon_review/` (code Airtest game-test nội bộ PixOn: build 1285, version 2.26/2.27, Royal Pass, Piggy...) **PHẢI BỊ LOẠI KHỎI REPO PUBLIC**. Hiện là untracked → thêm vào `.gitignore`, không bao giờ commit. (Đã xác nhận: chưa từng vào git history.) **ĐÃ THỰC HIỆN 2026-12-07: xóa hẳn theo yêu cầu user.**
- `.env`, `.env.bak-*`, `logs/`, `plans/`, `incoming_tasks/`, `harness/runs/` — dữ liệu runtime, không publish.

---

## 2. Actors & RBAC (Part 2 — đã chốt)

### 2.1 Mô hình: FLAT (không phân quyền trong instance)
- **Không có vai trò** (roles) trong bản đầu. Mỗi người dùng instance của mình; "multi-user" = nhiều người dùng chung 1 Redis với namespace per-user, hoặc mỗi người tự chạy instance riêng.
- **Không cần auth cho bản đầu** (Q2.2 = d): multi-process trên 1 máy. Auth (GitHub OAuth / API key) là việc của bản sau — ghi vào roadmap, không thiết kế chi tiết ở đây.

### 2.2 Cách ly dữ liệu: Redis chung + namespace per-user (Q2.3 = a)
- Key hiện tại `task:<id>`, `taskstate:<id>` → mở rộng thành `task:<user>:<id>`, `taskstate:<user>:<id>` (giữ schema cũ làm mặc định khi không có user → backward compatible).
- User A **không** nhìn thấy task/plan/log/cost của user B trên cùng instance (logger và status commands lọc theo user).

### 2.3 Approval authority: chỉ owner của plan (Q2.4 = a)
- HARD GATE per-user: chỉ người tạo plan được `flow-task approve` plan đó. Không có admin override trong bản đầu.

### 2.4 Cost attribution: BYO key (Q2.5 = a)
- Mỗi user tự mang API key / CLI credential của mình. Engine chỉ route, **không giữ key của user**, không metering, không budget chung.
- Anonymous/external user: không giới hạn ở tầng engine (BYO key = tự chịu). Rate limit per-user là NFR (§6), không phải RBAC.

---

## 3. Core Flows & State Machines (Part 3 — đã chốt)

### 3.1 Task lifecycle
```mermaid
stateDiagram-v2
    [*] --> queued: enqueue / incoming_tasks file
    queued --> running: listener picks up
    running --> done: execute ok
    running --> failed: crash / error
    failed --> queued: triage requeue (retry_count < 2)
    failed --> dead_letter: retry_count >= 2 (NEEDS_HUMAN)
    queued --> expired: TTL 30 ngày hết hạn (MỚI)
    dead_letter --> [*]: review queue xử lý (web UI sau)
    done --> [*]
    expired --> [*]
```
- **MỚI — trạng thái `expired`:** task queued quá TTL 30 ngày không được pick up → chuyển thành `expired` (trạng thái rõ ràng, không "mất tích" im lặng). Cần cơ chế phát hiện (listener/quét định kỳ đánh dấu key hết hạn thành expired thay vì để Redis xóa mất tiêu).

### 3.2 Plan lifecycle
```mermaid
stateDiagram-v2
    [*] --> awaiting_approval: plan create
    awaiting_approval --> approved: approve (hash freeze)
    awaiting_approval --> rejected: reject
    awaiting_approval --> expired: N ngày không confirm (MỚI)
    approved --> running: runner start
    running --> done: all steps ok + integrate
    running --> partial: some steps failed
    running --> failed: setup error / max resumes
    running --> cancelled: user cancel (MỚI)
    partial --> approved: retry (chỉ step failed)
    failed --> approved: retry
    done --> approved: reopen (MỚI)
    cancelled --> [*]
    expired --> [*]
```
- **MỚI — `cancel`:** hủy plan đang running (kill process group, giữ branch `flow/<pid>`).
- **MỚI — `reopen`:** plan đã `done` chạy lại được (về `approved`, chạy integration/SHIP lại).
- **GIỮ hash-lock:** sửa `plan.json` sau approve → từ chối chạy (hash mismatch). Không đổi.

### 3.3 Step lifecycle
```mermaid
stateDiagram-v2
    [*] --> queued: plan approved
    queued --> running: deps satisfied
    running --> done: acceptance + gates pass
    running --> failed: acceptance/gates fail
    failed --> running: retry (reflection recipe)
    running --> stuck: cùng lỗi 3 lần liên tiếp
    done --> [*]
    stuck --> [*]: cần người / vượt budget
```
- **Chính sách tự động (Q3.3):** tự động hoàn toàn **trong budget**; **vượt budget → dừng, hỏi người**. Budget = `FLOW_PLAN_MAX_TOKENS` (billable tokens/plan).

### 3.4 SHIP decision (Q3.4)
- **Blocking khi security-auditor báo critical** → NO-GO thì KHÔNG merge/push, phải override bằng flag tường minh.
- Các finding còn lại (high/medium/low từ code-reviewer/test-engineer, unfinished steps, persona not_run) → **advisory** như hiện tại.

### 3.5 Concurrency (Q3.5)
- **Không giới hạn** per-user hay per-repo ở tầng engine. Mỗi user tự chịu (BYO key). 2 user cùng chạy plan trên cùng 1 repo: chỉ warning overlap (như hiện tại), merge conflict là trách nhiệm của họ.

---

## 4. Business Rules & Edge Cases (Part 4 — đã chốt)

| # | Quy tắc | Quyết định |
|---|---|---|
| BR-1 | **Dead-letter** (task lỗi ≥2 lần → NEEDS_HUMAN, không auto-retry) | Cần **hàng đợi review riêng** (web UI sau này). Bản đầu: dead_letter/ là kho tạm, user tự xem. |
| BR-2 | **Acceptance integrity** (agent sửa test trong worktree của nó) | **Cả hai:** chạy acceptance trên worktree + đối chiếu test files không bị sửa (gate mới: test file bị modify → fail hoặc cảnh báo hard). |
| BR-3 | **Secrets false positive** (regex fail-closed báo nhầm) | **Không cần allowlist.** Fail-closed; user tự sửa code của họ. |
| BR-4 | **Budget overshoot** (CLI call không cappable giữa call) | **Hard cho API mode** (cappable qua `Opts.token_cap`), **soft cho CLI** (cảnh báo, không chặn). |
| BR-5 | **Retry classification** (transient vs permanent) | **User cấu hình được**: backend nào transient, backend nào permanent (env/config, mở rộng ngoài regex TRANSIENT sẵn có). |
| BR-6 | **Cleanup retention** | **Cho phép rm theo cấu hình** (user tự chịu). ⚠️ Đây là THAY ĐỔI CÓ CHỦ Ý so với cam kết "không bao giờ rm" hiện tại của `cleanup.py` — tài liệu này là chuẩn mới; code phải cập nhật theo (flag cấu hình, mặc định giữ hành vi cũ an toàn). |
| BR-7 | **Interview/confirm timeout** | Plan `awaiting_approval` quá **N ngày không confirm → `expired`** (hủy). N cấu hình được (đề xuất mặc định 14 ngày — user chốt con số). |

---

## 5. Data & Integrations (Part 5 — đã chốt)

### 5.1 Database: GIỮ 3 TẦNG (ponytail)
- **Redis** = queue tạm (task payload, taskstate). Schema giữ nguyên `task:<id>` / `taskstate:<id>` + version prefix nếu cần (Q5.5 = a).
- **SQLite** (Agent_system memory) = semantic memory.
- **JSON files** (`plans/<pid>/plan.json`, `state.json`, `journal/*.jsonl`) = source of truth của plan.
- **KHÔNG** thêm Postgres/DB quan hệ. Redis mất → system sống lại được vì source of truth là JSON/SQLite (Redis chỉ là queue tạm; listener giữ task queued khi Redis down — đã có sẵn).

### 5.2 Integrations bên thứ 3 (Q5.2 — chọn cả 4, nhưng theo thứ tự ưu tiên)
1. **LLM providers** (claude/agy/opencode/api) — giữ nguyên, đã có.
2. **GitHub** (PR/issue/comment từ plan) — roadmap.
3. **Notification** (email/Telegram/Slack/webhook khi task done/failed) — roadmap; bản đầu: poll + webhook (Q5.4).
4. **Storage ngoài** (S3/GCS artifacts) — roadmap.

### 5.3 Public API surface (Q5.3)
- **CLI (`flow-task`) là giao diện chính.** REST API chỉ cho web UI/multi-user sau này — không phải hợp đồng công khai của bản đầu.

### 5.4 Notification (Q5.4)
- **Poll + webhook đều có:** `flow-task status` (poll) + webhook/notify per-user khi task done/failed (cấu hình per-user).

---

## 6. NFRs & Deployment (Part 6 — đã chốt)

### 6.1 Performance / Scale (Q6.2)
- **Cần scale ngang:** nhiều listener, queue shared (Redis đã là shared queue — giữ). Engine vẫn stdlib Python, không dependency nặng. Target cụ thể (N task/giờ, N user song song): **chưa chốt số — cần đo benchmark trước khi cam kết SLA.**

### 6.2 Security (Q6.2 — chọn cả 3)
- **Giữ nguyên mô hình hiện tại:** bwrap sandbox, secrets fail-closed, `no_secret_env` cho acceptance, SECRET_PATTERNS.
- **MỚI — Audit log đầy đủ:** mọi hành động (ai làm, khi nào, action gì) — append-only, redact secrets.
- **MỚI — Rate limit per-user:** chống spam/abuse trên shared instance.

### 6.3 Deployment (Q6.4)
- **Giữ nguyên:** Docker Compose (Redis) + `install.sh`/`install.ps1`/`install.py` + CI GitHub Actions (ubuntu+windows, py3.9/3.12, gitleaks).
- Không thêm K8s/Helm/one-click deploy ở bản đầu.

### 6.4 License (Q6.5)
- **ĐỔI TỪ MIT SANG APACHE-2.0** (patent grant — phù hợp open-source product có contributor). ⚠️ Hành động cần làm: thay `LICENSE`, cập nhật `pyproject.toml` (`license = {text = "Apache-2.0"}`), ghi chú trong README/CONTRIBUTING. (User đã chọn; nếu đổi ý sang BUSL/source-available thì báo lại — đó là quyết định cuối cùng của user.)

---

## 7. Acceptance criteria cho bản public (tóm tắt)
1. Repo không chứa `pixon_review/`, `.env*`, file debug (`a.py`, `b.py`, `c.py`, `debug_test*.py`).
2. `LICENSE` = Apache-2.0; `pyproject.toml` khớp.
3. `CONTRIBUTING.md`, examples chạy được (`flow-task selftest`, `flow-task doctor`).
4. Test suite xanh (hiện 797 passed / 5 failed pre-existing — 5 failure này cần xử lý riêng, không thuộc audit này).
5. Tài liệu: SRS (file này), ARCHITECTURE.md, DATABASE_DESIGN.md trong `docs/`.

## 8. Quyết định mở (còn treo — user chốt sau)
- [ ] N ngày timeout cho plan `expired` (đề xuất 14).
- [ ] Số liệu target cho scale ngang (task/giờ, user song song) — cần benchmark.
- [ ] Chi tiết auth bản sau (GitHub OAuth vs API key) — roadmap, không chặn bản đầu.
- [x] Xác nhận chính thức đổi LICENSE MIT → Apache-2.0. (Đã thực hiện 2026-12-07: LICENSE = Apache-2.0 verbatim, pyproject.toml cập nhật, test_repo_files.py cập nhật, CHANGELOG ghi nhận.)