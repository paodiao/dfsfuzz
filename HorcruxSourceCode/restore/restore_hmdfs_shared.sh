#!/usr/bin/env bash
# HMDFS shared-local restore: three mounts of one lower source, no agents.
#
# This mode is intentionally local-only: all three mounts are views of the
# same lower directory, so it does not exercise HMDFS remote/merge peers.
# Use restore_hmdfs.sh for the real three-source/three-agent configuration.
#
# Usage: bash restore_hmdfs_shared.sh [--dry-run]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# This script has its own config file; do not accidentally load the
# three-agent restore.conf next to it.
if [[ -z "${HORCRUX_RESTORE_CONF:-}" ]]; then
  HORCRUX_RESTORE_CONF="$SCRIPT_DIR/restore_hmdfs_shared.conf"
fi
# shellcheck source=restore_common.sh
source "$SCRIPT_DIR/restore_common.sh"

trap 'log "restore_hmdfs_shared failed at line ${LINENO}"' ERR

parse_dry_run_args "$@"
load_conf
require_root
check_dfs_type hmdfs

if [[ "$DRY_RUN" == "1" && -z "${HORCRUX_MOUNTS:-}" ]]; then
  log "dry-run: HORCRUX_MOUNTS is unset; using HMDFS_SHARED_MOUNTS for validation"
  if declare -p HMDFS_SHARED_MOUNTS >/dev/null 2>&1; then
    MOUNTS=("${HMDFS_SHARED_MOUNTS[@]}")
  else
    MOUNTS=()
  fi
else
  read_mounts
fi

: "${HMDFS_SHARED_NODE_NUM:=3}"
: "${HMDFS_SHARED_UNMOUNT_TIMEOUT_SEC:=30}"
: "${HMDFS_SHARED_RSYNC_TIMEOUT_SEC:=60}"
: "${HMDFS_SHARED_MOUNT_TIMEOUT_SEC:=30}"
: "${HMDFS_SHARED_DROP_CACHES:=1}"
: "${HMDFS_SHARED_AGENT_PATTERN:=hmdfs_agent}"

command -v realpath >/dev/null 2>&1 || \
  die "realpath is required for canonical path checks"
command -v awk >/dev/null 2>&1 || \
  die "awk is required to read /proc/mounts"

[[ -n "$HMDFS_SHARED_AGENT_PATTERN" ]] || \
  die "HMDFS_SHARED_AGENT_PATTERN must not be empty"
if command -v pgrep >/dev/null 2>&1; then
  if pgrep -f "$HMDFS_SHARED_AGENT_PATTERN" >/dev/null 2>&1; then
    if [[ "$DRY_RUN" == "1" ]]; then
      log "dry-run: hmdfs_agent is running; real restore would refuse"
    else
      die "hmdfs_agent is running; stop it before shared-local restore"
    fi
  fi
elif [[ "$DRY_RUN" == "1" ]]; then
  log "dry-run: pgrep not available; skipping agent check"
else
  die "pgrep is required for shared-local restore"
fi

[[ "$HMDFS_SHARED_NODE_NUM" =~ ^[0-9]+$ ]] || \
  die "HMDFS_SHARED_NODE_NUM must be an integer"
[[ "$HMDFS_SHARED_NODE_NUM" -gt 0 ]] || \
  die "HMDFS_SHARED_NODE_NUM must be > 0"
[[ "${#MOUNTS[@]}" -eq "$HMDFS_SHARED_NODE_NUM" ]] || \
  die "HORCRUX_MOUNTS has ${#MOUNTS[@]} entries, expected $HMDFS_SHARED_NODE_NUM"

require_array_len HMDFS_SHARED_MOUNTS "$HMDFS_SHARED_NODE_NUM"
require_array_len HMDFS_SHARED_CACHES "$HMDFS_SHARED_NODE_NUM"

guard_nonroot_path "${HMDFS_SHARED_SOURCE:-}" "HMDFS_SHARED_SOURCE"
guard_nonroot_path "${HMDFS_SHARED_BASELINE:-}" "HMDFS_SHARED_BASELINE"
guard_no_symlink_components "${HMDFS_SHARED_SOURCE}" "HMDFS_SHARED_SOURCE"
guard_no_symlink_components "${HMDFS_SHARED_BASELINE}" "HMDFS_SHARED_BASELINE"
for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
  guard_nonroot_path "${HMDFS_SHARED_MOUNTS[$i]}" "HMDFS_SHARED_MOUNTS[$i]"
  guard_nonroot_path "${HMDFS_SHARED_CACHES[$i]}" "HMDFS_SHARED_CACHES[$i]"
done
for top in "${MOUNTS[@]}"; do
  guard_nonroot_path "$top" "HORCRUX_MOUNTS entry"
done

require_dir "$HMDFS_SHARED_SOURCE"
require_dir "$HMDFS_SHARED_BASELINE"

# Resolve symlinks and normalize path components before any containment
# check or destructive operation.  This prevents a symlinked source or
# baseline from bypassing the lexical guards.
HMDFS_SHARED_SOURCE="$(realpath -e -- "$HMDFS_SHARED_SOURCE")"
HMDFS_SHARED_BASELINE="$(realpath -e -- "$HMDFS_SHARED_BASELINE")"
for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
  raw_mnt="${HMDFS_SHARED_MOUNTS[$i]}"
  raw_cache="${HMDFS_SHARED_CACHES[$i]}"
  if [[ -e "$raw_mnt" ]]; then
    HMDFS_SHARED_MOUNTS[$i]="$(realpath -e -- "$raw_mnt")"
  else
    HMDFS_SHARED_MOUNTS[$i]="$(realpath -m -- "$raw_mnt")"
  fi
  HMDFS_SHARED_CACHES[$i]="$(realpath -m -- "$raw_cache")"
done
for i in "${!MOUNTS[@]}"; do
  MOUNTS[$i]="$(realpath -m -- "${MOUNTS[$i]}")"
done

guard_nonroot_path "$HMDFS_SHARED_SOURCE" "HMDFS_SHARED_SOURCE"
guard_nonroot_path "$HMDFS_SHARED_BASELINE" "HMDFS_SHARED_BASELINE"
for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
  guard_nonroot_path "${HMDFS_SHARED_MOUNTS[$i]}" "HMDFS_SHARED_MOUNTS[$i]"
  guard_nonroot_path "${HMDFS_SHARED_CACHES[$i]}" "HMDFS_SHARED_CACHES[$i]"
done
for top in "${MOUNTS[@]}"; do
  guard_nonroot_path "$top" "HORCRUX_MOUNTS entry"
done

if [[ "$DRY_RUN" != "1" ]]; then
  for mnt in "${HMDFS_SHARED_MOUNTS[@]}"; do
    require_dir "$mnt"
  done
fi

if path_within "$HMDFS_SHARED_SOURCE" "$HMDFS_SHARED_BASELINE" || \
   path_within "$HMDFS_SHARED_BASELINE" "$HMDFS_SHARED_SOURCE"; then
  die "HMDFS_SHARED_SOURCE and HMDFS_SHARED_BASELINE contain each other"
fi

for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
  mnt="${HMDFS_SHARED_MOUNTS[$i]}"
  cache="${HMDFS_SHARED_CACHES[$i]}"
  if path_within "$mnt" "$HMDFS_SHARED_SOURCE" || \
     path_within "$HMDFS_SHARED_SOURCE" "$mnt"; then
    die "HMDFS_SHARED_SOURCE and mount point '$mnt' contain each other"
  fi
  if path_within "$mnt" "$HMDFS_SHARED_BASELINE" || \
     path_within "$HMDFS_SHARED_BASELINE" "$mnt"; then
    die "HMDFS_SHARED_BASELINE and mount point '$mnt' contain each other"
  fi
  if path_within "$cache" "$HMDFS_SHARED_SOURCE" || \
     path_within "$HMDFS_SHARED_SOURCE" "$cache"; then
    die "HMDFS_SHARED_SOURCE and cache '$cache' contain each other"
  fi
  if path_within "$cache" "$HMDFS_SHARED_BASELINE" || \
     path_within "$HMDFS_SHARED_BASELINE" "$cache"; then
    die "HMDFS_SHARED_BASELINE and cache '$cache' contain each other"
  fi
  if path_within "$mnt" "$cache" || path_within "$cache" "$mnt"; then
    die "mount point '$mnt' and cache '$cache' contain each other"
  fi
done

for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
  for ((j = i + 1; j < HMDFS_SHARED_NODE_NUM; j++)); do
    if path_within "${HMDFS_SHARED_MOUNTS[$i]}" "${HMDFS_SHARED_MOUNTS[$j]}" || \
       path_within "${HMDFS_SHARED_MOUNTS[$j]}" "${HMDFS_SHARED_MOUNTS[$i]}"; then
      die "HMDFS_SHARED_MOUNTS entries contain each other: ${HMDFS_SHARED_MOUNTS[$i]} / ${HMDFS_SHARED_MOUNTS[$j]}"
    fi
    if path_within "${HMDFS_SHARED_CACHES[$i]}" "${HMDFS_SHARED_CACHES[$j]}" || \
       path_within "${HMDFS_SHARED_CACHES[$j]}" "${HMDFS_SHARED_CACHES[$i]}"; then
      die "HMDFS_SHARED_CACHES entries contain each other: ${HMDFS_SHARED_CACHES[$i]} / ${HMDFS_SHARED_CACHES[$j]}"
    fi
  done
done

# Every fuzzer TOP must be one of the shared mount points or below it,
# and each of the three mounts must be used exactly once.
used_mounts=()
for top in "${MOUNTS[@]}"; do
  match=-1
  for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
    mnt="${HMDFS_SHARED_MOUNTS[$i]}"
    if [[ "$top" == "$mnt" ]] || path_within "$mnt" "$top"; then
      match="$i"
      break
    fi
  done
  [[ "$match" -ge 0 ]] || \
    die "HORCRUX_MOUNTS entry '$top' is not under any HMDFS_SHARED_MOUNTS entry"
  if [[ "${#used_mounts[@]}" -gt 0 ]]; then
    for used in "${used_mounts[@]}"; do
      [[ "$used" -ne "$match" ]] || \
        die "multiple HORCRUX_MOUNTS entries map to ${HMDFS_SHARED_MOUNTS[$match]}"
    done
  fi
  used_mounts+=("$match")
done
[[ "${#used_mounts[@]}" -eq "$HMDFS_SHARED_NODE_NUM" ]] || \
  die "HORCRUX_MOUNTS does not cover all HMDFS_SHARED_MOUNTS entries"

# Never unmount a mount point that is not actually HMDFS.  A mistyped
# HMDFS_SHARED_MOUNTS entry must not take down an unrelated system mount.
for mnt in "${HMDFS_SHARED_MOUNTS[@]}"; do
  if is_mounted "$mnt"; then
    fstype="$(mount_fstype "$mnt")"
    [[ "$fstype" == "hmdfs" ]] || \
      die "refusing to unmount $mnt: fstype '$fstype' is not hmdfs"
  fi
done

if [[ "$DRY_RUN" == "1" ]]; then
  log "HMDFS shared-local restore DRY-RUN (no changes will be made)"
fi

mount_views() {
  local failed=0
  local i mnt cache fstype
  for ((i = 0; i < HMDFS_SHARED_NODE_NUM; i++)); do
    mnt="${HMDFS_SHARED_MOUNTS[$i]}"
    cache="${HMDFS_SHARED_CACHES[$i]}"
    if [[ "$DRY_RUN" == "1" ]]; then
      log "[dry-run] would mkdir -p $mnt $cache"
      log "[dry-run] would mount -t hmdfs -o merge,local_dst=$mnt,cache_dir=$cache $HMDFS_SHARED_SOURCE $mnt"
      continue
    fi
    if is_mounted "$mnt"; then
      fstype="$(mount_fstype "$mnt")"
      if [[ "$fstype" != "hmdfs" ]]; then
        log "refusing to reuse non-hmdfs mount: $mnt ($fstype)"
        failed=1
      else
        log "already mounted (skip): $mnt"
      fi
      continue
    fi
    if ! mkdir -p "$mnt" "$cache"; then
      log "mkdir failed: $mnt / $cache"
      failed=1
      continue
    fi
    if ! timeout "$HMDFS_SHARED_MOUNT_TIMEOUT_SEC" \
      mount -t hmdfs -o "merge,local_dst=${mnt},cache_dir=${cache}" \
      "$HMDFS_SHARED_SOURCE" "$mnt"; then
      log "mount failed: $mnt"
      failed=1
      continue
    fi
    if ! is_mounted "$mnt"; then
      log "mount point not present after mount: $mnt"
      failed=1
    fi
  done
  return "$failed"
}

remount_then_die() {
  local message="$1"
  if [[ "$DRY_RUN" != "1" ]]; then
    log "$message; attempting to remount views"
    mount_views || true
  fi
  die "$message"
}

log "HMDFS shared restore: cd / and unmount ${HMDFS_SHARED_NODE_NUM} mounts"
cd /

for mnt in "${HMDFS_SHARED_MOUNTS[@]}"; do
  if is_mounted "$mnt"; then
    if [[ "$DRY_RUN" == "1" ]]; then
      log "[dry-run] would umount -l $mnt"
    else
      timeout "$HMDFS_SHARED_UNMOUNT_TIMEOUT_SEC" umount -l "$mnt" || true
    fi
  else
    log "not mounted (skip): $mnt"
  fi
done
for mnt in "${HMDFS_SHARED_MOUNTS[@]}"; do
  if is_mounted "$mnt"; then
    if [[ "$DRY_RUN" == "1" ]]; then
      log "[dry-run] would umount -f $mnt"
    else
      timeout "$HMDFS_SHARED_UNMOUNT_TIMEOUT_SEC" umount -f "$mnt" || true
    fi
  fi
  if [[ "$DRY_RUN" != "1" ]] && is_mounted "$mnt"; then
    remount_then_die "mount point still mounted after umount: $mnt"
  fi
done

if ! run_cmd sync; then
  remount_then_die "sync failed before rsync"
fi
log "HMDFS shared restore: rsync baseline -> source"
if ! run_cmd timeout "$HMDFS_SHARED_RSYNC_TIMEOUT_SEC" \
  rsync -a --numeric-ids --delete --one-file-system --checksum \
  "$HMDFS_SHARED_BASELINE/" "$HMDFS_SHARED_SOURCE/"; then
  remount_then_die "rsync failed for source $HMDFS_SHARED_SOURCE"
fi

if ! run_cmd sync; then
  remount_then_die "sync failed after rsync"
fi
if [[ "$HMDFS_SHARED_DROP_CACHES" == "1" ]]; then
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] would drop caches: echo 3 > /proc/sys/vm/drop_caches"
  else
    log "HMDFS shared restore: drop caches"
    if ! echo 3 > /proc/sys/vm/drop_caches; then
      remount_then_die "failed to drop caches"
    fi
  fi
fi

log "HMDFS shared restore: remount ${HMDFS_SHARED_NODE_NUM} views"
if ! mount_views; then
  die "failed to remount one or more HMDFS views"
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "HMDFS shared-local restore DRY-RUN complete (no agents)"
else
  log "HMDFS shared-local restore complete (no agents)"
fi
exit 0
