#!/usr/bin/env bash
# b2_undo.sh: undo b2_setup.sh, steps in reverse order.
# Usage: b2_undo.sh [--dry-run|--apply] [--only STEP] [--mcp-mode ignored]   (default dry-run)
# Run only the staged, root-owned copy (G13): sudo bash /root/stage-<commit>/deploy/b2/b2_undo.sh
#
# ## Rollback
# This script is the rollback of b2_setup.sh: run it with --dry-run first (read every line), then --apply.
# To undo this undo, rerun the staged b2_setup.sh (--dry-run, then --apply).
# B1 files stay: /opt/claude-code, managed-mcp.json (restored from .b2bak), the B1 probes (restored from .b2bak).
B2=$(cd -P -- "$(dirname -- "$0")" && pwd -P); S=$(cd -P -- "$B2/../.." && pwd -P)
STEPS=(listen-start start probes repos mcp cli unit claude bridge install)
. "$B2/lib.sh"; cd /
BD=$S/deploy/b2; MCPF=$R/etc/agent-claude-code/managed-mcp.json; PD=$R/var/lib/agent-bridge/probes

svc_stop() { local u=$1
  if systemctl is-enabled -q "$u" 2>/dev/null || systemctl is-active -q "$u" 2>/dev/null; then run systemctl disable --now "$u"
  else ok "$u not enabled"; fi; }
step_listen_start() { svc_stop flowexec-listen; }
step_start() { svc_stop flowexec; }

step_probes() { local f t   # restore the B1 file, else remove ours; a file that is no longer ours is kept
  [[ -d $BD/probes ]] || die "missing $BD/probes"
  nosymlink "$BD/probes"
  while IFS= read -r -d '' f; do t=$PD/$f
    if [[ -e $t.b2bak ]]; then run mv -f -- "$t.b2bak" "$t"
    elif [[ ! -e $t && ! -L $t ]]; then ok "absent $t"
    elif cmp -s -- "$BD/probes/$f" "$t"; then run rm -f -- "${t:?}"
    else echo "keep: $t (not the B2 file)"; fi
  done < <(cd "$BD/probes" && find . -maxdepth 1 -type f -printf '%P\0'); }

step_repos() { local t=$R/etc/flowexec/repos.list
  if [[ ! -e $t && ! -L $t ]]; then ok "absent $t"
  elif [[ -f $t ]] && [[ "$(cat -- "$t"; echo x)" == $'Agent_system\nClose_workflow\nx' ]]; then run rm -f -- "${t:?}"
  else echo "keep: $t (changed)"; fi; }

step_mcp() {
  if [[ -e $MCPF.b2bak ]]; then
    g15_add managed-mcp.json "$MCPF.b2bak" "$MCPF"
    g15_commit
    run rm -f -- "${MCPF:?}.b2bak"
  else ok "no backup $MCPF.b2bak"; fi; }

step_cli() { rmx "$R/usr/local/bin/agent-bridge"; }
step_unit() { local u; REMOVED=0
  for u in flowexec.service flowexec-listen.service; do rmx "$R/etc/systemd/system/$u"; done
  (( REMOVED == 0 )) || run systemctl daemon-reload; }
step_claude() { rmx "$R/opt/flowexec/claude"; }
step_bridge() { rmx "$R/opt/agent-bridge"; }
step_install() { rmx "$R/opt/flowexec"; }

parse_args "$@"; steps_main
