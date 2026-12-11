# CONSTRAINTS.md — chất lượng tối thiểu của repo này

Ký quỹ ngày 2026-12-11 (audit structure C5, DUYỆT bởi user). Mọi PR/commit — người hay agent —
phải giữ các ràng buộc dưới đây. Xong một việc = các lệnh kiểm tra tương ứng chạy THẬT và xanh,
không phải cam kết bằng lời. Số mặc định đã được duyệt cùng ngày; đổi số nào thì sửa file này
và ghi lý do trong CHANGELOG.

## 1. Kiểm thử (test)

- Full suite `pytest -q` phải xanh (baseline khi ký quỹ: 921 passed / 6 skipped trên Python 3.11).
- Không được XÓA test hoặc thêm `skip`/`xfail`/`suppress` để cho xanh — gate constraints đã chặn
  dạng này trong plan flow; áp dụng như nhau cho mọi thay đổi.
- Mỗi hành vi mới (feature/fix) có ít nhất 1 test mới; sửa bug bắt buộc có test tái hiện lỗi trước khi sửa.
- Chạy lại full suite giữa các commit khi refactor nhiều file (không gộp nhiều thay đổi vào 1 commit mù).

## 2. Lint và kiểu (static checks)

- `ruff check .` theo config repo (`[tool.ruff]` trong pyproject.toml) phải sạch.
- `mypy` strict trên subset thuần `flow_engine.{secrets, claims, cost, apiprice}`
  (`[tool.mypy]` trong pyproject.toml) phải sạch; chạy bằng mypy 1.x pin trong CI
  (mypy 2.x không hỗ trợ target 3.9).
- Phần còn lại của repo chưa bắt buộc strict — mở rộng dần, mỗi lần 1 module, CI xanh trước khi merge.

## 3. Tương thích và phụ thuộc

- Python floor: **3.9**. Không dùng cú pháp 3.10+ (`X | Y` ở vị trí được evaluate lúc chạy,
  match/case...) trừ khi file đã có `from __future__ import annotations`.
- Runtime dependencies: chỉ `tomli` cho Python < 3.11 (theo pyproject.toml).
  **Thêm phụ thuộc runtime mới = cần DUYỆT** (dev-dependency như mypy/ruff/pytest không cần,
  nhưng vẫn phải pin version trong CI).
- Không bao giờ commit secret (token, key, password): gate secrets fail-closed (gitleaks + regex tích hợp).

## 4. Hành vi (behavior)

- Refactor = giữ hành vi; thay đổi hành vi = feature, phải đi qua spec + test riêng.
- Plan flow: `approve` đóng băng plan bằng hash — sửa `plan.json` sau duyệt làm runner từ chối chạy.
  Đây là invariant, không được "làm mềm" để tiện.
- Xóa code: bắt buộc kèm reference proof (grep toàn repo, kể cả tests/harness/docs) trước khi xóa.
- Đồ thị import của `flow_engine` phải acyclic (kể cả import lazy trong hàm) — guard:
  `tests/test_import_acyclic.py` (chạy trong full suite). Tạo import mới đóng vòng lặp thì sửa bằng
  leaf module hoặc call-time seam (mẫu: audit C3 — `planbase.py`, `engine.set_log_sink`,
  `interview.set_create`...), không bỏ test hay thêm noqa.
- `plans/` không bao giờ tự xóa; cleanup chỉ đụng worktree và branch `flowstep/*` của plan đã xong.

## 5. Quy trình (process)

- Branch mới cắt từ `origin/main` (không cắt từ local main cũ).
- Mỗi commit 1 việc, tự rollback được; CI xanh trước merge (test 3 chân Python + mypy + secrets + installer smoke).
- Báo cáo kết quả theo GÌ / TAI SAO / BẰNG CHỨNG; bằng chứng = output thật của lệnh, không mô tả.
- Lệnh kiểm tra chất lượng chuẩn của repo:
  - `pytest -q` (full suite)
  - `ruff check .`
  - `mypy flow_engine/secrets.py flow_engine/claims.py flow_engine/cost.py flow_engine/apiprice.py`
