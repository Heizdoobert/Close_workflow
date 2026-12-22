# Close_workflow — Đặc tả yêu cầu hệ thống

Phiên bản 3.0 · 2026-12-08 · Bản chốt sau khảo sát 6 phần với chủ hệ thống (Huy). Bản tiền nhiệm v2.0 tại Git commit `a45934d:docs/SRS.md`. Các mục đánh dấu 【MỚI】 là quyết định của chủ hệ thống ngày 08/12; các mục ghi "giữ" đã có trong code và được xác minh thực tế.

## 1. Mục tiêu và phạm vi

Hệ thống phục vụ **một chủ vận hành duy nhất (single-operator)** làm việc qua CLI và script trên máy này. Mốc hiện tại: **nâng độ tin cậy (reliability)** — không mở rộng multi-tenant, không Web UI, không scheduler.

Bài toán: từ một yêu cầu, engine lập plan → chủ duyệt → thực thi từng bước trong git worktree → tự phục hồi lỗi theo trần → bàn giao kết quả có bằng chứng (SHA, PR, log JSON).

Thứ tự ưu tiên: (1) hoàn thành không cần người can thiệp giữa chừng, (2) kiểm soát chi phí, (3) thời gian.

【MỚI】Quyết định của chủ:
- Giữ: CLI, script thả tệp (`incoming_tasks/`), ID cũ, tra plan cụ thể, Apache-2.0.
- Đập đi xây lại: **bỏ Redis, thay bằng SQLite WAL** cùng convention Agent_system (`busy_timeout=5000`, WAL mode). `docker-compose.yml` Redis và `resp.py` thuộc phạm vi thay thế.
- Đóng băng không chạm: `harness/`, `skills/`, `vendor/Agent_system`.
- Phạm vi hỗ trợ: **giữ cả Windows và Linux**; phát hành theo **semver tag, đóng gói cho cả 2 OS** 【MỚI】.

## 2. Người dùng và quyền — RBAC 2 vai trò

【MỚI】Chủ hệ thống quyết định **thu gọn còn đúng 2 vai trò**:

| Vai trò | Quyền |
|---|---|
| **Owner (chủ)** | Gửi task, duyệt plan (đúng plan ID + hash), nâng trần budget (bắt buộc kèm lý do, qua confirmation prompt), mở/reopen, quyết định production. Owner cũng chính là người vận hành script. |
| **Worker engine** | Kiểm tra repo được giao; sau khi plan đã duyệt: sửa, test, điều chỉnh trong phạm vi repo; ghi journal mọi điều chỉnh. Không tự vượt quyền owner. |

Người dùng ngoài: nếu người khác muốn dùng, **họ tự mang backend model của họ** và tự sửa config cho instance của họ. Engine giữ **adapter interface mở** (claude / agy / opencode / api / ollama) nhưng không đóng gói chính sách model riêng của chủ (routing table trong `orchestrator.py` là config máy này, không phải ràng buộc chung) 【MỚI】.

## 3. Vòng đời công việc

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> inspecting
    inspecting --> done: báo cáo kiểm tra đạt, tick done sau xác nhận
    inspecting --> awaiting_approval: phát hiện cần sửa
    awaiting_approval --> running: duyệt đúng plan ID + hash
    awaiting_approval --> awaiting_approval: quá 5 phút không duyệt → auto-draft lại
    awaiting_approval --> queued: auto-draft xong, owner chọn mở plan cũ hoặc plan mới
    running --> waiting_approve: tổng spend task chạm trần budget
    waiting_approve --> running: owner nâng trần (confirmation prompt + lý do)
    waiting_approve --> blocked: owner từ chối nâng trần / từ chối duyệt
    running --> blocked: hết lượt phục hồi hoặc cần owner xử lý
    blocked --> running: resume (tự diagnose nguyên nhân trước khi chạy lại)
    running --> waiting_ci: đã mở PR
    waiting_ci --> running: CI lỗi còn lượt retry
    waiting_ci --> blocked: hết lượt retry hoặc cần can thiệp
    waiting_ci --> done: đạt kiểm tra trên SHA hiện tại
    running --> done: bàn giao local đạt nghiệm thu
    done --> [*]
```

【MỚI】Các quyết định state machine của chủ ngày 08/12:

- **Budget state `waiting_approve` (mới):** tổng chi task chạm trần → task dừng **ngay tại checkpoint** (không gọi API thêm), chuyển `waiting_approve`. Owner được hỏi qua **confirmation prompt: lý do nâng trần + số tiền mới**; chỉ khi owner xác nhận, trần mới áp cho phần còn lại của task.
- **Auto-draft sau 5 phút:** plan draft chờ duyệt quá **5 phút** không ai approve → engine **tự động draft lại** (không expire chết task), rồi hỏi owner: mở plan cũ hay tạo plan mới. Plan expired/reopen **giữ hash cũ** (lệnh approve không đổi).
- **Resume tự diagnose:** `resume <task_id>` luôn chạy bước diagnose trước (đối chiếu Redis/SQLite TTL, budget, CI fail, triage signature) rồi mới quyết định hành động tiếp.
- **Done:** chỉ tick `done` sau khi owner xác nhận chạy đúng; **plans không bao giờ tự xóa** — engine chỉ được xóa tệp tmp thuộc task sau khi đã giữ bằng chứng.
- **Cancel (task đang running hoặc waiting_ci):** engine **không đụng checkout của người dùng** (không add, commit hay reset); kết quả giữ nguyên trên nhánh `flow/<pid>`; đóng PR là best-effort (gh pr close nếu có PR). Task `awaiting_approval` cancel chỉ là hủy local, không có PR để đóng. Chi phí API đã tiêu (attempt đang chạy dở lúc cancel) **vẫn tính vào spend**.

## 4. Quy tắc nghiệp vụ và ngoại lệ

| Quy tắc | Hành vi | Nguồn |
|---|---|---|
| BR-1 · Lặp tool | Cùng tool + đối số + kết quả + không tiến triển 3 lần liên tiếp → ngắt, đổi cách làm. Tối đa 2 lượt phục hồi/bước. | giữ v2.0 |
| BR-2 · Xóa | Xóa file mã nguồn cần plan duyệt liệt kê đường dẫn + lý do. **Plans/ KHÔNG BAO GIỜ tự xóa.** Engine chỉ tự xóa tmp task sau khi giữ evidence và kiểm tra thay đổi chưa lưu. | 【MỚI】chốt 08/12 |
| BR-3 · Secret | Redact trước khi ghi log/gửi ngữ cảnh. Credential chỉ cấp tại adapter cần. | giữ |
| BR-4 · Chi phí | **Trần $5/TASK** (không phải per-plan, không phải per-attempt). Pool dùng chung qua mọi plan, retry, resume của task đó. Nâng trần chỉ qua confirmation prompt có lý do. Chạm trần → `waiting_approve`, dừng tại checkpoint. | 【MỚI】chốt 08/12 |
| BR-5 · Xung đột repo | **Queue serialize per repo**: task mới đụng repo đang có task khác chạy/blocked → chờ queue, **merge to base first để confirm update rồi mới làm**, không để conflict. | 【MỚI】chốt 08/12 |
| BR-6 · Phạm vi | Sau duyệt phải giữ mục tiêu, quyền, điều kiện nghiệm thu. Không tự giảm test để đạt kết quả. | giữ |
| BR-7 · Retry code bug 【MỚI】 | **Tối đa 3 lần**, tracking theo **code bug** (loại lỗi này), không dùng chung trần với lỗi yêu cầu mơ hồ. |
| BR-8 · Orchestrator model 【MỚI】 | `flow_engine/orchestrator.py` được GIỮ, nhưng engine phải **hỏi owner model nào dùng cho orchestrator trước khi làm việc**. |

## 5. Dữ liệu và tích hợp

- **Queue chính: SQLite WAL** (thay Redis). Redis, `resp.py`, docker-compose Redis, `REDIS_PASSWORD` thuộc phạm vi loại bỏ ở mốc này. Các bảng và giao dịch xem [DATABASE_DESIGN](DATABASE_DESIGN.md).
- **Data không rời storage:** inference có thể dùng cloud backend mặc định (Claude/AGY) — chủ chốt "default cloud, local khi cần". **GitHub public repo Heizdoobert là đích push được phép**; task text được phép lên repo public đó. Ollama local (server 10.69.0.217, model `qwen4:35b-a3b`) dùng **1 slot FIFO toàn instance**, engine **tự kiểm tra local-only trong `flow-task doctor`**.
- **Notification:** Telegram webhook gửi `task_id, status, price (chi phí), SHA/PR` khi task done/blocked/waiting_approve. Email `anhbop1403@gmail.com` qua **SMTP của owner**; nếu SMTP lỗi → **chỉ ghi log, không retry vô hạn**.
- **Backup:** mỗi **10 task** một snapshot vào `/mnt/second_drive/storage` (folder sẽ được tạo), giữ **tối đa 1 tháng**, dùng SQLite Online Backup API + manifest.
- **Log rotation:** giữ **tối đa 1 tháng** (rotation), không lưu vĩnh viễn — logs là bằng chứng nhưng quá 1 tháng được phép archive/xóa theo rotation.
- **Audit log credential:** ghi cùng `logs/flow_engine.log` (JSON line, grep được), trường: `ts, backend, task_id, key_type` — **không bao giờ ghi giá trị key**.

## 6. Phi chức năng, bảo mật, triển khai

- **Bảo mật tối thiểu (single-operator):** redact log, gitleaks trong CI, audit trail credential (BR ở §5), SSH của owner là đủ cho điều khiển từ xa — không thêm auth layer mới. Rate limit enqueue: không bắt buộc ở mốc này (single-operator, script tự kiểm soát).
- **Hiệu năng:** đo và báo cáo sau khi đổi Redis→SQLite (thời gian xếp hàng, throughput). Không cam kết SLA cho tới khi có baseline trên máy đích.
- **CI:** giữ matrix ubuntu/windows × python (3.10 trên ubuntu-22.04, 3.12) + gitleaks. **Windows vẫn được hỗ trợ và phát hành tag kèm cả 2 OS.**
- **Phát hành:** semver (hiện 0.5.0), tag release cho Windows + Linux, CHANGELOG cập nhật mỗi release.
- **Nghiệm thu:** chạy kịch bản trên repo thử, lưu task ID, SHA, backend thật, PR, chi phí. Một lần chạy thật đường local Ollama trước khi cam kết.

## 7. Gap đã xác minh (08/12, phục vụ milestone reliability)

| Hạng mục | Trạng thái code | Ghi chú |
|---|---|---|
| Ollama adapter | CHƯA CÓ (grep = 0) | Phải xây mới, không phải verify |
| SQLite chỉ mục | 4/8 bảng (`task, delivery, task_status, plan_version`) | Thiết kế đủ cho reliability: thêm `cost_entry`, `approval`; `effect/artifact/event` theo dõi để chốt sau |
| Budget enforcement | Chỉ `FLOW_MAX_USD` per-attempt (engine.py:224) | Chưa phải per-task pool qua mọi plan/retry/resume |
| Redis dependency | Còn (`resp.py`, docker-compose) | Thay bằng SQLite theo quyết định chủ |
| Orchestrator routing table | Wire qua cli.py, trỏ model NVIDIA/z-ai/mistral | Giữ, nhưng phải hỏi owner model trước khi dùng (BR-8) |
| Webhook/Telegram, email SMTP | CHƯA CÓ | Xây mới ở mốc này |