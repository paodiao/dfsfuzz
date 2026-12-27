#!/usr/bin/env bash
# OrangeFS restore: one client-side logical restore (find -delete + rsync).
# No unmount, no pvfs2-server restart, no direct server-storage writes.
# Usage: bash restore_orangefs.sh [--dry-run]

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=restore_common.sh
source "$SCRIPT_DIR/restore_common.sh"

trap 'log "restore_orangefs failed at line ${LINENO}"' ERR

parse_dry_run_args "$@"
load_conf
require_root
check_dfs_type orangefs

if [[ "$DRY_RUN" == "1" && -z "${HORCRUX_MOUNTS:-}" ]]; then
  log "dry-run: HORCRUX_MOUNTS is unset (use ORANGEFS_TOP_OVERRIDE or set it)"
  MOUNTS=()
else
  read_mounts
fi

: "${ORANGEFS_TOP_OVERRIDE:=}"
: "${ORANGEFS_DELETE_TIMEOUT_SEC:=60}"
: "${ORANGEFS_RSYNC_TIMEOUT_SEC:=60}"

TOP="${ORANGEFS_TOP_OVERRIDE:-${MOUNTS[0]:-}}"
guard_top "$TOP" "OrangeFS TOP"
guard_nonroot_path "${ORANGEFS_BASELINE:-}" "ORANGEFS_BASELINE"

require_realpath
require_dir "$TOP"
require_dir "$ORANGEFS_BASELINE"
TOP="$(canonical_existing_path "$TOP")"
ORANGEFS_BASELINE="$(canonical_existing_path "$ORANGEFS_BASELINE")"
guard_top "$TOP" "OrangeFS TOP"
guard_nonroot_path "$TOP" "OrangeFS TOP"
guard_nonroot_path "$ORANGEFS_BASELINE" "ORANGEFS_BASELINE"

if [[ "${#MOUNTS[@]}" -gt 0 ]]; then
  for ((i = 0; i < ${#MOUNTS[@]}; i++)); do
    guard_nonroot_path "${MOUNTS[$i]}" "HORCRUX_MOUNTS[$i]"
    MOUNTS[$i]="$(canonical_path "${MOUNTS[$i]}")"
    guard_nonroot_path "${MOUNTS[$i]}" "HORCRUX_MOUNTS[$i]"
  done
  top_under_mount=0
  for m in "${MOUNTS[@]}"; do
    if [[ "$TOP" == "$m" ]] || path_within "$m" "$TOP"; then
      top_under_mount=1
      break
    fi
  done
  [[ "$top_under_mount" -eq 1 ]] || \
    die "OrangeFS TOP '$TOP' is not under any HORCRUX_MOUNTS entry"
fi
if path_within "$TOP" "$ORANGEFS_BASELINE" || \
   path_within "$ORANGEFS_BASELINE" "$TOP"; then
  die "ORANGEFS_BASELINE '$ORANGEFS_BASELINE' and TOP '$TOP' contain each other"
fi

require_dir "$TOP"
require_dir "$ORANGEFS_BASELINE"

# Verify all TOPs sit on active pvfs2fuse mounts pointing at the same OrangeFS
# filesystem name (pvfs2fuse mounts report fstype=fuse or fuse.pvfs2fuse and
# source=pvfs2fuse#tcp://<host>:<port>/<fsname>).
if [[ "${#MOUNTS[@]}" -gt 0 ]]; then
  require_findmnt
  first_fs=""
  for m in "${MOUNTS[@]}"; do
    fstype="$(path_mount_fstype "$m")"
    mount_source="$(path_mount_source "$m")"
    valid_mount=0
    case "$fstype" in
      fuse|fuse.pvfs2fuse|fuse.orangefs)
        if [[ "$mount_source" == pvfs2fuse#* ]]; then
          valid_mount=1
        fi
        ;;
    esac
    if [[ "$valid_mount" -ne 1 ]]; then
      if [[ "$DRY_RUN" == "1" ]]; then
        log "dry-run: warning: OrangeFS TOP '$m' is not on an active pvfs2fuse mount (fstype='${fstype:-unknown}', source='${mount_source:-unknown}')"
      else
        die "OrangeFS TOP '$m' is not on an active pvfs2fuse mount (fstype='${fstype:-unknown}', source='${mount_source:-unknown}')"
      fi
      continue
    fi
    tail="${mount_source#pvfs2fuse#}"
    tail="${tail%/}"
    if [[ "$tail" == */* ]]; then
      fsname="${tail##*/}"
    else
      fsname=""
    fi
    if [[ -z "$fsname" ]]; then
      if [[ "$DRY_RUN" == "1" ]]; then
        log "dry-run: warning: cannot determine OrangeFS filesystem name for '$m' (source='$mount_source')"
      else
        die "cannot determine OrangeFS filesystem name for '$m' (source='$mount_source')"
      fi
      continue
    fi
    if [[ -z "$first_fs" ]]; then
      first_fs="$fsname"
    elif [[ "$fsname" != "$first_fs" ]]; then
      if [[ "$DRY_RUN" == "1" ]]; then
        log "dry-run: warning: OrangeFS TOP '$m' is on filesystem '$fsname', expected '$first_fs'"
      else
        die "OrangeFS TOP '$m' is on filesystem '$fsname', expected '$first_fs'"
      fi
    fi
  done
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "OrangeFS restore DRY-RUN (no changes will be made)"
fi

log "OrangeFS restore: clear $TOP"
run_cmd timeout "$ORANGEFS_DELETE_TIMEOUT_SEC" find "$TOP" -mindepth 1 -delete || \
  die "failed to clear $TOP"

log "OrangeFS restore: rsync $ORANGEFS_BASELINE/ -> $TOP/"
run_cmd timeout "$ORANGEFS_RSYNC_TIMEOUT_SEC" \
  rsync -a --numeric-ids --delete "$ORANGEFS_BASELINE/" "$TOP/" || \
  die "rsync failed for $TOP"

run_cmd sync
if [[ "$DRY_RUN" == "1" ]]; then
  log "OrangeFS restore DRY-RUN complete (no unmount, no server restart)"
else
  log "OrangeFS restore complete (no unmount, no server restart)"
fi
exit 0
