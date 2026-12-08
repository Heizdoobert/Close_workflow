# Sprint 3

- [x] Người dùng duyệt Diff Plan.
- [x] Retry bằng session sạch, bật ngân sách cache và bổ sung test usage.
- [x] Phân tích năm log Kiri và ghi runbook.
- [ ] Chạy lại build gốc trên host có quyền truy cập Kiri và registry. — 2026-12-08: từ sandbox đã giải quyết được 2/3 blocker (Kiri engine started qua `kiri start` + `sudo kiri host-access agent`; registry DNS OK — `imagetools inspect docker.io/library/debian:bookworm-slim` trả manifest). Blocker còn lại: MỌI container mới (kể cả hello-world) fail `mount rootfs: Operation not permitted` — sandbox namespace chặn mount, cần chạy build từ host session có root thật. Chi tiết: docs/kiri-build.md §2026-12-08.
- [x] Gate cho patch nhỏ, kiểm tra SHA, hard-block và integration/SHIP.
- [ ] Đo mức giảm token trên cùng tập task chạy thật sau khi listener nạp cấu hình. — PENDING restart: listener đang chạy code cũ (deployed_commit 18a6a5f); cần user chạy `systemctl --user restart flow-listener` trên host, rồi enqueue cùng tập task và đối chiếu tokens (data gốc: reports/sprint1_analysis.md — 60.9M tokens, 2 plans). Lưu ý: agy quota đang 429 (reset ~6 ngày) nên phép đo token agy phải chờ quota hồi.
