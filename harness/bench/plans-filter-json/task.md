# Task: extend `flow-task plans` with --status filter and --json output

In `flow_engine/cli.py`, the `plans` command currently prints one line per plan:
`<id>  <status padded to 18>  <goal[:70]>`.

Extend it with two optional flags:

1. **`--status <status>`** — print only plans whose `state.json` `"status"` field equals `<status>` exactly.
   Without the flag, the output is unchanged (every plan, same format as now).

2. **`--json`** — print exactly one line of valid JSON: an array of objects, each
   `{"id": <str>, "status": <str>, "goal": <str>}` for every plan that passes the filter.
   The array is sorted by `id`. An empty result prints `[]`.
   When both `--status` and `--json` are given, the JSON array contains only the filtered plans.

3. **`--limit <N>`** — print at most N plans (after filtering, sorted by id). N must be a positive integer;
   `--limit 0` or a non-integer is a usage error (exit non-zero, message on stderr).
   Without `--limit`, all matching plans are printed.

Rules:
- Only edit `flow_engine/cli.py`. Do not change any other file.
- The existing `plans` output format (without flags) must not change: `<id>  <status:<18>  <goal[:70]>`.
- Unknown flags after `plans` must be a usage error (non-zero exit), not silently ignored.
- Keep the change small. Follow the existing `if cmd == "plans":` block style.
- The `plan.load()` call that resolves `task_id`-bearing plans must still work (do not break it).