#!/usr/bin/env bash
# GlusterFS restore: one client-side logical restore (rm -rf + rsync).
# No unmount, no volume stop/start, no direct server-brick writes.
# Usage: bash restore_glusterfs.sh [--dry-run]

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=restore_common.sh
source "$SCRIPT_DIR/restore_common.sh"

trap 'log "restore_glusterfs failed at line ${LINENO}"' ERR

parse_dry_run_args "$@"
load_conf
require_root
check_dfs_type glusterfs

if [[ "$DRY_RUN" == "1" && -z "${HORCRUX_MOUNTS:-}" ]]; then
  log "dry-run: HORCRUX_MOUNTS is unset (use GLUSTER_TOP_OVERRIDE or set it)"
  MOUNTS=()
else
  read_mounts
fi

: "${GLUSTER_TOP_OVERRIDE:=}"
: "${GLUSTER_DELETE_TIMEOUT_SEC:=60}"
: "${GLUSTER_RSYNC_TIMEOUT_SEC:=60}"

TOP="${GLUSTER_TOP_OVERRIDE:-${MOUNTS[0]:-}}"
guard_top "$TOP" "GlusterFS TOP"
guard_nonroot_path "${GLUSTER_BASELINE:-}" "GLUSTER_BASELINE"

require_realpath
require_dir "$TOP"
require_dir "$GLUSTER_BASELINE"
TOP="$(canonical_existing_path "$TOP")"
GLUSTER_BASELINE="$(canonical_existing_path "$GLUSTER_BASELINE")"
guard_top "$TOP" "GlusterFS TOP"
guard_nonroot_path "$TOP" "GlusterFS TOP"
guard_nonroot_path "$GLUSTER_BASELINE" "GLUSTER_BASELINE"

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
    die "GlusterFS TOP '$TOP' is not under any HORCRUX_MOUNTS entry"
fi
if path_within "$TOP" "$GLUSTER_BASELINE" || \
   path_within "$GLUSTER_BASELINE" "$TOP"; then
  die "GLUSTER_BASELINE '$GLUSTER_BASELINE' and TOP '$TOP' contain each other"
fi

require_dir "$TOP"
require_dir "$GLUSTER_BASELINE"

# The restore is a client-side operation on a live GlusterFS mount.  A
# missing mount would make find/rsync operate on the underlying local
# mountpoint, so fail before touching the tree.  In dry-run mode, only warn:
# configuration validation may intentionally run before the mount exists.
if [[ "${#MOUNTS[@]}" -gt 0 ]]; then
  require_findmnt
  first_volume=""
  for m in "${MOUNTS[@]}"; do
    fstype="$(path_mount_fstype "$m")"
    case "$fstype" in
      fuse.glusterfs|glusterfs) ;;
      *)
        if [[ "$DRY_RUN" == "1" ]]; then
          log "dry-run: warning: GlusterFS TOP '$m' is not on an active GlusterFS mount (fstype='${fstype:-unknown}')"
        else
          die "GlusterFS TOP '$m' is not on an active GlusterFS mount (fstype='${fstype:-unknown}')"
        fi
        continue
        ;;
    esac
    mount_source="$(path_mount_source "$m")"
    if [[ -z "$mount_source" ]]; then
      if [[ "$DRY_RUN" == "1" ]]; then
        log "dry-run: warning: cannot determine GlusterFS source for '$m'"
      else
        die "cannot determine GlusterFS source for '$m'"
      fi
      continue
    fi
    volume="${mount_source##*:}"
    volume="${volume#/}"
    volume="${volume%/}"
    if [[ -z "$first_volume" ]]; then
      first_volume="$volume"
    elif [[ "$volume" != "$first_volume" ]]; then
      if [[ "$DRY_RUN" == "1" ]]; then
        log "dry-run: warning: GlusterFS TOP '$m' is on volume '$volume', expected '$first_volume'"
      else
        die "GlusterFS TOP '$m' is on volume '$volume', expected '$first_volume'"
      fi
    fi
  done
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "GlusterFS restore DRY-RUN (no changes will be made)"
fi

log "GlusterFS restore: clear $TOP"
run_cmd timeout "$GLUSTER_DELETE_TIMEOUT_SEC" find "$TOP" -mindepth 1 -delete || \
  die "failed to clear $TOP"

log "GlusterFS restore: rsync $GLUSTER_BASELINE/ -> $TOP/"
run_cmd timeout "$GLUSTER_RSYNC_TIMEOUT_SEC" \
  rsync -a --numeric-ids --delete "$GLUSTER_BASELINE/" "$TOP/" || \
  die "rsync failed for $TOP"

run_cmd sync
if [[ "$DRY_RUN" == "1" ]]; then
  log "GlusterFS restore DRY-RUN complete (no unmount, no volume restart)"
else
  log "GlusterFS restore complete (no unmount, no volume restart)"
fi
exit 0
