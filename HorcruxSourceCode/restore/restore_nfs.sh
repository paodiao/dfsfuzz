#!/usr/bin/env bash
# NFS restore: restore the server-side export directory.
# No client unmount, no nfsd restart, no NFS connection teardown.
# Usage: bash restore_nfs.sh [--dry-run]

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=restore_common.sh
source "$SCRIPT_DIR/restore_common.sh"

trap 'log "restore_nfs failed at line ${LINENO}"' ERR

parse_dry_run_args "$@"
load_conf
require_root
check_dfs_type nfs

: "${NFS_SERVER:=local}"
: "${NFS_DELETE_TIMEOUT_SEC:=60}"
: "${NFS_RSYNC_TIMEOUT_SEC:=60}"
: "${NFS_SSH_BIN:=ssh}"
: "${NFS_SSH_OPTS:=-o StrictHostKeyChecking=no}"

guard_nonroot_path "${NFS_EXPORT_TOP:-}" "NFS_EXPORT_TOP"
guard_nonroot_path "${NFS_BASELINE:-}" "NFS_BASELINE"
guard_top "$NFS_EXPORT_TOP" "NFS_EXPORT_TOP"
if [[ "$NFS_SERVER" == "local" ]]; then
  require_realpath
  require_dir "$NFS_EXPORT_TOP"
  require_dir "$NFS_BASELINE"
  NFS_EXPORT_TOP="$(canonical_existing_path "$NFS_EXPORT_TOP")"
  NFS_BASELINE="$(canonical_existing_path "$NFS_BASELINE")"
  guard_top "$NFS_EXPORT_TOP" "NFS_EXPORT_TOP"
  guard_nonroot_path "$NFS_EXPORT_TOP" "NFS_EXPORT_TOP"
  guard_nonroot_path "$NFS_BASELINE" "NFS_BASELINE"
fi
if path_within "$NFS_EXPORT_TOP" "$NFS_BASELINE" || \
   path_within "$NFS_BASELINE" "$NFS_EXPORT_TOP"; then
  die "NFS_BASELINE '$NFS_BASELINE' and NFS_EXPORT_TOP '$NFS_EXPORT_TOP' contain each other"
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "NFS restore DRY-RUN (no changes will be made)"
fi

restore_local() {
  require_dir "$NFS_EXPORT_TOP"
  require_dir "$NFS_BASELINE"
  log "NFS restore: clear $NFS_EXPORT_TOP"
  run_cmd timeout "$NFS_DELETE_TIMEOUT_SEC" find "$NFS_EXPORT_TOP" -mindepth 1 -delete || \
    die "failed to clear $NFS_EXPORT_TOP"
  log "NFS restore: rsync $NFS_BASELINE/ -> $NFS_EXPORT_TOP/"
  run_cmd timeout "$NFS_RSYNC_TIMEOUT_SEC" \
    rsync -a --numeric-ids --delete "$NFS_BASELINE/" "$NFS_EXPORT_TOP/" || \
    die "rsync failed for $NFS_EXPORT_TOP"
  run_cmd sync
}

if [[ "$NFS_SERVER" == "local" ]]; then
  restore_local
else
  log "NFS restore: remote server $NFS_SERVER"
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] would run on $NFS_SERVER: clear $NFS_EXPORT_TOP; rsync $NFS_BASELINE/ -> $NFS_EXPORT_TOP/; sync"
  else
    # shellcheck disable=SC2086
    $NFS_SSH_BIN $NFS_SSH_OPTS "$NFS_SERVER" bash -s -- \
      "$NFS_EXPORT_TOP" "$NFS_BASELINE" \
      "$NFS_DELETE_TIMEOUT_SEC" "$NFS_RSYNC_TIMEOUT_SEC" \
      "$TOP_GUARD_MARKER" <<'REMOTE'
set -euo pipefail
top="$1"
base="$2"
delete_timeout="$3"
rsync_timeout="$4"
marker="$5"

[[ -n "$top" && "$top" != "/" ]] || { echo "invalid NFS_EXPORT_TOP: $top" >&2; exit 2; }
[[ "/$top/" != *"/../"* ]] || { echo "NFS_EXPORT_TOP must not contain '..': $top" >&2; exit 2; }
[[ "/$base/" != *"/../"* ]] || { echo "NFS_BASELINE must not contain '..': $base" >&2; exit 2; }
command -v realpath >/dev/null 2>&1 || { echo "realpath is required" >&2; exit 2; }
top="$(realpath -e -- "$top")"
base="$(realpath -e -- "$base")"
[[ "$top" != "/" ]] || { echo "NFS_EXPORT_TOP must not be /" >&2; exit 2; }
[[ "$base" != "/" ]] || { echo "NFS_BASELINE must not be /" >&2; exit 2; }
if [[ -n "$marker" && "$top" != *"$marker"* ]]; then
  echo "NFS_EXPORT_TOP '$top' does not contain marker '$marker'" >&2
  exit 2
fi
[[ -d "$top" ]] || { echo "missing NFS export dir: $top" >&2; exit 2; }
[[ -d "$base" ]] || { echo "missing NFS baseline: $base" >&2; exit 2; }
if [[ "${base%/}/" == "${top%/}/"* ]] || \
   [[ "${top%/}/" == "${base%/}/"* ]]; then
  echo "NFS baseline '$base' and export TOP '$top' contain each other" >&2
  exit 2
fi

timeout "$delete_timeout" find "$top" -mindepth 1 -delete
timeout "$rsync_timeout" rsync -a --numeric-ids --delete "$base/" "$top/"
sync
REMOTE
  fi
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "NFS restore DRY-RUN complete (no client unmount, no nfsd restart)"
else
  log "NFS restore complete (no client unmount, no nfsd restart)"
fi
exit 0
