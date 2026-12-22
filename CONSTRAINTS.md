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
  (pin 1.x chọn khi floor còn là 3.9).
- Phần còn lại của repo chưa bắt buộc strict — mở rộng dần, mỗi lần 1 module, CI xanh trước khi merge.

## 3. Tương thích và phụ thuộc

- Python floor: **3.10** (nâng từ 3.9: pytest >= 9.0.3, bản vá CVE-2025-71176, cần 3.10). Không dùng cú pháp 3.11+
  (`except*`...) trừ khi file đã có `from __future__ import annotations`.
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

## 6. Judgment vs deterministic floor

(a) Deterministic floor. A gate, test or tool decides these. Model judgment never overrides them:
- acceptance exit code: `flow_engine/plan.py:879` (`accept`)
- secrets: `flow_engine/gate.py:139` (`secrets_builtin`), `flow_engine/secrets.py:68` (`detect_secrets`)
- constraints and weakened bar: `flow_engine/gate.py:81` (`constraints`)
- blast radius: `flow_engine/gate.py:150` (`blast_radius`)
- security and code-verify: `flow_engine/audit.py:56` (`hardening`), `flow_engine/audit.py:170` (`verify`). A hard finding blocks: retry of the step and a SHIP blocker. A soft finding is a recommendation only.
- claims file:line and pins: `flow_engine/audit.py:133-165` (`claims`) checks only that the cited file exists, the line is within its length, and the pin appears in a manifest. It does not check what the text says.
- answer not in the schema: `not_run`, `flow_engine/method.py:172` (`parse_review`, def 167) and `flow_engine/method.py:284` (`parse_persona`, def 279)
- merge decision: `flow_engine/method.py:306` (`decide`)

(b) Judgment zones. A model's view is used only with evidence attached:
- review and persona finding text: a finding is kept only when its file is in the diff (`flow_engine/method.py:177` for review, `flow_engine/method.py:285` for personas). Its line and text are not verified.
- root cause and spec: presence is checked and the row says MỘT PHẦN (`flow_engine/method.py:220`, the `has` helper). Truth is not checked. `flow_engine/method.py:41` (`problems`) checks only that each part is present and long enough, that a research file exists, and that alternatives and blast_radius have their fields.
- interview confidence: the agent's own number, `flow_engine/interview.py:148` (`_parse`)
- scout note: unverified text; only the quote is checked, `flow_engine/method.py:135` (`parse_scout`)
- planner decomposition: checked for shape and acceptance rules only, `flow_engine/plan.py:142` (`validate`), called from `flow_engine/plan.py:394` (`create`)
- claims_llm verdict: the model's verdict is produced at `flow_engine/claims_llm.py:86` (`review`). It blocks only when the verdict is mismatch and verifiable is true (`flow_engine/method.py:362`); otherwise it is a recommendation.

- step handoff citations (`flow_engine/claims.py` `build_handoff`): a `file:line "quote"` is verified only for the quote being verbatim in that file; the line is corrected, nothing is blocked. Unverified citations are tagged `[UNVERIFIED]` for the dependent steps.
- claims content check (optional, `FLOW_CLAIM_CONTENT=1`): an LLM judges whether the cited lines support each claim. Judgment, not a floor: advisory, it never blocks SHIP or fails a step (`flow_engine/claims_llm.py` `content_review`).

(c) Convention. Any claim not backed by a citation or check output is marked `[UNVERIFIED]`.
Missing evidence goes to the user as a question. It is never guessed.
