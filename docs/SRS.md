# Close_workflow — Đặc tả yêu cầu hệ thống

Phiên bản 2.0 · 2026-12-07 · Đặc tả mục tiêu sau sáu phần khảo sát. Bản mô tả mốc công khai trước đây có tại Git revision `f9a8c27:docs/SRS.md`. Các tính năng đề xuất dưới đây cần được nghiệm thu trước khi công bố đã triển khai.

## 1. Mục tiêu và phạm vi

Phục vụ một người vận hành nhiều repo qua CLI và script hiện có. Từ một yêu cầu, engine lập plan để chủ repo duyệt, thực hiện các bước, tự phục hồi lỗi có thể xử lý và giao kết quả có bằng chứng. Ưu tiên theo thứ tự: đạt nghiệm thu mà không cần người can thiệp giữa chừng, kiểm soát chi phí, rồi thời gian. Đo tỷ lệ task đạt nghiệm thu sau duyệt không cần trợ giúp, chi phí mỗi task thành công và thời gian từ duyệt đến bàn giao. Chưa có dữ liệu để cam kết một tỷ lệ hay SLA thời gian.

Giữ CLI, script thả tệp, ID cũ, khả năng tra plan cụ thể và giấy phép Apache-2.0. Mốc đầu bao gồm Git local, GitHub và CLI polling. Web UI, dịch vụ nhiều tenant, scheduler, thông báo webhook tùy chọn và object storage thuộc các mốc sau.

## 2. Người dùng và quyền

| Chủ thể | Quyền và giới hạn |
|---|---|
| Chủ instance và script do chủ vận hành | Cùng quyền gửi task và tra cứu. Chủ phải xem và duyệt đúng phiên bản plan trước khi triển khai. Việc gửi yêu cầu hoặc tạo tệp hàng đợi không mang nghĩa duyệt. |
| Worker local hoặc dịch vụ AI được phép | Kiểm tra repo được giao. Sau duyệt, sửa, kiểm thử và điều chỉnh cách triển khai trong phạm vi repo, ghi mọi điều chỉnh vào báo cáo. Lỗi cần sửa repo khác phải báo chủ. |
| Tích hợp Git | Được commit, push, mở PR và merge theo chính sách repo. Production do chủ quyết định. Khi merge có thể tự deploy và chưa xác minh được bước duyệt production độc lập, chỉ bàn giao PR. |
| Chủ dữ liệu và credential | Phê duyệt đích danh thao tác xóa, quản lý secret và duyệt tăng ngân sách. Quản trị từ xa qua SSH của chủ instance. |

## 3. Vòng đời công việc

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> inspecting
    inspecting --> done: báo cáo kiểm tra đủ yêu cầu
    inspecting --> awaiting_approval: phát hiện cần sửa
    awaiting_approval --> running: duyệt đúng plan ID và hash
    awaiting_approval --> awaiting_approval: thay plan và cập nhật head
    running --> blocked: hết lượt phục hồi hoặc cần chủ xử lý
    blocked --> running: resume sau khi kiểm tra điều kiện
    running --> waiting_ci: đã mở PR
    waiting_ci --> running: CI lỗi có thể sửa
    waiting_ci --> blocked: cần can thiệp
    waiting_ci --> done: đạt kiểm tra trên SHA hiện tại
    running --> done: bàn giao local đạt nghiệm thu
    done --> [*]
```

- Task kiểm tra phát hiện lỗi phải chờ duyệt plan sửa. Yêu cầu sửa lại plan tạo plan ID mới, plan cũ thành `superseded`. Duyệt ràng buộc với ID và hash của head hiện hành. Step đã đạt chỉ phải chạy lại nếu đầu vào hoặc kết quả dùng để nghiệm thu đã thay đổi.
- Lỗi tạm thời được thử lại có giới hạn. Lỗi repo cần chủ sửa chuyển sang `blocked`, kèm nguyên nhân, bước và hành động tiếp theo. Lệnh mục tiêu `resume <task_id>` kiểm tra lại trước khi tiếp tục. Giữ các khả năng hiện hữu như reject, cancel, expire plan chờ duyệt, reopen và lịch sử retry.
- PR sẵn sàng bàn giao khi nghiệm thu local và mọi kiểm tra bắt buộc áp dụng cho phiên bản hiện tại đã đạt theo chính sách GitHub. Nếu không có kiểm tra bắt buộc, báo cáo ghi rõ. Repo local cần cả commit SHA và báo cáo đối với task sửa code. Bàn giao có thể hoàn tất trước review của người hoặc merge.

## 4. Quy tắc và ngoại lệ

| Quy tắc | Hành vi quan sát được |
|---|---|
| BR-1 · Lặp tool | Đến lần thứ ba liên tiếp dùng cùng tool, xét đối số, kết quả và tiến triển của bước. Đọc ba tệp khác nhau có kết quả mới thì tiếp tục. Lặp vô ích thì ngắt lượt, gửi nguyên nhân và yêu cầu đổi cách làm cho cùng model. Tối đa hai lượt phục hồi mỗi bước. Gặp lại sau đó thì giữ checkpoint và báo blocked. |
| BR-2 · Xóa | Duyệt plan đủ cho tệp mã nguồn được liệt kê rõ đường dẫn, phiên bản và lý do xóa. Thay đổi mục tiêu xóa cần duyệt lại. Xóa dữ liệu người dùng hoặc DB cần phê duyệt riêng cho đúng tập dữ liệu. Chỉ tự dọn tệp tạm thuộc task sau khi giữ bằng chứng và kiểm tra thay đổi chưa lưu. |
| BR-3 · Secret | Owner hoặc công cụ quản lý bí mật thay credential. Engine có thể dùng backend khác đã được phép khi phù hợp; nếu buộc dùng credential lỗi thì báo tên tích hợp và chờ resume. Redact trước khi ghi log hoặc gửi ngữ cảnh. |
| BR-4 · Chi phí | Tổng theo task ID qua mọi plan, retry và resume. Với trần cứng, giữ chỗ chi phí tối đa trước mỗi lượt trả phí, tính cả lượt đang chạy. Backend không xác định được giới hạn trên chỉ dùng khi chính sách chi phí cho phép. Hết ngân sách API thì chuyển sang backend local đã xác minh nếu làm được bước đó. Tăng trần cần chủ duyệt. |
| BR-5 · Xung đột | Mỗi task có worktree riêng. Khi base đổi, chạy lại nghiệm thu liên quan của cả hai task. Nếu hai yêu cầu trái nhau, giữ hai kết quả và nêu điểm cần chủ chọn, kể cả khi Git tự merge sạch. |
| BR-6 · Phạm vi | Mọi điều chỉnh trong repo sau duyệt phải giữ mục tiêu, quyền đã cấp và các điều kiện nghiệm thu. Không tự giảm kiểm thử để đạt kết quả. Mọi thay đổi có thể phát hành production tuân theo giới hạn ở phần 2. |

## 5. Dữ liệu và tích hợp

Ollama local-only là backend local mục tiêu. Chỉ xếp vào loại local đã xác minh khi server tắt cloud, có model trên máy và chạy thử thành công. Claude và AGY có năng lực riêng. Báo cáo ghi backend thực, khả năng quan sát tool, chi phí và kết quả. Tra bằng task ID luôn theo head, tra bằng plan ID trả đúng phiên bản. ID cũ có thể thiếu dữ liệu trước khi di trú. Chi tiết về bằng chứng khôi phục, quyền sở hữu dữ liệu và JSON tương thích nằm trong [thiết kế dữ liệu](DATABASE_DESIGN.md).

## 6. Phi chức năng, vận hành và nghiệm thu

Linux là môi trường nghiệm thu đầu cuối. CI tiếp tục kiểm tra CLI trên Windows. Mặc định một lượt suy luận local trên toàn instance, FIFO giữa các task sẵn sàng, task chờ duyệt hoặc blocked nhường lượt. Đo bộ nhớ, độ trễ hàng đợi và tỷ lệ hoàn thành trước khi tăng song song. Một chủ instance, dịch vụ nội bộ bind loopback. Nhật ký ghi ai, task, bước, quyết định và thời điểm. Giữ cơ chế sandbox, quét secret, audit và giới hạn tần suất đang có. Thử phục hồi từ bản sao ngoài máy là điều kiện tuyên bố có thể chịu mất ổ đĩa. [Kiến trúc vận hành](ARCHITECTURE.md)

### Hợp đồng nghiệm thu bản mục tiêu

Chạy trong repo thử, dùng dữ liệu và credential thử. Các thao tác dưới đây là kịch bản phát hành, chưa phải kết quả kiểm thử của bản hiện tại.

| Lệnh hoặc thao tác | Kết quả mong đợi | Tín hiệu thất bại |
|---|---|---|
| Chạy doctor, gửi task sửa, duyệt plan rồi tra bằng ID cũ | Trước duyệt chỉ đọc. Sau duyệt hoàn tất bằng local đã xác minh, có SHA và báo cáo | Ghi repo trước duyệt, gọi cloud ngoài chính sách hoặc thiếu bằng chứng |
| Duyệt ID/hash cũ sau khi tạo phiên bản mới | Từ chối, head mới vẫn chờ | Worker được phép chạy plan sai |
| Cho tool lặp và cho tool đọc ba tệp khác nhau | Lượt lặp bị ngắt, cùng model thử lại có giới hạn. Việc đọc có tiến triển được tiếp tục | Lặp vô hạn hoặc ngắt nhầm luồng có tiến triển |
| Ngắt listener sau khi remote nhận push hoặc PR, rồi khởi động lại | Cùng task ID tiếp tục từ checkpoint, chỉ một PR | Tạo trùng hoặc coi lỗi mạng là bằng chứng thao tác chưa xảy ra |
| Dùng hết phần ngân sách trả phí rồi resume | Bước phù hợp hoàn tất bằng local, sổ chi phí giữ nguyên trần | Gọi thêm backend trả phí hoặc reset ngân sách |
| Cho khóa Redis thử hết TTL rồi chạy script cũ với task ID | JSON đọc được, trạng thái cuối và head còn đúng | Trả unknown dù có bản ghi bền hoặc phá parser cũ |
| Khôi phục bản sao vào thư mục trống, tra ID và kiểm tra SHA, báo cáo | Đối chiếu được snapshot, hiện rõ thời điểm khôi phục | ID mất liên kết hoặc thiếu artifact mà báo thành công |
| Mở PR thử có CI bắt buộc rồi đổi SHA; kiểm tra repo tự deploy | Chỉ bàn giao theo SHA hợp lệ. Dừng ở PR khi merge sẽ tự deploy production | Dùng CI của commit cũ hoặc kích hoạt production |
