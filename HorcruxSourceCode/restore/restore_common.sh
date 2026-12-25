#!/usr/bin/env bash
# Shared helpers for Horcrux restore scripts.  This file is sourced, not run.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${HORCRUX_RESTORE_CONF:-$SCRIPT_DIR/restore.conf}"
if [[ "$CONF" != /* ]]; then
  CONF="$SCRIPT_DIR/$CONF"
fi

DRY_RUN="${HORCRUX_RESTORE_DRY_RUN:-0}"

parse_dry_run_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      *)
        die "unknown argument: $1"
        ;;
    esac
  done
}

run_cmd() {
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] $*"
    return 0
  fi
  "$@"
}

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

load_conf() {
  if [[ ! -f "$CONF" ]]; then
    die "restore config not found: $CONF (copy the matching restore*.conf.example and fill it)"
  fi
  # shellcheck disable=SC1090
  source "$CONF"
  # Set a default only when the variable is absent; an explicitly empty
  # value disables the guard.
  if [[ -z "${TOP_GUARD_MARKER+x}" ]]; then
    TOP_GUARD_MARKER="${HORCRUX_TOP_MARKER:-test_dfs_fuzzer}"
  fi
}

require_root() {
  if [[ "$DRY_RUN" == "1" ]]; then
    log "dry-run: skipping root check"
    return 0
  fi
  [[ "$(id -u)" -eq 0 ]] || die "restore scripts must run as root"
}

check_dfs_type() {
  local expected="$1"
  if [[ -n "${HORCRUX_DFS_TYPE:-}" && "${HORCRUX_DFS_TYPE}" != "$expected" ]]; then
    die "this script is for '$expected' but HORCRUX_DFS_TYPE='${HORCRUX_DFS_TYPE}'"
  fi
}

read_mounts() {
  [[ -n "${HORCRUX_MOUNTS:-}" ]] || die "HORCRUX_MOUNTS is empty"
  mapfile -t MOUNTS <<< "${HORCRUX_MOUNTS}"
  [[ "${#MOUNTS[@]}" -gt 0 ]] || die "HORCRUX_MOUNTS has no entries"
}

guard_top() {
  local path="$1"
  local label="$2"
  [[ -n "$path" ]] || die "$label is empty"
  [[ "$path" != *"<FILL_"* ]] || die "$label still contains a <FILL_...> placeholder"
  [[ "$path" = /* ]] || die "$label must be absolute: $path"
  [[ "$path" = "/" ]] && die "$label must not be /"
  [[ "/$path/" != *"/../"* ]] || die "$label must not contain '..': $path"
  if [[ -n "${TOP_GUARD_MARKER:-}" && "$path" != *"$TOP_GUARD_MARKER"* ]]; then
    die "$label '$path' does not contain TOP_GUARD_MARKER '$TOP_GUARD_MARKER'"
  fi
}

guard_nonroot_path() {
  local path="$1"
  local label="$2"
  [[ -n "$path" ]] || die "$label is empty"
  [[ "$path" != *"<FILL_"* ]] || die "$label still contains a <FILL_...> placeholder"
  [[ "$path" = /* ]] || die "$label must be absolute: $path"
  [[ "$path" = "/" ]] && die "$label must not be /"
  [[ "/$path/" != *"/../"* ]] || die "$label must not contain '..': $path"
}

require_realpath() {
  command -v realpath >/dev/null 2>&1 || \
    die "realpath is required for canonical path checks"
}

require_findmnt() {
  command -v findmnt >/dev/null 2>&1 || \
    die "findmnt is required for GlusterFS mount checks (util-linux)"
}

path_mount_fstype() {
  findmnt -T "$1" -no FSTYPE 2>/dev/null || true
}

path_mount_source() {
  findmnt -T "$1" -no SOURCE 2>/dev/null || true
}

canonical_existing_path() {
  realpath -e -- "$1"
}

canonical_path() {
  realpath -m -- "$1"
}

canonical_parent_path() {
  # Keep the final component (which may be a log symlink) intact while
  # resolving symlinked parent directories.
  local path="$1"
  local parent base
  parent="$(dirname "$path")"
  base="$(basename "$path")"
  parent="$(canonical_path "$parent")"
  printf '%s/%s' "${parent%/}" "$base"
}

guard_no_symlink_components() {
  local path="$1"
  local label="$2"
  local current="/"
  local part
  local -a parts
  IFS='/' read -r -a parts <<< "${path#/}"
  for part in "${parts[@]}"; do
    [[ -n "$part" ]] || continue
    current="${current%/}/$part"
    [[ ! -L "$current" ]] || \
      die "$label contains a symlink component: $current"
  done
}

trim_trailing_slashes() {
  local path="$1"
  while [[ "$path" != "/" && "$path" == */ ]]; do
    path="${path%/}"
  done
  printf '%s' "$path"
}

path_within() {
  local parent child
  parent="$(trim_trailing_slashes "$1")"
  child="$(trim_trailing_slashes "$2")"
  parent="${parent%/}/"
  child="${child%/}/"
  [[ "$child" == "$parent"* ]]
}

require_dir() {
  [[ -d "$1" ]] || die "directory not found: $1"
}

require_array_len() {
  local name="$1"
  local expected="$2"
  if ! declare -p "$name" >/dev/null 2>&1; then
    die "$name is not set"
  fi
  local -n ref="$name"
  if [[ "${#ref[@]}" -ne "$expected" ]]; then
    die "$name has ${#ref[@]} entries, expected $expected"
  fi
}

is_mounted() {
  local path
  path="$(trim_trailing_slashes "$1")"
  [[ -n "$path" ]] || path="/"
  grep -Fq " $path " /proc/mounts
}

mount_fstype() {
  local path
  path="$(trim_trailing_slashes "$1")"
  [[ -n "$path" ]] || path="/"
  # /proc/mounts has escaped spaces; restore paths are expected to be
  # whitespace-free.  Use the last matching entry (topmost active mount).
  awk -v target="$path" '$2 == target { fs = $3 } END { if (fs != "") print fs }' /proc/mounts
}
