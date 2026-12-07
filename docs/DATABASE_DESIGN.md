# Close_workflow — Thiết kế dữ liệu

Phiên bản 2.0 · 2026-12-07 · Thiết kế mục tiêu cho một instance trên một máy. Bản lịch sử ở `f9a8c27:docs/DATABASE_DESIGN.md`. [Đặc tả nghiệp vụ](SRS.md) · [Kiến trúc](ARCHITECTURE.md)

## Quyền sở hữu dữ liệu

Redis hiện lưu payload JSON và trạng thái task theo key task/taskstate, có TTL và hỗ trợ namespace người dùng. Tệp incoming là tín hiệu cho listener. Plan JSON, state, journal và báo cáo nằm trong cây plans hoặc logs. SQLite của Agent_system thuộc hệ thống bộ nhớ riêng. Ở bản mục tiêu, thêm một SQLite thuộc Close_workflow cho danh tính bền, phiên bản head, quyền duyệt, chi phí và checkpoint. Redis phục vụ điều phối nhanh và có thể dựng lại từ dữ liệu bền. [Redis EXPIRE](https://redis.io/docs/latest/commands/expire/) · [SQLite cho ứng dụng cục bộ](https://www.sqlite.org/whentouse.html)

```mermaid
erDiagram
    TASK ||--o{ PLAN : versions
    PLAN ||--o{ APPROVAL : authorizes
    TASK ||--o{ STEP_RUN : executes
    PLAN o|--o{ STEP_RUN : scopes
    TASK ||--o{ COST_ENTRY : accounts
    TASK ||--o{ EFFECT : reconciles
    TASK ||--o{ ARTIFACT : produces
    TASK ||--o{ EVENT : records
```

## Schema logic của chỉ mục

ID kiểu TEXT để giữ nguyên ID số dài trong JSON và mọi ID plan cũ. Lưu thời gian UTC, tiền theo số nguyên phần triệu USD; trường không xác định giữ NULL.

| Bảng | Khóa và trường chính | Ràng buộc |
|---|---|---|
| task | (namespace, task_id) PK, repo, request_ref, head_plan_id nullable, status, next_action, budget_limit, created_at, finished_at | Head bắt buộc thuộc cùng task. Giữ phạm vi tra cứu theo namespace. Dùng khóa ghép namespace và ID xuyên các FK để giữ task cũ có cùng ID giữa các namespace. |
| plan | plan_id, task_id FK, revision, previous_plan_id, status, hash, plan_ref, base_sha | Duy nhất theo namespace và plan_id, duy nhất (task, revision). previous thuộc cùng task. Nội dung của phiên bản đã duyệt bất biến. |
| approval | approval_id PK, plan_id FK, hash, actor, scope, at | Gắn với hành động, hash và đối tượng được duyệt. Xóa dữ liệu và tăng trần ghi phạm vi riêng. |
| step_run | run_id PK, task_id FK, plan_id nullable, step_id, attempt, backend, state, input_hash, evidence_ref, recovery_count | Khử trùng theo task/plan/bước/lượt. Một checkpoint chỉ tái sử dụng khi đầu vào và bằng chứng còn hợp lệ. |
| cost_entry | call_id PK, task_id FK, plan_id nullable, backend, reserved, charged, state, at | Cùng call_id chỉ quyết toán một lần; phân biệt số đo thực và ước tính. |
| effect | effect_id PK, task_id FK, repo, operation, branch, base, sha, remote_ref, state | Khóa nghiệp vụ duy nhất theo đích và ý định. Lưu cả trạng thái chưa xác định để đối chiếu remote. |
| artifact | artifact_id PK, task_id FK, kind, path_or_url, digest, sha, created_at | Artifact local được kiểm tra checksum. Với PR lưu repo, URL và SHA đã nghiệm thu. |
| event | sequence PK, task_id FK, actor, event_type, from_state, to_state, ts, detail | Ghi nối tiếp và redact trước khi lưu. Các chuyển trạng thái có thể truy vết theo task và thời điểm. |

Chỉ mục cần tra nhanh theo namespace/task ID, plan ID, trạng thái và thứ tự vào hàng, task/thứ tự event, task/call và repo/branch/PR. Dùng khóa ngoại và giao dịch SQLite. Lưu file SQLite trên ổ cục bộ của instance. Với khóa ghép, mọi tham chiếu task và plan trong bảng trên đều bao gồm namespace, kể cả namespace mặc định cho record cũ.

## Giao dịch, di trú và tương thích

1. Ghi task và sự kiện nhận trong cùng giao dịch. Sau commit mới phát tín hiệu incoming/Redis. Nếu tiến trình chết giữa hai bước, quét task queued còn thiếu tín hiệu; một worker giành quyền chạy bằng cập nhật có điều kiện. Việc đọc cùng tệp hai lần phải dẫn về cùng task.
2. Ghi file plan vào vị trí phiên bản mới bằng temp/rename, tính hash rồi trong một giao dịch kiểm tra head dự kiến, thêm phiên bản, đánh dấu phiên bản cũ và đổi head. Duyệt và claim worker kiểm tra lại head/hash trong giao dịch. File mồ côi có thể nhận diện khi đối chiếu manifest. SQLite quyết định phiên bản nào đã được công bố.
3. Giữ chỗ chi phí trong giao dịch nếu tổng đã quyết toán cộng khoản đang giữ và lượt mới vừa trần. Giữ khoản dự phòng cho lượt chưa rõ kết quả sau crash, đối chiếu trước khi giải phóng. Resume hoặc đổi head cùng task không cấp ngân sách mới.
4. Với tác vụ GitHub, lưu effect dự kiến, thực hiện, đối chiếu trạng thái rồi ghi remote_ref và kết quả. Không thể commit SQLite và GitHub cùng một giao dịch. Nếu timeout, tra remote trước khi gửi lại. [AWS về idempotency](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)
5. Di trú trên bản sao trước. Nhập payload và state còn tồn tại, đọc plan JSON, báo cáo và log có task ID. Upsert theo định danh, lưu nguồn bằng chứng, không suy diễn head hoặc chi phí còn thiếu. So sánh output script cũ rồi chuyển đọc sang chỉ mục. Giữ khả năng quay lại bản cũ bằng snapshot trước di trú và đối chiếu các task phát sinh sau snapshot.
6. CLI status với task ID giữ hợp đồng JSON và mã thoát cũ, bổ sung head_plan_id khi biết. Với plan ID cụ thể trả đúng phiên bản. Chỉ trả unknown sau khi đã kiểm tra chỉ mục và nguồn lịch sử còn khả dụng. Tách lỗi kho lưu trữ khỏi kết luận không tồn tại. Giữ chỉ mục dài hạn đến khi owner duyệt xóa.

## Backup và phục hồi

Chọn mốc snapshot và tạm dừng các thao tác ghi liên quan khi gom chỉ mục, plan, journal, báo cáo, Git refs/objects cùng thay đổi chưa commit cần cho checkpoint. Dùng SQLite Online Backup API và ghi manifest gồm phiên bản schema, mốc thời gian, đường dẫn và checksum. Cất bản mã hóa ngoài máy ở đích owner chọn; không đưa token hay credential vào gói. Khi khôi phục, kiểm tra toàn vẹn SQLite, hash các artifact, liên kết head, SHA, ID cũ; đối chiếu PR thật trước khi bật worker. Mốc dữ liệu khôi phục là **snapshot thành công gần nhất**. Lịch và mục tiêu thời gian khôi phục cần được đo trên máy đích trước khi cam kết. [SQLite Backup API](https://www.sqlite.org/backup.html) · [CISA về sao lưu và phục hồi](https://www.cisa.gov/sites/default/files/2023-10/StopRansomware-Guide-508C-v3_1.pdf)
