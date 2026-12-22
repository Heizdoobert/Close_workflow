# Static analysis policy and module gap map

This snapshot is for the Python package at `flow_engine/` on 2026-12-11. The
supported floor is Python 3.10 (`pyproject.toml`). Ruff 0.17.6 checks the whole
repository. Mypy 1.20.2 checks the listed strict subset in CI. VS Code uses
Ruff diagnostics and Pylance basic type checking for edit-time feedback;
Pylance is supplemental and does not replace the pinned mypy gate.

## Module inventory

`Returns` counts AST `def`/`async def` nodes with return annotations, including
nested methods and functions. It measures annotation coverage, not correctness.
The current tree has 525 definitions, 174 annotated; before this bounded
typing batch it had 525 definitions, 171 annotated.
`CI` means the module is an explicit mypy target; `Override` means strict is
configured but the module is not an explicit CI target; `Open` means neither.
Every module is covered by repository-wide Ruff and the static import tests.

| Module | Returns | Mypy |
| --- | ---: | --- |
| `__init__` | 0/0 | Open |
| `__main__` | 0/0 | Open |
| `agents` | 4/34 | Open |
| `api` | 0/11 | Open |
| `apiclient` | 0/7 | Open |
| `apilog` | 1/1 | CI |
| `apiprice` | 3/3 | CI |
| `audit` | 0/9 | Open |
| `auditlog` | 3/3 | Override |
| `backend_config` | 1/1 | CI |
| `backup` | 0/9 | Open |
| `bench` | 0/35 | Open |
| `bridge` | 6/17 | Open |
| `bridge_client` | 0/13 | Open |
| `claims` | 10/10 | CI |
| `claims_llm` | 0/7 | Open |
| `cleanup` | 6/6 | Override |
| `cli` | 0/7 | Open |
| `cost` | 46/46 | CI |
| `doctor_api` | 0/1 | Open |
| `engine` | 3/29 | Open |
| `gate` | 0/13 | Open |
| `hello_bench` | 0/1 | Open |
| `intake` | 0/15 | Open |
| `interview` | 0/15 | Open |
| `journal` | 0/8 | Open |
| `method` | 28/28 | CI |
| `notify` | 9/9 | CI |
| `orchestrator` | 6/7 | Open |
| `patch_approval` | 0/2 | Open |
| `plan` | 0/90 | Open |
| `planbase` | 2/2 | CI |
| `plangit` | 8/8 | Open |
| `planprompts` | 0/0 | CI |
| `plantokens` | 3/3 | CI |
| `queue_store` | 0/25 | Open |
| `resp` | 4/4 | CI |
| `result` | 0/0 | CI |
| `sandbox` | 12/24 | Open |
| `secrets` | 10/10 | CI |
| `selftest` | 0/3 | Open |
| `triage` | 9/9 | Override |

The 13 explicit CI targets have a clean mypy run. `auditlog`, `cleanup`, and
`triage` have strict overrides but are not explicit CI targets because their
transitive engine closure is not strict-clean (see `.github/workflows/ci.yml`
and `pyproject.toml`). Expanding those targets needs a separate bounded typing
change. Annotated `plangit` is also outside the gate; the R2 audit records four
Windows-only `msvcrt` attribute errors. Do not add ignores to force it in.

## Import and export policy

- Ruff's `F` rules catch undefined and unused names. `I` sorts imports, and
  `RUF100` rejects unused `noqa` comments (`pyproject.toml`). The three F401
  `noqa` sites in `flow_engine/plan.py` preserve public re-exports.
- `tests/test_import_acyclic.py` rejects cycles in the package, including
  imports inside functions. `tests/test_static_imports.py` rejects missing
  statically named internal module targets and missing names in explicit
  `from flow_engine... import ...` statements. It also checks that each static
  import root is known stdlib or `flow_engine`, or is the declared conditional
  `tomli` dependency. A new stdlib root needs a Python 3.10/platform check;
  a new third-party root needs a reviewed dependency declaration.
- These AST checks cannot prove dynamically constructed imports or runtime
  attributes. The public surface in `docs/public-api.md` includes test-facing
  names that may look unused in production modules. No automated unused-public-
  definition deletion is authorized: follow `CONSTRAINTS.md` and prove references
  across source, tests, harness, and docs before any removal. `__all__` is not
  a package-wide barrel contract here; `plan.py` has deliberate re-exports.

## Feedback and verification

Run `ruff check .`, the exact mypy target command in `CONTRIBUTING.md`, and
`pytest -q` before review. The opt-in `.githooks/pre-commit` runs Ruff and
mypy on the whole working tree. CI runs Ruff, mypy, the test matrix, installer
smoke, and secrets scan. The VS Code settings request workspace Pylance basic
diagnostics plus Ruff lint diagnostics using the project configuration; they
do not auto-fix files. The editor must be running with the recommended
extensions to observe live feedback. Static commands and tests remain the
reproducible gate if an editor is unavailable.

Sources and confidence: package counts come from a Python AST scan of
`flow_engine/*.py` (high for syntax counts, limited for semantic typing);
gate scope comes from `pyproject.toml`, `.github/workflows/ci.yml`, and the
two import test files (high); protected exports come from `docs/public-api.md`
(high for its documented snapshot, limited for untested external callers).
