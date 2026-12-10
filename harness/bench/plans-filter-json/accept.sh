#!/bin/bash
# reward: flow-task plans supports --status, --json, --limit with correct filtering and usage errors
set -euo pipefail
repo="$PWD"
home="$(mktemp -d)"
trap 'rm -rf "$home"' EXIT

# --- fixture: three plans with different statuses ---
mkdir -p "$home/plans"
for spec in "p-aaa:done:goal alpha" "p-bbb:failed:goal beta" "p-ccc:done:goal gamma"; do
  IFS=: read -r id status goal <<<"$spec"
  mkdir -p "$home/plans/$id"
  printf '{"id": "%s", "status": "%s", "goal": "%s"}\n' "$id" "$status" "$goal" > "$home/plans/$id/state.json"
done

run() { FLOW_HOME="$home" PYTHONPATH="$repo" python3 -m flow_engine plans "$@"; }

# --- 1. no flags: unchanged, all three plans, sorted by id ---
all="$(run)"
grep -q "p-aaa" <<<"$all"
grep -q "p-bbb" <<<"$all"
grep -q "p-ccc" <<<"$all"

# --- 2. --status done: only the two done plans ---
only="$(run --status done)"
grep -q "p-aaa" <<<"$only"
grep -q "p-ccc" <<<"$only"
if grep -q "p-bbb" <<<"$only"; then echo "--status done leaked p-bbb" >&2; exit 1; fi

# --- 3. --json: one valid JSON line, array sorted by id ---
json_line="$(run --json)"
python3 -c "
import json, sys
line = sys.argv[1]
arr = json.loads(line)
assert isinstance(arr, list), arr
assert [o['id'] for o in arr] == sorted(o['id'] for o in arr), arr
assert {o['id'] for o in arr} == {'p-aaa', 'p-bbb', 'p-ccc'}, arr
assert all(set(o) == {'id', 'status', 'goal'} for o in arr), arr
" "$json_line"

# --- 4. --status done --json: filtered array ---
json_filtered="$(run --status done --json)"
python3 -c "
import json, sys
arr = json.loads(sys.argv[1])
assert [o['id'] for o in arr] == ['p-aaa', 'p-ccc'], arr
assert all(o['status'] == 'done' for o in arr)
" "$json_filtered"

# --- 5. --limit 2: at most two plans ---
limited="$(run --limit 2)"
count=$(grep -c "p-" <<<"$limited" || true)
if [ "$count" -ne 2 ]; then echo "--limit 2 gave $count lines" >&2; exit 1; fi

# --- 6. usage errors: --limit 0, --limit abc, unknown flag ---
if run --limit 0 >/dev/null 2>&1; then echo "--limit 0 must fail" >&2; exit 1; fi
if run --limit abc >/dev/null 2>&1; then echo "--limit abc must fail" >&2; exit 1; fi
if run --bogus-flag >/dev/null 2>&1; then echo "unknown flag must fail" >&2; exit 1; fi

# --- 7. --status with no match: empty output, exit 0 ---
empty="$(run --status nonexistent)"
if [ -n "$empty" ]; then echo "empty filter must print nothing" >&2; exit 1; fi
empty_json="$(run --status nonexistent --json)"
python3 -c "import json,sys; assert json.loads(sys.argv[1]) == []" "$empty_json"

echo "plans-filter-json: all assertions passed"