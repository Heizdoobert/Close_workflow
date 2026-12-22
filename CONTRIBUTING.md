# Contributing

Thank you for helping improve this project.

## Setup

1. Use Python 3.10 or newer. Install the test dependency and pinned static tools:

   ```bash
   python3 -m pip install -e ".[test]" "ruff==0.17.6" "mypy==1.20.2"
   ```

2. Run the test and static checks from the repository root:

   ```bash
   python3 -m pytest -q
   ruff check .
   mypy flow_engine/secrets.py flow_engine/claims.py flow_engine/cost.py flow_engine/apiprice.py flow_engine/result.py flow_engine/apilog.py flow_engine/resp.py flow_engine/notify.py flow_engine/method.py flow_engine/plantokens.py flow_engine/planprompts.py flow_engine/backend_config.py flow_engine/planbase.py
   ```

   The whole suite must pass before you open a pull request.

3. To run the static checks before each commit, enable the tracked Git hook:

   ```bash
   git config core.hooksPath .githooks
   ```

   The hook checks the whole working tree and fails if Ruff or mypy is missing.
   VS Code users get Ruff diagnostics and Pylance basic type diagnostics while
   editing with the recommended extensions and `.vscode/settings.json`. Pylance
   is additional feedback; the pinned mypy command above is the type gate.
   See [static analysis policy](docs/static-analysis-policy.md) for coverage and limits.

## Making a change

- Every change needs a test. A bug fix needs a test that fails without the fix.
  A new behaviour needs a test that fails before the behaviour exists.
- Acceptance commands must check behaviour. A command that always succeeds
  (`true`, `echo`, `exit 0`) or only checks that a file exists does not prove
  anything. Assert on the output or the effect instead.
- Do not weaken or delete an existing test to make a change pass. Explain in the
  pull request why a test must change.
- Keep the runtime stdlib only. Do not add a runtime dependency without
  discussing it in an issue first.
- Do not commit secrets, tokens or live data. Use placeholders in examples.

## Pull requests

- Keep each pull request to one purpose and describe what changed and why.
- List the test command you ran and its result.
- Update `CHANGELOG.md` under `Unreleased` for any user-visible change.

## Reporting security issues

Do not file a public issue for a vulnerability. Follow [SECURITY.md](SECURITY.md).
