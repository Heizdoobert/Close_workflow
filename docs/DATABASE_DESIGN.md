# Close_workflow — Thiết kế dữ liệu

Phiên bản 3.0 · 2026-12-08 · [SRS v3.0](SRS.md) · [ARCHITECTURE v3.0](ARCHITECTURE.md). Bản tiền nhiệm v2.0 tại `a45934d:docs/DATABASE_DESIGN.md`.

## Quyết định存储 chính của mốc reliability

**SQLite WAL là queue + chỉ mục bền duy nhất của engine** (thay Redis). Convention khớp Agent_system: `PRAGMA journal_mode=WAL; busy_timeout=5000`. Redis, `resp.py`, docker-compose Redis service, `.env` REDIS_PASSWORD ra khỏi đường chạy chính ở mốc này; code cũ giữ tạm để tương thích cho tới khi migrate xong (chủ chốt: replace bằng SQLite).

File hiện có — `flow_engine/intake.py` đã tạo 4 bảng: `task`, `delivery`, `task_status`, `plan_version`. Mốc này **thêm bảng phục vụ reliability**: `cost_entry`, `approval`. Các bảng `effect`, `artifact`, `event`, `step_run` của spec v2.0: `event` thay một phần bằng JSON-line log (`logs/flow_engine.log`) — giữ nguyên cách ghi hiện tại; `effect/artifact/step_run` để chốt sau khi có dữ liệu thật (không xây thừa ngay).

## Schema logic

ID TEXT giữ nguyên ID số dài và ID plan cũ. Thời gian UTC. Tiền: số nguyên **micro-USD** (1 USD = 1_000_000) để tránh floating point trong pool budget.

| Bảng | Khóa / trường chính | Ràng buộc | Trạng thái |
|---|---|---|---|
| task | (namespace, task_id) PK; repo, request_ref, head_plan_id NULL, status, next_action, budget_limit, created_at, finished_at | head bắt buộc cùng task; namespace mặc định cho record cũ | ĐÃ CÓ (cần thêm budget_limit nếu chưa) |
| delivery | id PK, task_id, path, receipt, ts | file-delivery receipt | ĐÃ CÓ |
| task_status | task_id PK, status, cost_usd_micro, tokens, attempts, result, updated_at | mirror trạng thái ra SQLite trước Redis | ĐÃ CÓ |
| plan_version | plan_id, task_id, revision, previous_plan_id, status, hash, plan_ref, base_sha | duy nhất (namespace, plan_id); duy nhất (task, revision) | ĐÃ CÓ |
| **cost_entry** 【MỚI】 | call_id PK, task_id FK, plan_id NULL, backend, reserved_micro, charged_micro, state (reserved/settled/released), at | **pool budget per-task**: tổng charged + reserved đang giữ phải ≤ trần; cùng call_id chỉ quyết toán 1 lần; attempt đang chạy dở lúc chạm trần vẫn được tính | Xây mới |
| **approval** 【MỚI】 | approval_id PK, kind (plan_approve / budget_raise / delete_data), task_id NULL, plan_id NULL, hash NULL, actor, reason TEXT, scope TEXT, amount_micro NULL, at | **budget_raise bắt buộc reason ≠ rỗng**; plan_approve ràng buộc đúng plan ID + hash head hiện hành | Xây mới |

Chỉ mục cần tra: namespace+task_id, task_id theo status, plan_id, ts. Dùng FK + transaction SQLite.

**Ledger `approval` hiện ghi các kind:** `plan_approve`, `plan_reopen`, `plan_auto_revise`, `route_confirm`, `model_confirm`, `budget_raise`.
Hash của plan nằm trong `reason` (`plan hash: ...`). Dòng ledger được commit **trước** khi `state.json` đổi trạng thái (engine đang giữ `run.lock`):
không ghi được ledger thì plan giữ nguyên trạng thái cũ và không có gì chạy. Nếu process chết giữa hai bước, ledger có thể có một dòng
cho quyết định chưa có hiệu lực; chạy lại lệnh sẽ ghi thêm một dòng nữa.

## Giao dịch và quy tắc

1. **Nhận task:** ghi `task` + sự kiện nhận trong 1 transaction; sau commit mới phát tín hiệu. Process chết giữa 2 bước → listener quét task `queued` thiếu tín hiệu; worker giành quyền bằng conditional update.
2. **Budget pool (BR-4):** trước mỗi lượt gọi API trả phí, trong 1 transaction: `SUM(charged) + SUM(reserved) + ước lượng lượt mới > budget_limit` → KHÔNG gọi, chuyển task `waiting_approve`, dừng tại checkpoint. Nâng trần: ghi `approval(kind=budget_raise, reason, amount)` rồi mới `UPDATE task SET budget_limit`. **Reason bắt buộc — transaction từ chối nếu rỗng.**
3. **Queue per-repo serialize (BR-5):** một hàng đợi theo repo; worker chỉ claim task khi không có task khác của cùng repo đang `running` (conditional update trên bảng task theo repo+status). Task mới chạm repo busy → chờ, merge-to-base-first, confirm update rồi mới làm.
4. **Cancel:** engine không đụng checkout của người dùng; kết quả giữ trên `flow/<pid>`, việc đóng PR (best-effort) được ghi thành event (log JSON line). Spend đã tiêu không hoàn, vẫn nằm trong pool.
5. **5 phút auto-draft:** job nền kiểm tra `awaiting_approval` quá 5 phút → draft plan revision mới (head đổi, cũ superseded) → hỏi owner mở plan cũ hay mới. Reopen giữ hash cũ.
6. **Resume tự diagnose:** `resume <task_id>` đọc event trail + SQLite → phân loại nguyên nhân blocked → hành động tương ứng; kết quả diagnose ghi log.

## Backup và rotation

- **Snapshot mỗi 10 task** (đếm theo task `done`/terminal) → `/mnt/second_drive/storage/close_workflow_snapshot_<ts>/` gồm: SQLite (Online Backup API), plans/, logs liên quan task trong khoảng, manifest.json (schema version, ts, đường dẫn, checksum từng file).
- **Giữ tối đa 1 tháng**: prune snapshot cũ hơn 30 ngày; log rotation cùng chu kỳ. Không lưu vĩnh viễn.
- Khôi phục: kiểm tra toàn vẹn SQLite + hash artifact trước khi bật worker lại.

## Tương thích hợp đồng output

- `flow-task status <id>` giữ nguyên format JSON + mã thoát cũ; bổ sung trường mới (head_plan_id, budget state) ở cuối, không đổi thứ tự field cũ. Script cũ của owner đang parse output — **không breaking change**; thêm field là an toàn, đổi/xóa field là breaking (cần owner duyệt).
- `import-history` giữ: nhập record từ log cũ vào SQLite, upsert theo định danh, lưu nguồn bằng chứng.