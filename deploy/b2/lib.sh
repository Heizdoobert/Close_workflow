# Sourced by b2_setup.sh and b2_undo.sh from their own staged directory (G13, E-84); not run directly.
# The caller sets B2 (its dir), S (the stage root) and STEPS (+ EXTRA: steps reachable only by --only) first.
set -euo pipefail
unset TMPDIR   # mktemp temps that root installs into /etc must not land in a caller-chosen dir
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
MODE=dry; ONLY=""; MCPMODE=plain; STEP=""; D=""; REMOVED=0; G15_COUNT=0
G15_NAMES=(); G15_NEW=(); G15_TGT=()
R=${B2_ROOT:-}; OWN=(-o root -g root); TESTMODE=0
if [[ -n $R ]]; then TESTMODE=1; OWN=(); fi   # test mode: every host path lives under $B2_ROOT, owners are not set

usage() { echo "usage: $0 [--dry-run|--apply] [--only STEP] [--mcp-mode nested|plain]" >&2; exit 2; }
ok() { echo "ok: $STEP: $*"; }
die() { echo "error: $*" >&2; exit 1; }

parse_args() {
  while (( $# )); do
    case $1 in
      --dry-run) MODE=dry;;
      --apply) MODE=apply;;
      --only) [[ -n ${2:-} ]] || usage; ONLY=$2; shift;;
      --mcp-mode) [[ ${2:-} == nested || ${2:-} == plain ]] || usage; MCPMODE=$2; shift;;
      *) usage;;
    esac
    shift
  done
  local e=""   # print every failed reason, exit 2
  if (( TESTMODE )); then
    # D3: test mode drops owners and the confirm prompt, so it must never run as root
    (( EUID != 0 )) || e+="error: B2_ROOT test mode never runs as root"$'\n'
    [[ $R == /* && $R != / && -d $R ]] || e+="error: B2_ROOT must be an existing absolute directory, not /"$'\n'
  else
    [[ $S =~ ^/root/stage-[0-9a-f]{40}$ ]] || e+="error: not the staged copy (G13): runs only from /root/stage-<40hex>/deploy/b2, not $B2"$'\n'
    if [[ $MODE == apply ]]; then
      (( EUID == 0 )) || e+="error: must run as root for --apply"$'\n'
      [[ "$(stat -c %U:%a -- "$S" 2>/dev/null)" == root:700 ]] || e+="error: stage dir $S must be root:700"$'\n'
    fi
  fi
  [[ -z $e ]] || { printf '%s' "$e" >&2; exit 2; }
  echo "mode: $([[ $MODE == apply ]] && echo apply || echo dry-run)"
}

# Test mode: systemctl is replaced by marker files under $B2_ROOT/run/systemctl/.
if (( TESTMODE )); then
  systemctl() {
    local m=$R/run/systemctl cmd=$1 u; u=${!#}; u=${u%.service}
    case $cmd in
      daemon-reload) mkdir -p "$m"; : > "$m/daemon-reload";;
      enable) mkdir -p "$m"; : > "$m/enable-$u"; : > "$m/start-$u";;
      disable) rm -f -- "${m:?}/enable-${u:?}" "${m:?}/start-${u:?}";;
      is-enabled) [[ -e $m/enable-$u ]];;
      is-active) [[ -e $m/start-$u ]];;
      *) return 2;;
    esac
  }
fi

run() { if [[ $MODE == apply ]]; then echo "do: $STEP: $*"; "$@"; else echo "would: $STEP: $*"; fi; }
meta() { if (( TESTMODE )); then stat -c %a -- "$1" 2>/dev/null || echo none; else stat -c '%a %U:%G' -- "$1" 2>/dev/null || echo none; fi; }
want() { if (( TESTMODE )); then echo "$1"; else echo "$1 root:root"; fi; }
mkd() { if [[ -d $1 && ! -L $1 && "$(meta "$1")" == "$(want 755)" ]]; then :; else run install -d -m 755 "${OWN[@]}" "$1"; fi; }
putf() { local m=$1 src=$2 dst=$3   # mode src dst
  if [[ -f $dst && ! -L $dst ]] && cmp -s -- "$src" "$dst" && [[ "$(meta "$dst")" == "$(want "$m")" ]]; then ok "$dst"
  else run install -D -m "$m" "${OWN[@]}" -- "$src" "$dst"; fi; }
rmx() { if [[ -e $1 || -L $1 ]]; then run rm -r --one-file-system -- "${1:?}"; REMOVED=$((REMOVED+1)); else ok "absent $1"; fi; }
src_ok() { [[ -d $1 && ! -L $1 ]] || die "missing source: $1"; nosymlink "$1"; }   # before any target is touched
nosymlink() { [[ -z "$(find "$1" -name __pycache__ -prune -o -type l -print -quit)" ]] || die "symlink in source tree $1 (L-5)"; }

install_tree() { local src=$1 dst=$2 fm=$3 rel   # L-5, M4: no symlink in src; a file under dst without a src counterpart is removed
  src_ok "$src"; mkd "$dst"
  while IFS= read -r -d '' rel; do mkd "$dst/$rel"; done < <(cd "$src" && find . -mindepth 1 -name __pycache__ -prune -o -type d -printf '%P\0')
  while IFS= read -r -d '' rel; do putf "$fm" "$src/$rel" "$dst/$rel"; done < <(cd "$src" && find . -mindepth 1 -name __pycache__ -prune -o -type f ! -name '*.pyc' -printf '%P\0')
  [[ -d $dst ]] || return 0
  while IFS= read -r -d '' rel; do   # stale dirs first (parents before children), then stale files
    [[ -e $dst/$rel ]] || continue
    [[ -d $src/$rel && $rel != *__pycache__* ]] || run rm -r --one-file-system -- "${dst:?}/${rel:?}"
  done < <(cd "$dst" && find . -mindepth 1 -type d -printf '%P\0')
  while IFS= read -r -d '' rel; do
    [[ -f $src/$rel && ! -L $src/$rel && $rel != *__pycache__* && $rel != *.pyc ]] || run rm -f -- "${dst:?}/${rel:?}"
  done < <(cd "$dst" && find . -mindepth 1 ! -type d -printf '%P\0')
}

# G15: every /etc change is shown as a unified diff and needs an explicit "yes" before it is installed.
g15_init() { [[ -z $D ]] || return 0; if (( EUID == 0 )); then D=$(mktemp -d -p /root); else D=$(mktemp -d); fi; }
g15_cleanup() { [[ -z $D ]] || rmdir -- "$D" 2>/dev/null || true; }
trap g15_cleanup EXIT
g15_add() { local name=$1 new=$2 target=$3 old=$3 rc=0   # name, new content file, target path
  [[ -e $target ]] || old=/dev/null
  g15_init
  diff -u --label "$old" --label "$target (new)" -- "$old" "$new" > "$D/$name.diff" || rc=$?
  if (( rc == 0 )); then rm -f -- "${D:?}/${name:?}.diff"; ok "$target"
  elif (( rc == 1 )); then G15_NAMES+=("$name"); G15_NEW+=("$new"); G15_TGT+=("$target")
  else die "diff failed for $target"; fi; }
g15_confirm() { local ans=""
  if (( TESTMODE )) && [[ ${B2_ASSUME_YES:-} == 1 ]]; then ans=yes
  else { printf 'type yes after reading %s/*.diff: ' "$D" > /dev/tty; read -r ans < /dev/tty; } 2>/dev/null || ans=""; fi
  [[ $ans == yes ]] || { echo "error: G15 not confirmed: nothing installed" >&2; exit 3; }; }
g15_commit() { local pre=${1:-} i n   # optional hook function, run after the confirm and before the installs
  G15_COUNT=${#G15_NAMES[@]}
  if (( G15_COUNT )); then
    if [[ $MODE == apply ]]; then
      for n in "${G15_NAMES[@]}"; do echo "diff: $D/$n.diff"; cat -- "$D/$n.diff"; done
      g15_confirm
    else for n in "${G15_NAMES[@]}"; do echo "would: $STEP: read $D/$n.diff"; done; fi
    [[ -z $pre ]] || "$pre"
    for i in "${!G15_NAMES[@]}"; do run install -D -m 644 "${OWN[@]}" -- "${G15_NEW[$i]}" "${G15_TGT[$i]}"; done
  fi
  G15_NAMES=(); G15_NEW=(); G15_TGT=(); }

steps_main() { local s list=("${STEPS[@]}")
  [[ -z $ONLY || " ${STEPS[*]} ${EXTRA[*]:-} " == *" $ONLY "* && $ONLY != *" "* ]] || { echo "unknown step: $ONLY" >&2; usage; }
  [[ -z $ONLY ]] || list=("$ONLY")
  for s in "${list[@]}"; do STEP=$s; echo "== step $s =="; "step_${s//-/_}"; done; }
