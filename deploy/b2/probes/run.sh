#!/usr/bin/env bash
set -uo pipefail
D=$(cd "$(dirname "$0")" && pwd); . "$D/lib2.sh"
if [[ ${PROBE_NOGUARD:-} == 1 ]]; then echo "WARN PROBE_NOGUARD=1: overrides honoured, uid check skipped; not a valid probe run" >&2; export PROBE_WARNED=1; fi
case ${1:-} in
  b1) set -- 01 02 03 04 05 08 09 10 11 12 13 22;;
  b2) set -- 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15 16 17 18 19 20 22;;
  *) echo "usage: run.sh b1|b2" >&2; exit 98;;
esac
need_agent2; fails=0
for n in "$@"; do out=$(bash "$D/p$n.sh" 2>&1); rc=$?; echo "$out"   # ok = rc 0 + own PASS line, or p22's lone SKIP line
  { (( rc == 0 )) && grep -qx "PASS P${n#0}" <<< "$out"; } || [[ $n == 22 && $out == "SKIP P22 "* && $out != *$'\n'* ]] || fails=$((fails+1)); done
echo "SUMMARY fails=$fails"; exit "$fails"
