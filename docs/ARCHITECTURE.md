# Close_workflow — Kiến trúc thực thi

Phiên bản 2.0 · 2026-12-07 · Mục tiêu thiết kế theo [SRS](SRS.md). Bản lịch sử nằm tại `f9a8c27:docs/ARCHITECTURE.md`.

## Hiện trạng và phần cần xây

| Ranh giới | Hiện có | Đích triển khai |
|---|---|---|
| Nhận việc | Python CLI, tệp incoming, Redis RESP2, listener có khóa đơn instance | Giữ entry point, lưu bền task trước khi trả ID, khôi phục queue từ task chưa kết thúc |
| Plan | plan.json, state.json, hash duyệt, worktree Git, acceptance, journal và recover | Nối task với chuỗi phiên bản plan, duyệt đúng head và tiếp tục theo task ID |
| Model | Adapter Claude, AGY, OpenCode và HTTP. AGY thu JSON cuối lượt. API hiện phục vụ vai trò chỉ cần prompt | Adapter Ollama có vòng tool do engine điều khiển, kiểm tra local-only và lịch dùng chung một slot |
| Bàn giao | Gate, báo cáo, log JSON và số liệu chi phí | Đối chiếu SHA, PR, CI, deploy policy; checkpoint cho hiệu ứng remote và sổ giữ chỗ ngân sách |
| Lưu trữ | Redis có TTL, plan trên đĩa, bộ nhớ ngoài qua Agent_system | Chỉ mục SQLite bền của engine, snapshot có manifest và khôi phục kiểm chứng được |

## Kiến trúc mục tiêu

```mermaid
flowchart LR
    U[Chủ hoặc script] --> CLI[flow-task]
    CLI --> IDX[(SQLite task và head)]
    CLI --> Q[Redis và incoming]
    Q --> L[Listener]
    L --> P[Plan và kiểm tra phê duyệt]
    P --> W[Worker trong repo được giao]
    W --> O[Ollama local-only]
    W --> C[Claude hoặc AGY theo chính sách]
    W --> G[Nghiệm thu và kiểm tra diff]
    G --> H[Git local hoặc GitHub PR và CI]
    H --> R[Báo cáo bàn giao]
    P --> F[Plan và journal trên đĩa]
    R --> IDX
    W --> M[Agent_system tùy cấu hình]
```

## Đường thực thi và ranh giới quyền

1. CLI nhận yêu cầu và repo, chuẩn hóa đường dẫn, tạo task ID bền rồi phát tín hiệu cho listener. Tệp được gửi trực tiếp qua script cũ cũng phải qua bước nhận dạng và lưu bền. Khi Redis hoặc tiến trình gián đoạn, listener đối chiếu tác vụ đang chờ và khử trùng theo ID.
2. Planner chạy ở chế độ khảo sát. CLI hiển thị mục tiêu, tệp xóa nếu có, điều kiện nghiệm thu, giới hạn chi phí và plan ID/hash. Chỉ worker nhận đủ quyền khi phiên bản đã duyệt vẫn là head. Worker có thể tự điều chỉnh cách làm rồi ghi vào journal.
3. Runner cô lập quyền ghi vào worktree và thư mục tạm được cấp. Đường dẫn vượt repo hoặc phụ thuộc vào repo khác chuyển thành lỗi có thể hành động. Với cấu hình Linux yêu cầu sandbox, thiếu cơ chế cô lập phải được phát hiện trước bước ghi. Secret chỉ được cấp tại adapter cần nó.
4. Engine điều phối tool Ollama qua tên tool, đối số và kết quả. Tính dấu vết nội bộ sau khi loại secret, đối chiếu với tiến triển thực trước cách xử lý tại BR-1. Backend chỉ trả kết quả cuối được giới hạn theo lượt và timeout; không công bố khả năng ngắt giữa lượt cho adapter đó. [Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling)
5. Git adapter ghi ý định trước thao tác remote, dùng nhánh ổn định theo task/plan và đối chiếu repo, nhánh, SHA, base cùng PR trước khi thử lại. Khi trạng thái còn mơ hồ, giữ checkpoint để điều tra. Khi đổi SHA, kiểm tra lại CI. Sự kiện review độc lập với hoàn thành bàn giao. [AWS về retry an toàn](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/) · [GitHub về kiểm tra bắt buộc](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)

## Năm quyết định vận hành

| Quyết định | Cách áp dụng và xác minh |
|---|---|
| Linux đầu cuối, Windows ở lớp CLI | Linux kiểm tra listener, Git worktree, sandbox, local inference và phục hồi. CI giữ matrix Python/OS theo repo, kiểm tra lệnh, mã thoát và JSON trên Windows. Đây là phạm vi hỗ trợ dự án chọn. [GitHub Actions matrix](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/run-job-variations) |
| Một slot suy luận local toàn instance, thứ tự FIFO | Slot nằm ở engine để áp dụng xuyên model và qua retry. Đặt mức song song mỗi model trên Ollama bằng một. Công việc đang chờ người không chiếm slot. Trước khi thay đổi phải đo peak RAM/VRAM, thời gian chờ, lỗi hết bộ nhớ và tỷ lệ nghiệm thu. [Ollama FAQ](https://docs.ollama.com/faq) |
| Tự phục hồi và backup ngoài máy | Linux dùng systemd với Restart=on-failure và giới hạn restart. Sau crash, đối chiếu checkpoint trước tác vụ có hiệu ứng ngoài. Cho phép xuất snapshot sang đích do chủ chọn, mã hóa và giữ một bản offline. Kiểm tra phục hồi vào thư mục trống trước khi cam kết chịu mất ổ đĩa. [systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) · [CISA về kiểm thử bản sao](https://www.cisa.gov/sites/default/files/2023-10/StopRansomware-Guide-508C-v3_1.pdf) |
| Một chủ, dịch vụ nội bộ trên loopback | CLI qua SSH khi điều khiển từ xa. Redis yêu cầu mật khẩu. Ollama bind loopback, tắt cloud ở server bằng OLLAMA_NO_CLOUD=1 hoặc cấu hình tương đương. Doctor xác minh cấu hình, model cục bộ và inference thử. AGY chạy thành công không xác minh Ollama. [Ollama FAQ](https://docs.ollama.com/faq) |
| Nghiệm thu bằng hành vi | Chạy các kịch bản trong SRS trên repo thử, lưu task ID, SHA, kết quả, backend thật, số PR và chi phí. Dùng CI với backend giả cho tính lặp lại và ít nhất một lần chạy thật cho đường local. Phục hồi và bàn giao phải kiểm chứng được từ CLI. [Hợp đồng nghiệm thu](SRS.md) |

## Theo dõi và phát hành

CLI polling là giao diện quan sát chính. Mỗi task cần hiển thị bước hiện tại, nguyên nhân chờ, backend, chi phí và hành động tiếp theo. Theo dõi số task đạt nghiệm thu không cần can thiệp sau duyệt, chi phí mỗi task thành công, thời gian xếp hàng và thời gian đến bàn giao. Dùng các kết quả làm baseline trên máy đích. Bản triển khai đầu tiên phải kiểm tra tương thích của script cũ và khả năng khôi phục snapshot trước khi chuyển sang chỉ mục mới. [Thiết kế dữ liệu](DATABASE_DESIGN.md)
