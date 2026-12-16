# Close_workflow — Kiến trúc thực thi

Phiên bản 3.0 · 2026-12-08 · Phản chiếu [SRS v3.0](SRS.md). Bản tiền nhiệm v2.0 tại `a45934d:docs/ARCHITECTURE.md`.

## Ranh giới mốc reliability này

| Hạng mục | Hiện có (đã verify 08/12) | Đích mốc này |
|---|---|---|
| Queue | Redis RESP2 + docker-compose + file-drop | **SQLite WAL thay Redis**; giữ file-drop + CLI entry; `resp.py`/docker-compose ra khỏi đường chạy chính |
| Budget | `FLOW_MAX_USD` per-attempt trong `engine.py` | **Pool per-task qua mọi plan/retry/resume**, gate `waiting_approve`, nâng trần qua confirmation prompt + lý do |
| Model backend | claude / agy / opencode(treo) / api | Thêm **Ollama adapter** (10.69.0.217, `qwen4:35b-a3b`, 1 slot FIFO, local-only check trong doctor) |
| Notification | log JSON local | **Telegram webhook** (task_id/status/price/SHA/PR) + **email SMTP owner** (fail → ghi log) |
| Backup | chưa có | **Snapshot mỗi 10 task → /mnt/second_drive/storage**, giữ 1 tháng |
| Orchestrator | hard-code routing NVIDIA/z-ai/mistral, wire qua cli.py | Giữ; **hỏi owner model trước khi làm** (BR-8) |
| RBAC | 4 chủ thể mơ hồ | **2 vai trò: owner / worker engine** |

## Kiến trúc mục tiêu

```mermaid
flowchart LR
    U[Owner: CLI + script] --> CLI[flow-task]
    CLI --> IDX[(SQLite WAL: task/delivery/task_status/plan_version + cost_entry/approval)]
    CLI --> DROP[incoming_tasks file-drop]
    DROP --> L[Listener: single lock]
    L --> Q[SQLite queue: serialize per repo]
    Q --> P[Planner: plan versions, hash approve]
    P --> W[Worker trong git worktree]
    W --> M[Backend chain: cloud default → Ollama local khi cần]
    W --> G[Gates + claims + acceptance]
    G --> GIT[Git local/GitHub PR + CI]
    G --> R[Báo cáo bàn giao: SHA/PR/cost]
    R --> IDX
    IDX --> B[Snapshot每10 task → /mnt/second_drive/storage]
    IDX --> N[Notifier: Telegram webhook + SMTP email]
    W --> AUD[(logs/flow_engine.log JSON lines: events + audit credential)]
```

## Luồng thực thi và điểm thay đổi chính

1. **Nhận việc:** CLI tạo task ID bền trong SQLite (transaction: task + event nhận cùng lúc). File-drop vẫn đi qua bước nhận dạng. Listener khử trùng theo ID. **Bỏ phụ thuộc Redis ở đường chạy chính** — queue là bảng SQLite, worker giành quyền bằng conditional update (`UPDATE ... WHERE status='queued'`), giữ nguyên hợp đồng JSON output của `flow-task status` cho script cũ.

2. **Queue per-repo serialize (BR-5):** mỗi repo có một hàng đợi tuần tự. Task mới chạm repo đang có task khác queued/running/blocked → xếp sau, **merge to base first, confirm update rồi mới làm**. Không cho 2 worker cùng ghi 1 repo.

3. **Budget gate per-task (BR-4):** tổng chi theo task_id qua mọi plan/retry/resume, lưu trong `cost_entry`. Chạm trần $5 → task dừng **tại checkpoint** (không gọi API mới), state `waiting_approve`. Nâng trần chỉ qua confirmation prompt: owner nhập **lý do + số tiền mới**, ghi vào bảng `approval` (có actor, scope, ts) rồi trần mới áp cho phần còn lại. Attempt đang chạy dở lúc chạm trần vẫn được quyết toán vào spend.

4. **Plan auto-revision (5 phút):** `awaiting_approval` quá 5 phút không duyệt → engine tự draft lại plan mới (revision mới, head đổi, plan cũ superseded) rồi hỏi owner: mở plan cũ hay plan mới. Reopen giữ hash cũ.

5. **Resume tự diagnose:** `resume <task_id>` chạy chuỗi diagnose trước khi làm: kiểm tra SQLite status + event trail → phân loại nguyên nhân (budget chạm trần / CI fail / triage signature đã biết / TTL data thiếu) → map sang hành động (xin nâng trần, resume, requeue, hoặc báo owner). Kết quả diagnose ghi vào event trail.

6. **Model backend:**
   - Default: cloud (claude/agy theo config hiện tại của máy này).
   - **Ollama adapter mới:** trỏ `http://10.69.0.217:11434` (hoặc qua AHE proxy :11436 — cần xác nhận endpoint thật khi implement), model `qwen4:35b-a3b`. **1 slot FIFO toàn instance** đặt ở engine层. `flow-task doctor` kiểm tra local-only (server tắt cloud) + inference thử.
   - Orchestrator (`orchestrator.py`): giữ routing table, nhưng **CLI phải hỏi owner "dùng model nào cho orchestrator?" trước khi bắt đầu làm việc** — đáp án lưu session-only, không sửa `.env`/config.toml.
   - Adapter interface mở: người dùng ngoài tự thêm/đổi backend của họ.

7. **Cancel:** engine **không đụng checkout của người dùng**; kết quả giữ trên `flow/<pid>`, đóng PR là best-effort. Task `awaiting_approval` cancel chỉ hủy local. Spend đã tiêu không hoàn.

8. **Xóa:** plans/ không bao giờ tự xóa. Engine chỉ xóa tmp task sau khi giữ evidence + kiểm tra thay đổi chưa lưu. Dữ liệu người dùng/DB cần approval riêng (BR-2).

## Vận hành

- **Listener:** chạy trên PC này như hiện tại (systemd/units hiện có giữ nguyên cách chạy — chủ chốt "this PC is good"). CI giữ matrix Windows + Linux.
- **Release:** semver tag, đóng gói Windows + Linux, CHANGELOG mỗi release.
- **Backup:** mỗi 10 task, snapshot SQLite (Online Backup API) + plans/ + logs liên quan → `/mnt/second_drive/storage`, giữ 1 tháng, manifest gồm checksum. Không mã hóa ở mốc này (ổ local second drive), ghi rõ để chốt lại nếu cần.
- **Log rotation:** giữ tối đa 1 tháng; rotation theo thời gian, không giới hạn dung lượng vĩnh viễn.
- **Audit credential:** ghi cùng `logs/flow_engine.log`, JSON line: `{event:"cred_use", ts, backend, task_id, key_type}` — không giá trị.

## Theo dõi và nghiệm thu

- Metrics: tỷ lệ task đạt nghiệm thu không cần can thiệp sau duyệt, chi phí/task thành công, thời gian xếp hàng → bàn giao. Baseline đo trên máy đích sau khi bật.
- Nghiệm thu bằng hành vi: kịch bản trên repo thử (task đơn giản, task cần plan duyệt, task chạm budget, task conflict repo), lưu task ID/SHA/PR/chi phí/backend thật; một lần chạy thật Ollama local trước khi cam kết mốc.