# Public API (de facto) — surface được test giữ

Ngày lập: 2026-12-11 (audit structure C5, finding F8).

## Định nghĩa

"Public API de facto" = tên top-level công khai (không gạch đầu) của các module `flow_engine/*`
mà **không module engine khác gọi đến** nhưng **bị test tham chiếu**. Tức là: production code
không phụ thuộc vào chúng, nhưng suite test dùng chúng làm điểm vào — chúng hoạt động như API
hỗ trợ (supported API surface) dù không có tài liệu chính thức.

Hệ quả thực dụng (audit F8): **không đổi tên, không di chuyển** các tên dưới đây — churn vô ích,
không có lợi về hành vi. Muốn đổi: sửa test cùng commit và ghi trong CHANGELOG.

## Danh sách (46 tên, tính ngày 2026-12-11)

| Module | Tên |
|---|---|
| `flow_engine.agents` | `max_agents`, `ollama_api_key`, `ollama_base`, `ollama_default_model`, `policy_chain`, `run_claude`, `run_ollama`, `run_opencode` |
| `flow_engine.api` | `git_env` |
| `flow_engine.bench` | `BenchError`, `class_of`, `cmd_analyze`, `cmd_change`, `cmd_compare`, `cmd_run`, `latest_run`, `run_task` |
| `flow_engine.bridge_client` | `BridgeClient` |
| `flow_engine.cli` | `doctor_checks` |
| `flow_engine.claims_llm` | `build_prompt` |
| `flow_engine.cost` | `TokenCounter`, `billable`, `billable_tokens`, `token_summary` |
| `flow_engine.engine` | `load_config`, `load_env`, `missing_citations` |
| `flow_engine.gate` | `secrets_builtin` |
| `flow_engine.notify` | `send_email`, `send_telegram`, `smtp_enabled`, `telegram_enabled` |
| `flow_engine.orchestrator` | `apply_routing_to_env`, `route_task` |
| `flow_engine.plan` | `Ctx`, `decide_rescue`, `do_step`, `max_rescues`, `run_claims`, `spawn`, `validate`, `where_text` |
| `flow_engine.queue_store` | `QueueError` |
| `flow_engine.sandbox` | `SandboxStatus` |
| `flow_engine.secrets` | `detect_secrets`, `has_secret` |

## Cách tính lại danh sách (repro)

Duyệt `flow_engine/*.py`, lấy tên `def`/`class` không gạch đầu; một tên là "test-only" khi:

1. Nó xuất hiện trong `tests/`, và
2. Không file `flow_engine/*.py` nào KHÁC module định nghĩa chứa nó.

(Kể cả tham chiếu trong docs — chúng không phải production call. Script tham khảo:
tìm theo 2 điều kiện trên; danh sách biến động theo thời gian, file này là snapshot.)

## Ghi chú

- `cost.billable_tokens` / `cost.billable` / `cost.token_summary` / `cost.TokenCounter` nằm trong
  subset mypy-strict (audit C2) — kiểu của chúng là cam kết công khai.
- `secrets.detect_secrets` / `secrets.has_secret` là nguyên tử fail-closed của gate secrets —
  đổi hành vi của 2 hàm này = đổi chuẩn bảo mật, cần DUYỆT.
- Các tên `bench.cmd_*` là điểm vào CLI của `flow-task bench` — test gọi trực tiếp, không qua
  argparse; giữ ổn định khi sửa CLI.
