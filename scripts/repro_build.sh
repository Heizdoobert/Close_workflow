#!/usr/bin/env bash
# Reproducible-build check: build the wheel of HEAD twice, each time in a fresh directory from `git archive`,
# and fail (exit 1) when the sha256 differs. SOURCE_DATE_EPOCH pins archive timestamps to the commit time.
# Needs `build` and `setuptools` in $PYTHON (--no-isolation: no network fetch, no ensurepip).
# REPRO_TEST_TAMPER=1 appends one byte to the second wheel, so the mismatch path can be tested.
set -euo pipefail

PY="${PYTHON:-python3}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SOURCE_DATE_EPOCH="$(git -C "$ROOT" log -1 --format=%ct)"
export SOURCE_DATE_EPOCH

build_once() {  # $1 = label, $2 = "tamper" to corrupt the wheel; prints the wheel's sha256 on stdout
    local src out whls
    src="$(mktemp -d)"
    out="$(mktemp -d)"
    git -C "$ROOT" archive HEAD | tar -x -C "$src"
    if ! (cd "$src" && "$PY" -m build --no-isolation --wheel --outdir "$out" . > "$out.log" 2>&1); then
        cat "$out.log" >&2
        echo "$1: build failed" >&2
        exit 1
    fi
    whls=("$out"/*.whl)
    if [ "${#whls[@]}" -ne 1 ] || [ ! -f "${whls[0]}" ]; then
        echo "$1: expected exactly one wheel in $out" >&2
        exit 1
    fi
    if [ "${2:-}" = "tamper" ]; then
        printf 'x' >> "${whls[0]}"
    fi
    "$PY" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "${whls[0]}"
}

h1="$(build_once first)"
h2="$(build_once second "${REPRO_TEST_TAMPER:+tamper}")"
echo "build 1 sha256: $h1"
echo "build 2 sha256: $h2"
if [ "$h1" != "$h2" ]; then
    echo "REPRODUCIBILITY FAILED: the two builds of $(git -C "$ROOT" rev-parse --short HEAD) differ" >&2
    exit 1
fi
echo "reproducible: identical wheels"
