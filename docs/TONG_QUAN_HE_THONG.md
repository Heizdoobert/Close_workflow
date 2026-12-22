# Close_workflow — Tổng quan hệ thống

Phiên bản 0.5.0 · 2026-12-11 · Dành cho mọi người dùng: hệ thống là gì, chạy thế nào, lệnh cơ bản, khắc phục sự cố.
Tài liệu chuyên sâu: [ARCHITECTURE.md](ARCHITECTURE.md) (kiến trúc thực thi), [SRS.md](SRS.md) (yêu cầu), [../examples/quickstart.md](../examples/quickstart.md) (cài đặt 5 phút).

## Đọc 3 phút — 8 điều nhớ nhất

1. Close_workflow (tên cũ: FLOW_SKILL) là **closed-loop task engine**: bạn đưa việc vào, worker chạy, trạng thái được lưu, kết quả và chi phí được ghi log. Engine là Python stdlib, chạy được Linux/macOS/Windows, yêu cầu Python 3.10+.
2. Có **2 chế độ làm việc**: task đơn (`enqueue` → listener → worker → `status`) và plan nhiều bước (16 bước, **bắt buộc người duyệt**).
3. **Không có gì chạy cho đến khi bạn duyệt plan**: `flow-task approve` đóng băng plan bằng hash; sửa `plan.json` sau khi duyệt làm runner từ chối chạy.
4. Mọi thao tác qua một lệnh duy nhất: `flow-task`. Bắt đầu bằng `flow-task doctor`.
5. Thứ tự ưu tiên cấu hình: **env thật > `.env` > `config.toml`**. Đổi model = sửa `config.toml` `[models].backends`, không hard-code chain vào `.env` (dòng cũ trong `.env` sẽ che `config.toml` vĩnh viễn).
6. Chi phí đo bằng token; ngân sách đặt qua `FLOW_PLAN_MAX_TOKENS` / `FLOW_MAX_USD`; nâng trần chi tiêu cần lý do: `flow-task budget <task_id> --raise USD --reason "..."`.
7. **Secrets fail-closed**: gate secrets chặn step chứa key (gitleaks, hoặc regex scan tích hợp khi thiếu gitleaks). Không bao giờ in/ghi token, API key, password ra chat, log, file hay artifact.
8. `plans/` **không bao giờ tự xóa**. Lệnh dọn dẹp chỉ xóa worktree và branch `flowstep/*` của plan đã xong, không đụng plan đang chạy.

## Cách đọc tài liệu này

| Bạn đang gặp tình huống | Đọc mục |
|---|---|
| Mới hoàn toàn, cần biết hệ thống làm gì | Mục 1–2 |
| Cần chạy việc ngay | Mục 5 (bảng lệnh) + [quickstart](../examples/quickstart.md) |
| Cần hiểu pipeline plan 16 bước, gates, SHIP | Mục 2.2–2.3 |
| Cần đổi model / kiểm soát chi phí | Mục 6 |
| Hệ thống có vấn đề | Mục 7–8 |
| Không hiểu thuật ngữ | Mục 10 (glossary) |

## 1. Hệ thống là gì

Close_workflow là **engine giao việc khép kín** (closed-loop): việc đi vào một đầu, ra một đầu có bằng chứng — SHA commit, PR, chi phí token, kết quả kiểm thử.

Hình dung một dây chuyền sản xuất có trạm kiểm tra chất lượng:

- **Bạn (owner)** đặt hàng: đưa việc vào bằng một lệnh.
- **Listener** là người nhận việc duy nhất (chạy nền, một instance, khóa file chống nhân đôi).
- **Worker** (model được cấu hình) là người làm: viết code, sửa lỗi, trả lời.
- **Gates** là trạm QC: mỗi bước làm xong phải qua kiểm tra bảo mật, kiểm tra code, acceptance command trước khi được ghi nhận.
- **Bạn duyệt** (HARD GATE): plan không chạy khi chưa approve; SHIP cho kết quả GO/NO-GO (advisory — không tự merge).

Điểm khác biệt so với "nhắn cho AI làm hộ": mọi việc đều có **vết logs** (`logs/flow_engine.log`, mỗi dòng một JSON object), **sổ cái token** (ledger trong `state.json`), **reflection journal** (thất bại → ghi recipe để lần sau không lặp lại), và **ngân sách** chặn chi tiêu vô hạn.

## 2. Hệ thống chạy thế nào

### 2.1 Chế độ task đơn

```
flow-task enqueue "<nội dung>" --confirm
        │
        ▼
Redis task:<id> (TTL 30 ngày)  ──►  listener (single lock)
        │                                │
        │                                ▼
        │                        worker (backend chain đã cấu hình)
        │                                │
        │                     gates (FLOW_GATE=1) → retry kèm output gate
        │                                │
        ▼                                ▼
flow-task status <id>  ◄──  taskstate:<id> + logs/<id>.md + logs/flow_engine.log
```

- `enqueue` = lưu + xếp hàng cho listener. Lệnh `flow-task "<msg>"` (không có subcommand) chỉ **STORE** — không có listener chạy thì task nằm mãi `queued` là hành vi đúng, không phải lỗi.
- Không muốn chờ listener: chạy inline `FLOW_EXEC=1 flow-task "<msg>"`.
- Task fail → file chuyển vào `incoming_tasks/failed/`, phân loại bằng `flow-task triage`.
- Worker chạy trong **thư mục của caller** (`FLOW_WORKDIR`, nếu không thì cwd lúc gọi `flow-task`) — task không tự chạy trong bản engine.

### 2.2 Chế độ plan — pipeline 16 bước

Dành cho việc tính năng/sửa lỗi lớn. Luồng: `plan` → duyệt → chạy song song trong git worktree → gates → integration → review → SHIP.

| Bước | Tên | Ai làm | Ghi chú |
|---|---|---|---|
| 1 | Interview | Agent hỏi bạn từng câu | Dừng khi confidence ≥ 95; theo dõi 7 mục: who, why, impact, success, constraints, non_goals, risks |
| 2–7 | Research / Why / How / Fix / Blast radius / Spec | Planner | Planner phải trả block `analysis`; research trích dẫn file có thật ở base commit |
| 8 | Plan | Planner | Draft plan, trạng thái `awaiting_approval` |
| — | **DUYỆT (bạn)** | Owner | `flow-task approve <plan> [--hash H] --confirm` — đóng băng plan bằng hash |
| 9 | Build | Step agents song song | Mỗi step một git worktree `flowstep/<plan>/<step>` |
| 10 | Test | Step agents + acceptance | Acceptance command không được là lệnh luôn-true (`true`, `|| true`...) — engine từ chối |
| 11 | Security hardening | Gate `security` | eval/exec, shell=True, pickle, TLS verify off, SQL nối chuỗi... |
| 12 | Review | Agent đọc diff đã merge | Advisory; findings về file ngoài diff bị bỏ |
| 13 | Simplify | Agent | Advisory |
| 14 | Code-verify | Gate `code_verify` | Stub function, test không có assert, debugger, citation `file:line` phải có thật |
| 15 | Report | Engine | `plans/<pid>/report.md`: Việc làm / File / Lý do / Bằng chứng + bảng "Độ phủ 16 bước" |
| 16 | SHIP | 3 persona chạy song song | code-reviewer, security-auditor, test-engineer → GO/NO-GO (advisory) |

Quy tắc SHIP (`method.decide`, quyết định bằng code, không phải cảm hứng model):
- Finding **critical** (hoặc **high** từ security-auditor) → NO-GO. Severity lạ tính là critical.
- Step chưa xong, integration fail, persona không chạy → NO-GO.
- Change ≤ 2 file và < 50 dòng, không đụng auth/payment/data/config → bỏ qua fan-out 3 persona (đường tắt cho change nhỏ).
- Rollback plan luôn được viết. Quyết định SHIP **advisory**: không tự đổi trạng thái plan, không tự merge gì.

### 2.3 Duyệt plan và các trạng thái

- `flow-task plans` — liệt kê plan; `flow-task show <plan>` — đọc; `flow-task where <plan>` — trạng thái + hành động tiếp theo (mặc định: plan mới nhất của repo hiện tại).
- Approve đóng băng plan bằng hash: sửa `plans/<pid>/plan.json` sau khi duyệt → runner từ chối. Muốn đổi nội dung: tạo draft mới (`plan --task TASK_ID`), old plan bị superseded nhưng vẫn tra cứu được.
- Plan `awaiting_approval` quá `FLOW_PLAN_EXPIRE_DAYS` (mặc định 14 ngày) → `flow-task expire` đánh dấu expired.
- Plan đang chạy mà runner chết → `flow-task recover` (tìm plan có heartbeat cũ, không có lock/pid sống, resume và giết các process group mồ côi). Sau `FLOW_MAX_RESUMES` (10) lần respawn plan bị đánh dấu failed.
- Nhiều plan cùng repo: mỗi plan isolated (id, worktree, branch `flow/<pid>` riêng); 2 plan đụng cùng file thì chỉ conflict lúc merge.

## 3. Thành phần chính

| Module | Vai trò |
|---|---|
| `flow_engine/cli.py` | Entry point `flow-task` — toàn bộ lệnh trong mục 5 |
| `flow_engine/engine.py` | Task, runner, listener, thực thi task đơn |
| `flow_engine/plan.py` | Plan: draft, approve, worktree, merge, acceptance (module lớn nhất, ~1.9k dòng) |
| `flow_engine/method.py` | Pipeline 16 bước, SHIP personas, bảng độ phủ |
| `flow_engine/agents.py` | Backend chain: claude / agy / opencode / ollama, retry, pinned model |
| `flow_engine/gate.py` | Gates 0-token: security, code_verify, acceptance, blast_radius, constraints |
| `flow_engine/audit.py` | Security hardening + code-verify (0 token), kiểm tra citation `file:line` trong Markdown |
| `flow_engine/secrets.py` | Secret patterns, redaction shapes, fail-closed |
| `flow_engine/sandbox.py` | Sandbox OS pluggable: bwrap (bubblewrap) hoặc kiri; không có → chạy không sandbox, chỉ có post-check `escaping_paths` |
| `flow_engine/bench.py` | Harness bench A–D: `bench run/compare/analyze/change` |
| `flow_engine/interview.py` | Interview step 1: hỏi từng câu đến confidence ≥ 95 |
| `flow_engine/cost.py`, `apiprice.py` | Đếm token, bảng giá, ledger |
| `flow_engine/queue_store.py`, `resp.py` | Queue Redis (RESP2) + docker-compose |
| `flow_engine/bridge.py` | Nối memory Agent_system (recall trước khi chạy, index sau khi xong) |
| `flow_engine/doctor_api.py` | `flow-task doctor` |
| `flow_engine/plan.py` (recover) | Resume plan chết, giết orphan agent group |

## 4. Dữ liệu nằm ở đâu

| Thứ | Ở đâu |
|---|---|
| Queue task | Redis `task:<id>` (TTL 30 ngày), `taskstate:<id>` (status/cost/tokens/attempts/result) |
| Task fail | `incoming_tasks/failed/` |
| Plan | `plans/<pid>/`: `plan.json`, `state.json` (calls, tokens, scout, security, verify), `journal/<sid>.jsonl`, `report.md`, `STATUS.md` |
| Log | `logs/flow_engine.log` — mỗi dòng một JSON object; audit credential: `logs/audit.log` (chỉ key_type, không giá trị) |
| Chi phí task | `grep '"event": "exec"' logs/flow_engine.log \| jq .cost_usd` |
| Worktree step | `flowstep/<plan>/<step>` (branch cùng tên); branch kết quả `flow/<pid>` |
| Backup | `flow-task backup` → snapshot store bền vào backup root (mặc định mỗi 10 task, listener tự làm) |
| Cấu hình | `config.toml` (copy từ `config.toml.example`), `.env`, env thật — ưu tiên: env thật > `.env` > `config.toml` |

## 5. Thư viện lệnh

| Bạn muốn… | Lệnh |
|---|---|
| Kiểm tra sức khỏe hệ thống | `flow-task doctor` |
| Đưa việc vào (có listener) | `flow-task enqueue "<msg>" --confirm` |
| Chạy ngay không cần listener | `FLOW_EXEC=1 flow-task "<msg>"` |
| Xem trạng thái task | `flow-task status <id>` |
| Draft plan cho việc lớn | `flow-task plan "<goal>" [--model ID] [--brief FILE --confirmed]` |
| Hỏi làm rõ trước khi plan | `flow-task interview "<goal>"` (terminal) / `interview-step` (JSON, cho agent) |
| Liệt kê / đọc plan | `flow-task plans [--status S]` · `flow-task show <plan>` |
| Duyệt plan | `flow-task approve <plan> [--hash REVIEW_HASH] --confirm` |
| Trạng thái + việc tiếp theo | `flow-task where [<plan>]` |
| Báo cáo bàn giao | `flow-task report <plan>` |
| Retry / reject / cancel / reopen | `flow-task retry\|reject\|cancel\|reopen <plan>` |
| Tìm lý do task bị chặn | `flow-task diagnose <task_id>` |
| Resume plan chết | `flow-task recover` |
| Phân loại task fail | `flow-task triage [--apply]` |
| Xem/nâng ngân sách task | `flow-task budget <task_id> [--raise USD --reason "..."]` |
| Dọn worktree plan đã xong | `flow-task clean [--older-than DAYS] [--result-branches]` |
| Archive log/plan cũ | `flow-task cleanup [--older-than DAYS] [--apply]` |
| Đánh dấu plan quá hạn | `flow-task expire` |
| Backup | `flow-task backup [--verify SNAP]` |
| Test kênh notification | `flow-task notify <status> [detail]` |
| Gợi ý routing model | `flow-task route "<task description>"` |
| Import record lịch sử từ log | `flow-task import-history logs/flow_engine.log` |
| Bench harness | `flow-task bench run \| compare \| analyze \| change` |
| Tự kiểm tra end-to-end | `flow-task selftest` (~0.03 USD, repo throwaway) |
| Gate một thư mục | `flow-task gate [dir]` |
| Chạy listener foreground | `flow-task listen` |

## 6. Model và chi phí

### 6.1 Backend chain

Cú pháp: `claude:<model>`, `agy:<model-id>`, `opencode[:provider/model]`, `api:<provider>/<model>`, ollama (qua AHE proxy).
- Hậu tố `!` = **pin** model (không bao giờ fallback sang backend khác).
- Hậu tố `+` = retry lâu hơn trước khi fallback.
- 503/429/timeout: backoff retry rồi chuyển backend kế tiếp; circuit breaker per-backend dừng endpoint chết.
- `api:` chỉ phục vụ call `prompt_only` (review, SHIP personas, interview) — planner/map/scout/steps cần tool loop nên phải qua backend CLI.

### 6.2 Cấu hình ở đâu

- `config.toml` `[models]`: `task`, `default`, `bench`, `backends`, `parent` + các key linh hoạt. Key trống = dùng default đóng gói.
- **Pitfall đã gặp**: dòng `FLOW_BACKENDS`/`FLOW_CODE_BACKENDS`/`FLOW_EXPLORER_BACKENDS` còn sót trong `.env` sẽ **shadow `config.toml` vĩnh viễn** (load_env setdefault chạy trước). Muốn `config.toml` quyết định → comment các dòng đó trong `.env`.
- systemd drop-in (`~/.config/systemd/user/flow-listener.service.d/*.conf`) đặt env **trước** `.env` và thắng tất cả. Sửa unit/drop-in xong phải `systemctl --user daemon-reload` trước khi restart, không thì restart áp definition cũ.
- `--model` của task/plan chỉ là ghi nhận — bị IGNORE khi `FLOW_BACKENDS` đã set.
- Verify chain đang hiệu lực: `flow-task doctor` → dòng `models ... backends=`.

### 6.3 Ngân sách

- `FLOW_PLAN_MAX_TOKENS`: trần token billable cho một plan (0 = tắt). Billable = fresh input + cache write + output + thinking; `FLOW_BUDGET_CACHE_READ=1` cộng thêm cache read.
- `FLOW_MAX_USD`: trần per-attempt cho task đơn.
- `flow-task budget <task_id> --raise USD --reason "..."`: nâng trần per-task, ghi vào bảng approval (actor, scope, timestamp). Attempt đang chạy dở lúc chạm trần vẫn được quyết toán vào spend.
- Model không có giá (`FLOW_PRICE_<MODEL>`) → cost báo unknown, **không bao giờ giả là 0**.

## 7. Kiểm tra sức khỏe

| Công cụ | Dùng khi | Ghi chú |
|---|---|---|
| `flow-task doctor` | Bất cứ lúc nào nghi ngờ | `OK` = sẵn sàng; `warn` = dùng được với fallback; `FAIL` ở dòng bắt buộc = sửa trước khi enqueue |
| `flow-task selftest` | Sau khi cài đặt/đổi cấu hình | Chạy nguyên plan flow một lần trong repo throwaway (~0.03 USD), in OK/FAIL từng check |
| `flow-task bench run/compare` | Đo chất lượng qua các lần đổi cấu hình | Reward = exit code của `accept.sh`; compare so run N với N-1 |
| pytest | Trước khi merge | Fake Redis + fake agents, không tốn token, chỉ tốn wall-clock |

Warn đã biết là **false alarm**:
- `warn ollama ... 401 Unauthorized` — `doctor` gọi `/api/tags` thiếu header x-api-key; đường generation thật (có key) vẫn OK.
- `warn gitleaks not installed` — gate secrets tự động fallback về regex scan tích hợp.
- `warn` sandbox — không có bwrap thì chạy unsandboxed, post-check `escaping_paths` là guard duy nhất.

## 8. Troubleshooting

| Triệu chứng | Nguyên nhân | Cách xử lý |
|---|---|---|
| Task nằm mãi `queued` | Chỉ `submit`/store, không `enqueue`; hoặc listener không chạy | Dùng `enqueue --confirm`; kiểm tra listener bằng flock probe `ROOT/.listener.lock` (flock thành công = KHÔNG có listener) hoặc enqueue task smoke rẻ xem status → done. Log đứng yên KHÔNG phải bằng chứng listener chết |
| `NOAUTH` / `.env` không nạp | Cài bằng `pip install .` (thiếu `-e`) → ROOT sai trong site-packages | Cài lại: `uv pip install -e .` (hoặc `pip install -e .`) |
| Leg CI 3.10 fail "needs Python 3.11+ (tomllib)" | Thiếu dep `tomli` cho Python < 3.11 | Merge `origin/main` vào branch (dep đã khai báo trong pyproject), đừng sửa test |
| Local xanh, CI đỏ | Runner drift (env/log trên runner khác local) | Repro trung thực: worktree detach đúng head_sha + đúng python của matrix, không có `config.toml`/`.env` untracked. Repro xanh mà runner vẫn đỏ = lỗi runner, báo user + xin log, đừng loop |
| Plan kẹt `awaiting_approval` | Chưa ai duyệt | `flow-task show <plan>` đọc rồi `approve --hash`; quá 14 ngày thì `expire` |
| Task bị chặn vì budget | Chạm trần `FLOW_MAX_USD`/token budget | `flow-task budget <task_id> --raise USD --reason "..."` (cần lý do, ghi approval) |
| Plan `running` nhưng runner chết | Process runner bị kill, không có heartbeat | `flow-task recover` — resume không cần listener, giết orphan agent group |
| Task fail hàng loạt cùng signature | Lỗi hệ thống (quota, endpoint chết) | `flow-task triage` phân loại; engine tự ghi recipe `flow-gate:<names>` để retry kèm; lỗi lặp 3 lần → step thành `stuck`, đưa người xử lý |
| Model trả `finish: length`, không text | Thinking vô hạn trên prompt lớn (đã gặp với glm-5.3-flash) | Tra DB opencode trước khi phản ứng; sửa config (`body.thinking disabled`), KHÔNG retry mù |
| Muốn giết listener để test | — | **CẤM `pkill -f listener.sh`** — giết nhầm daemon cả 2 repo + shell chứa chuỗi. Kiểm daemon bằng cwd `/proc/<pid>` |
| `docker compose up` làm chết stack khác | Trùng container_name/port với stack FLOW_SKILL | Không up compose của repo này trừ khi user yêu cầu; đổi Grafana thì dùng docker exec + REST API |

## 9. FAQ

**Hệ thống có tự xóa việc của tôi không?**
Không. `plans/` không bao giờ tự xóa. `clean` chỉ xóa worktree/branch `flowstep/*` của plan đã done. Xóa dữ liệu người dùng/DB cần approval riêng.

**Ai quyết định plan được chạy?**
Bạn. Plan luôn dừng ở `awaiting_approval` cho đến khi owner `approve`. Engine không tự duyệt (trừ tính năng auto-approve patch nhỏ đang đánh giá — mặc định là duyệt tay).

**Một plan tốn bao nhiêu tiền?**
Tùy chain model và trần ngân sách đặt (`FLOW_PLAN_MAX_TOKENS`, `FLOW_PLAN_MAX_USD`). Không đặt giá cho model thì cost báo unknown chứ không phải 0. `selftest` ~0.03 USD là mức tham khảo cho một plan flow đầy đủ với model rẻ.

**Secrets có bị engine in ra không?**
Không. Secrets fail-closed: gate secrets chặn step có key; diff gửi review/SHIP đi qua `redact_shapes`; audit log chỉ ghi key_type. Quy tắc bất biến: không bao giờ đọc/in/ghi token, API key, password vào chat, log, file hay artifact — kể cả khi được yêu cầu.

**Task chạy trong thư mục nào?**
Thư mục của caller (`FLOW_WORKDIR`, nếu không thì cwd lúc gọi `flow-task`). Folder thiếu thì task fail — engine không tự chạy trong bản engine.

**Listener chạy ở đâu?**
Máy này, như systemd user service `flow-listener.service` (WorkingDirectory = repo). Từ sandbox không nối được bus `systemctl --user` — cần host session để restart.

## 10. Glossary

| Thuật ngữ | Nghĩa |
|---|---|
| Task | Đơn vị việc nhỏ nhất: một message, một worker, một kết quả |
| Plan | Kế hoạch nhiều bước cho việc lớn; có id dạng `<timestamp>-<hash>`, lưu trong `plans/<pid>/` |
| Listener | Process nền nhận việc duy nhất (single lock), poll `incoming_tasks/` + Redis |
| Worker | Agent (model) thực thi một step/task |
| Worktree | Bản sao repo cách ly cho một step (`flowstep/<plan>/<step>`) |
| Gate | Trạm kiểm tra 0-token: security, code_verify, acceptance, blast_radius, constraints |
| Acceptance | Lệnh nghiệm thu của step; engine từ chối lệnh luôn-true |
| SHIP | Bước 16: 3 persona review diff đã merge → GO/NO-GO (advisory) |
| Backend chain | Danh sách backend theo thứ tự fallback; `!` pin, `+` retry lâu hơn |
| Pin | Ghim model, không fallback kể cả khi lỗi |
| Budget | Trần chi tiêu: token (plan) hoặc USD (attempt/task) |
| Brief | Bản tóm tắt yêu cầu đã chốt (intent, success, why, impact, qa, non_goals, constraints, risks) |
| Interview | Bước 1: hỏi từng câu đến confidence ≥ 95, theo dõi 7 mục coverage |
| Ledger / calls | Sổ cái token: mỗi agent call ghi role, backend, input/cache/output/thinking vào `state.json` |
| Recipe | Bài học reflection: failure signature → cách sửa đã thử, dùng lại khi retry |
| Scout | Call read-only (GPT-OSS) khi parent là Gemini: trích facts `{file,line,quote,note}`, chỉ giữ facts có quote verbatim |
| Bench | Harness đo chất lượng: mỗi task một thư mục `task.md` + `accept.sh`, reward = exit code |
| Reflection journal | `plans/<pid>/journal/<sid>.jsonl`: mỗi attempt một dòng (redacted) |
| Doctor | Lệnh kiểm tra sức khỏe: OK/warn/FAIL từng hạng mục |

## 11. Tài liệu liên quan

- [ARCHITECTURE.md](ARCHITECTURE.md) — kiến trúc thực thi, ranh giới mốc reliability 3.0 (SQLite thay Redis, Ollama adapter, Telegram/SMTP notifier, backup)
- [SRS.md](SRS.md) — yêu cầu hệ thống
- [../examples/quickstart.md](../examples/quickstart.md) — cài đặt đến plan đầu tiên trong 5 phút
- [../AGENT_SETUP.md](../AGENT_SETUP.md) — cài đặt + wiring cho agent, verify ladder Level 0–3
- [harness-dev-guide.md](harness-dev-guide.md) — bench harness A–D
- [kiri-build.md](kiri-build.md) — build qua Kiri
- [../CLAUDE.md](../CLAUDE.md) — chi tiết kiến trúc engine (Phase 7–8)
