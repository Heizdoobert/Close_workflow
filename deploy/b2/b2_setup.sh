#!/usr/bin/env bash
# b2_setup.sh: B2 setup (flowexec code and units, agent-bridge code and cli, managed MCP entry, repos list, probes).
# Usage: b2_setup.sh [--dry-run|--apply] [--only STEP] [--mcp-mode nested|plain]   (default dry-run, plain)
# Run only the staged, root-owned copy (G13): sudo bash /root/stage-<commit>/deploy/b2/b2_setup.sh
# Steps: install bridge claude unit cli mcp repos probes start; listen-start only by --only listen-start.
# Test mode: B2_ROOT=<dir> puts every host path under <dir> (non-root only); see lib.sh.
#
# ## Rollback
# 1. sudo bash /root/stage-<commit>/deploy/b2/b2_undo.sh --dry-run   (read every line)
# 2. sudo bash /root/stage-<commit>/deploy/b2/b2_undo.sh --apply
# b2_undo.sh restores the .b2bak backups (managed-mcp.json, B1 probes) and keeps an edited repos.list.
B2=$(cd -P -- "$(dirname -- "$0")" && pwd -P); S=$(cd -P -- "$B2/../.." && pwd -P)
STEPS=(install bridge claude unit cli mcp repos probes start); EXTRA=(listen-start)
. "$B2/lib.sh"; cd /
BD=$S/deploy/b2; MCPF=$R/etc/agent-claude-code/managed-mcp.json; PD=$R/var/lib/agent-bridge/probes
MERGE_PY='import json, sys
src, entry, dst = sys.argv[1:4]
with open(src) as f:
    d = json.load(f)
d.setdefault("mcpServers", {})["agent-bridge"] = json.loads(entry)
with open(dst, "w") as f:
    f.write(json.dumps(d, indent=2, sort_keys=True) + "\n")'

step_install() { src_ok "$S/flow_engine"; mkd "$R/opt/flowexec"; mkd "$R/opt/flowexec/close_workflow"
  install_tree "$S/flow_engine" "$R/opt/flowexec/close_workflow/flow_engine" 644; }

step_bridge() { src_ok "$S/flow_engine/agentbridge"; mkd "$R/opt/agent-bridge"; mkd "$R/opt/agent-bridge/flow_engine"   # GAP-5: no flow_engine/__init__.py here (namespace package)
  install_tree "$S/flow_engine/agentbridge" "$R/opt/agent-bridge/flow_engine/agentbridge" 644; }

step_claude() { local src=$R/opt/claude-code/claude
  [[ -f $src ]] || die "missing $src (B1 installs it)"
  mkd "$R/opt/flowexec"; mkd "$R/opt/flowexec/claude"
  putf 755 "$src" "$R/opt/flowexec/claude/claude"; }

step_unit() { local u
  for u in flowexec.service flowexec-listen.service; do g15_add "$u" "$BD/$u" "$R/etc/systemd/system/$u"; done
  g15_commit
  (( G15_COUNT == 0 )) || run systemctl daemon-reload; }

step_cli() { putf 755 "$BD/agent-bridge" "$R/usr/local/bin/agent-bridge"; }

mcp_backup() { [[ -e $MCPF.b2bak ]] || run cp -p -- "$MCPF" "$MCPF.b2bak"; }
step_mcp() { local entry   # F-11, GAP-5: merge our server entry, keep every other key
  [[ -f $MCPF ]] || die "missing $MCPF (B1 installs it)"
  entry=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$S" /usr/bin/python3.11 -s -P -m flow_engine.agentbridge.plan_submit --print-entry "$MCPMODE")
  g15_init
  /usr/bin/python3.11 -I -c "$MERGE_PY" "$MCPF" "$entry" "$D/managed-mcp.json.new"
  g15_add managed-mcp.json "$D/managed-mcp.json.new" "$MCPF"
  g15_commit mcp_backup
  rm -f -- "${D:?}/managed-mcp.json.new"; }

repos_dir() { [[ -d $R/etc/flowexec ]] || run install -d -m 755 "${OWN[@]}" "$R/etc/flowexec"; }
step_repos() { local t=$R/etc/flowexec/repos.list   # GAP-21/F-22: never overwrite an existing list
  if [[ -e $t || -L $t ]]; then ok "$t present, left alone"; return 0; fi
  g15_init; printf 'Agent_system\nClose_workflow\n' > "$D/repos.list.new"
  g15_add repos.list "$D/repos.list.new" "$t"
  g15_commit repos_dir
  rm -f -- "${D:?}/repos.list.new"; }

step_probes() { local f t r   # F-4: run.sh and lib2.sh come from T8; an overwritten B1 file is kept once as .b2bak
  [[ -d $BD/probes ]] || die "missing $BD/probes"
  for r in run.sh lib2.sh; do [[ -f $BD/probes/$r ]] || die "missing $BD/probes/$r (T8 ships it)"; done
  nosymlink "$BD/probes"
  while IFS= read -r -d '' f; do t=$PD/$f
    if [[ -e $t && ! -e $t.b2bak ]] && ! cmp -s -- "$BD/probes/$f" "$t"; then run cp -p -- "$t" "$t.b2bak"; fi
    putf 755 "$BD/probes/$f" "$t"
  done < <(cd "$BD/probes" && find . -maxdepth 1 -type f -printf '%P\0'); }

svc_start() { local u=$1
  if systemctl is-enabled -q "$u" 2>/dev/null && systemctl is-active -q "$u" 2>/dev/null; then ok "$u enabled and active"
  else run systemctl enable --now "$u"; fi; }
step_start() { svc_start flowexec; }
step_listen_start() { svc_start flowexec-listen; }

parse_args "$@"; steps_main
