# Sprint 3

- [x] Người dùng duyệt Diff Plan.
- [x] Retry bằng session sạch, bật ngân sách cache và bổ sung test usage.
- [x] Phân tích năm log Kiri và ghi runbook.
- [ ] Chạy lại build gốc trên host có quyền truy cập Kiri và registry. — 2026-12-08: từ sandbox đã giải quyết được 2/3 blocker (Kiri engine started qua `kiri start` + `sudo kiri host-access agent`; registry DNS OK — `imagetools inspect docker.io/library/debian:bookworm-slim` trả manifest). Blocker còn lại: MỌI container mới (kể cả hello-world) fail `mount rootfs: Operation not permitted` — sandbox namespace chặn mount, cần chạy build từ host session có root thật. Chi tiết: docs/kiri-build.md §2026-12-08.
- [x] Gate cho patch nhỏ, kiểm tra SHA, hard-block và integration/SHIP.
- [ ] Đo mức giảm token trên cùng tập task chạy thật sau khi listener nạp cấu hình. — PENDING quota agy: listener ĐÃ restart với code mới (verified: `_task_workdir(message, tid='')` signature + log listener sống 08:20-08:26), nhưng backend duy nhất cấu hình là agy:gemini-4-hydrogen-xhigh đang 429 (reset ~6 ngày, xác nhận 08/12: "Resets in 144h") → mọi task fail tokens=0. Ollama proxy 10.69.0.217:11436 ĐÃ VERIFY hoạt động với x-api-key (08/12: raw HTTP + engine path `agents.run_ollama` đều OK — model qwen4:35b-a3b trả đúng nội dung, tokens đếm đúng; commit fdfe64b); port 11434 raw timeout. Khi quota agy hồi: enqueue cùng tập task, đối chiếu với baseline reports/sprint1_analysis.md (60.9M tokens, cache_read share 92-95%).
