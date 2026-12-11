# Sprint 3 — Diff Plan đã duyệt

## 1. Retry và ngân sách

- Trong flow_engine/agents.py:409–410, giữ khả năng truyền session khi caller yêu cầu rõ. Ở vòng retry dòng 586–589, mỗi lần thử lại dùng resume rỗng và prompt gốc kèm loại lỗi ngắn đã lọc. Trace ghi nhận session mới. Giữ backoff, quy tắc pinned/fallback và cộng usage từng lần thử. Xử lý cả trường hợp caller truyền sẵn session.
- Trong .env bật FLOW_BUDGET_CACHE_READ=1 với trọng số 1. Giữ FLOW_PLAN_MAX_TOKENS=3000000. plan.py:492–503 đã có công thức và dòng 571 dùng nó cho ngân sách còn lại. Kiểm tra điểm dừng giữa các lần gọi và retry khi số token đã biết chạm trần. CLI đang chạy có thể vượt trần trước khi trả usage.
- Bổ sung đọc cache.read/cache.write từ sự kiện step_finish ở run_opencode, kiểm tra fixture để tránh đếm trùng input. Hiện adapter chỉ cộng input/output. Kiểm tra usage của attempt lỗi nếu backend cung cấp.
- Sửa kỳ vọng resume ở tests/test_agents.py:105, bổ sung test session sạch từ retry đầu tiên, usage tích lũy, giới hạn mới và cờ tắt trong tests/test_tokens.py, tests/test_plan.py. So cache_read/task và tổng token/task trên cùng tập task, model và điều kiện retry, ghi tỷ lệ hoàn thành. 50–70% là mục tiêu cần đo.

## 2. Kiri

- Bốn log ngày 18/11 báo Kiri is stopped ở bước booting buildkit. Khởi động Kiri, chạy docker buildx inspect kiri-build --bootstrap, yêu cầu node running.
- Task 1794990203795737631 đọc Dockerfile thành công rồi gặp not found khi resolve docker.io/library/debian:bookworm-slim. Chạy docker buildx imagetools inspect docker.io/library/debian:bookworm-slim rồi build lại qua chính kiri-build. Nếu chỉ builder lỗi, kiểm tra registry mirror và kết nối từ node đó.
- Ghi hai chữ ký vào runbook. Giữ 5 task ở report-only cho tới khi build gốc thành công.

## 3. Auto-approve

- plan.py:313 tạo awaiting_approval trước khi có diff. Plan chỉ khai báo danh sách file chưa đủ bằng chứng. Chỉ xét tự duyệt nếu có patch cụ thể, áp dụng được lên base SHA cố định trong worktree cách ly. Nếu luồng hiện tại chưa có patch thì giữ duyệt tay.
- method.py:246 dùng lại is_small cùng bộ lọc đường dẫn và nội dung nhạy cảm của SHIP. Đánh giá toàn bộ patch Git bằng numstat -z và --no-renames, tính tổng thêm + xóa, xét cả tên cũ và mới. Yêu cầu 1–2 file và 0–49 dòng. Từ chối auth, payment, .env, config, mọi thành phần thư mục redis, flow_engine, tests. Kiểm tra không phân biệt hoa thường. Binary, symlink, submodule, mode bất thường, thống kê thiếu hoặc lỗi đều duyệt tay.
- Chỉ tiến trình gate tin cậy quyết định. Dùng chung ràng buộc approve ở plan.py:371, khóa plan hash, base SHA, patch hash. Trước khi áp dụng, đối chiếu lại và chỉ cho áp dụng đúng patch đã duyệt. Bất kỳ sai khác nào quay về duyệt tay trước khi thay đổi repo đích. SHIP vẫn chạy.
- Test 2 file/49 dòng được duyệt, 3 file hoặc 50 dòng cần duyệt tay, từng đường dẫn cấm, rename ra/vào thư mục cấm, xóa guard, binary, thiếu patch và thay patch/base sau duyệt.

## Điều kiện nghiệm thu bổ sung cho ngân sách retry

Ở plan.py:740–749, worker kiểm tra tokens_left trước agents.call rồi mới ghi tổng usage sau khi hàm trả về. Trong thời gian đó, agents.call có thể tự retry nhiều lần. Khi triển khai, đưa ngân sách còn lại vào vòng retry và kiểm tra tổng usage đã biết trước mỗi retry/fallback. Ghi usage về plan đúng một lần. Với các step song song, kiểm tra cả usage vừa ghi từ step khác; ghi rõ khả năng vượt do các request đang chạy chưa trả usage.

Ca nghiệm thu: ngân sách còn 100 token, attempt đầu lỗi transient nhưng báo cache_read=100, cờ tính cache bật. Kỳ vọng backend được gọi đúng một lần và state ghi đúng 100 cache_read. Nếu xuất hiện attempt thứ hai hoặc state ghi 0/200 thì gate thất bại.

Baseline trước triển khai: tests/test_agents.py và tests/test_tokens.py có 19 test pass; hai test API budget lỗi ở fixture fake_api.start do sandbox chặn socket. Hai test này cần chạy lại trong môi trường cho phép loopback.

## Sử dụng sau triển khai

Chạy `flow-task plan "<goal>" --candidate <full-commit-sha>` từ nhánh base sạch. Candidate là commit có đúng một parent bằng HEAD. Khi đủ điều kiện, runner sử dụng chính commit đó trên nhánh kết quả và chạy integration cùng SHIP. Plan thiếu candidate hoặc bị gate từ chối tiếp tục chờ duyệt tay. Trạng thái done của runner và quyết định SHIP được báo riêng.

Gate đối chiếu danh sách file khai báo với diff. Acceptance tự động nhận các lệnh kiểm tra cố định như `test -f <declared-file>`, `git diff --check HEAD^ HEAD`, hoặc pytest trong sandbox khả dụng. Các shell command tùy ý cần duyệt tay. Repo có test thực thi cần sandbox cho gate.

Baseline trước khi listener nạp cấu hình mới: 25 plan đã hoàn tất có cache_read dương, tổng 95.087.880 cache_read trên 111.055.369 token (bao gồm cache). Đối chiếu trên cùng nhóm task và model sau rollout.
