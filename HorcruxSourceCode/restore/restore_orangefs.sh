#!/usr/bin/env bash
# OrangeFS restore: offline Trove storage snapshot restore (default, ~2s/round)
# via setup_orangefs.py --restore-storage, or legacy client-side find+rsync
# when ORANGEFS_RESTORE_MODE=client.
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
: "${ORANGEFS_RESTORE_MODE:=storage}"
if [[ -z "${ORANGEFS_SERVER_ROOT:-}" ]]; then
  ORANGEFS_SERVER_ROOT="${HORCRUX_ORANGEFS_SERVER_ROOT:-/var/lib/horcrux-orangefs}"
fi
: "${ORANGEFS_STORAGE_SNAPSHOT:=}"
: "${ORANGEFS_SETUP_SCRIPT:=$SCRIPT_DIR/setup_orangefs.py}"
: "${ORANGEFS_DELETE_TIMEOUT_SEC:=60}"
: "${ORANGEFS_RSYNC_TIMEOUT_SEC:=60}"

case "$ORANGEFS_RESTORE_MODE" in
  storage|client) ;;
  *)
    die "invalid ORANGEFS_RESTORE_MODE='$ORANGEFS_RESTORE_MODE' (expected 'storage' or 'client')"
    ;;
esac

TOP="${ORANGEFS_TOP_OVERRIDE:-${MOUNTS[0]:-}}"
guard_top "$TOP" "OrangeFS TOP"
guard_nonroot_path "${ORANGEFS_BASELINE:-}" "ORANGEFS_BASELINE"

require_realpath
require_dir "$ORANGEFS_BASELINE"
ORANGEFS_BASELINE="$(canonical_existing_path "$ORANGEFS_BASELINE")"
guard_nonroot_path "$ORANGEFS_BASELINE" "ORANGEFS_BASELINE"

if [[ "$ORANGEFS_RESTORE_MODE" == "storage" ]]; then
  # In storage mode, never lstat/require_dir active FUSE mountpoints before
  # delegating to setup_orangefs.py --restore-storage: a dead/unmounted client
  # during retry or --dry-run must still be safely recoverable.
  lex_top="$(realpath -s -m -- "$TOP")"
  guard_top "$lex_top" "OrangeFS TOP"
  guard_nonroot_path "$lex_top" "OrangeFS TOP"
  if path_within "$lex_top" "$ORANGEFS_BASELINE" || \
     path_within "$ORANGEFS_BASELINE" "$lex_top"; then
    die "ORANGEFS_BASELINE '$ORANGEFS_BASELINE' and TOP '$lex_top' contain each other"
  fi
  top_name="$(basename "$lex_top")"
  top_parent="$(dirname "$lex_top")"
  guard_nonroot_path "$top_parent" "OrangeFS mount parent"

  guard_nonroot_path "$ORANGEFS_SERVER_ROOT" "ORANGEFS_SERVER_ROOT"
  ORANGEFS_SERVER_ROOT="$(canonical_path "$ORANGEFS_SERVER_ROOT")"
  guard_nonroot_path "$ORANGEFS_SERVER_ROOT" "ORANGEFS_SERVER_ROOT"
  if path_within "$ORANGEFS_SERVER_ROOT" "$ORANGEFS_BASELINE" || \
     path_within "$ORANGEFS_BASELINE" "$ORANGEFS_SERVER_ROOT"; then
    die "ORANGEFS_BASELINE '$ORANGEFS_BASELINE' and ORANGEFS_SERVER_ROOT '$ORANGEFS_SERVER_ROOT' overlap"
  fi

  [[ -f "$ORANGEFS_SETUP_SCRIPT" ]] || \
    die "OrangeFS setup script not found: $ORANGEFS_SETUP_SCRIPT"

  mount_roots=()
  if [[ "${#MOUNTS[@]}" -gt 0 ]]; then
    require_findmnt
    first_fs=""
    top_under_mount=0
    for ((i = 0; i < ${#MOUNTS[@]}; i++)); do
      guard_nonroot_path "${MOUNTS[$i]}" "HORCRUX_MOUNTS[$i]"
      lex_m="$(realpath -s -m -- "${MOUNTS[$i]}")"
      guard_nonroot_path "$lex_m" "HORCRUX_MOUNTS[$i]"
      if path_within "$lex_m" "$ORANGEFS_BASELINE" || \
         path_within "$ORANGEFS_BASELINE" "$lex_m"; then
        die "ORANGEFS_BASELINE '$ORANGEFS_BASELINE' and HORCRUX_MOUNTS[$i] '$lex_m' overlap"
      fi
      if [[ "$lex_top" == "$lex_m" ]] || path_within "$lex_m" "$lex_top"; then
        top_under_mount=1
      fi
      m_base="$(basename "$lex_m")"
      m_root="$(dirname "$lex_m")"
      guard_nonroot_path "$m_root" "OrangeFS mount root"
      if [[ "$m_base" != "$top_name" ]]; then
        die "storage mode requires all TOPs to share basename '$top_name' (got '$lex_m'); use ORANGEFS_RESTORE_MODE=client for custom layouts"
      fi
      mount_roots+=("$m_root")

      # Non-blocking exact mountpoint check (does not stat FUSE): if currently
      # mounted, refuse non-OrangeFS filesystems or malformed sources; if not
      # mounted, allow setup_orangefs.py --restore-storage to recover it.
      fstype="$(findmnt -M "$m_root" -no FSTYPE 2>/dev/null || true)"
      mount_source="$(findmnt -M "$m_root" -no SOURCE 2>/dev/null || true)"
      if [[ -n "$fstype" || -n "$mount_source" ]]; then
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
            log "dry-run: warning: OrangeFS mount '$m_root' is not an active pvfs2fuse mount (fstype='${fstype:-unknown}', source='${mount_source:-unknown}')"
          else
            die "OrangeFS TOP '$lex_m' is not on an active pvfs2fuse mount (fstype='${fstype:-unknown}', source='${mount_source:-unknown}')"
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
            log "dry-run: warning: cannot determine OrangeFS filesystem name for '$lex_m' (source='$mount_source')"
          else
            die "cannot determine OrangeFS filesystem name for '$lex_m' (source='$mount_source')"
          fi
          continue
        fi
        if [[ -z "$first_fs" ]]; then
          first_fs="$fsname"
        elif [[ "$fsname" != "$first_fs" ]]; then
          if [[ "$DRY_RUN" == "1" ]]; then
            log "dry-run: warning: OrangeFS TOP '$lex_m' is on filesystem '$fsname', expected '$first_fs'"
          else
            die "OrangeFS TOP '$lex_m' is on filesystem '$fsname', expected '$first_fs'"
          fi
        fi
      fi
    done
    [[ "$top_under_mount" -eq 1 ]] || \
      die "OrangeFS TOP '$lex_top' is not under any HORCRUX_MOUNTS entry"
    exact_top_match=0
    for mr in "${mount_roots[@]}"; do
      if [[ "$lex_top" == "${mr}/$top_name" ]]; then
        exact_top_match=1
        break
      fi
    done
    if [[ "$exact_top_match" -ne 1 ]]; then
      die "storage mode does not support nested TOP '$lex_top'; use ORANGEFS_RESTORE_MODE=client"
    fi
  fi

  setup_args=(
    "$ORANGEFS_SETUP_SCRIPT"
    --restore-storage
    --server-root "$ORANGEFS_SERVER_ROOT"
    --baseline "$ORANGEFS_BASELINE"
    --top-name "$top_name"
    --rsync-timeout "$ORANGEFS_RSYNC_TIMEOUT_SEC"
  )
  if [[ "${#mount_roots[@]}" -eq 3 ]]; then
    setup_args+=(--mounts "${mount_roots[0]}" "${mount_roots[1]}" "${mount_roots[2]}")
  fi
  if [[ -n "$ORANGEFS_STORAGE_SNAPSHOT" ]]; then
    guard_nonroot_path "$ORANGEFS_STORAGE_SNAPSHOT" "ORANGEFS_STORAGE_SNAPSHOT"
    ORANGEFS_STORAGE_SNAPSHOT="$(canonical_path "$ORANGEFS_STORAGE_SNAPSHOT")"
    guard_nonroot_path "$ORANGEFS_STORAGE_SNAPSHOT" "ORANGEFS_STORAGE_SNAPSHOT"
    setup_args+=(--snapshot-dir "$ORANGEFS_STORAGE_SNAPSHOT")
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    log "OrangeFS restore DRY-RUN (mode=storage, no changes will be made)"
    setup_args+=(--dry-run)
    python3 "${setup_args[@]}" || die "setup_orangefs.py --restore-storage --dry-run failed"
    log "OrangeFS restore DRY-RUN complete (mode=storage)"
    exit 0
  fi
  log "OrangeFS restore (mode=storage): $ORANGEFS_SERVER_ROOT from $ORANGEFS_BASELINE"
  python3 "${setup_args[@]}" || die "setup_orangefs.py --restore-storage failed"
  log "OrangeFS restore complete (mode=storage)"
  exit 0
fi

require_dir "$TOP"
TOP="$(canonical_existing_path "$TOP")"
guard_top "$TOP" "OrangeFS TOP"
guard_nonroot_path "$TOP" "OrangeFS TOP"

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
  log "OrangeFS restore DRY-RUN (mode=client, no changes will be made)"
fi

log "OrangeFS restore (mode=client): clear $TOP"
run_cmd timeout "$ORANGEFS_DELETE_TIMEOUT_SEC" find "$TOP" -mindepth 1 -delete || \
  die "failed to clear $TOP"

log "OrangeFS restore (mode=client): rsync $ORANGEFS_BASELINE/ -> $TOP/"
run_cmd timeout "$ORANGEFS_RSYNC_TIMEOUT_SEC" \
  rsync -a --numeric-ids --delete "$ORANGEFS_BASELINE/" "$TOP/" || \
  die "rsync failed for $TOP"

run_cmd sync
if [[ "$DRY_RUN" == "1" ]]; then
  log "OrangeFS restore DRY-RUN complete (mode=client)"
else
  log "OrangeFS restore complete (mode=client)"
fi
exit 0
