#!/usr/bin/env bash
# HMDFS restore: stop agents, unmount, rsync 3 sources, remount, start agents.
# Used by Horcrux only after a confirmed inconsistency.
# Usage: bash restore_hmdfs.sh [--dry-run]

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=restore_common.sh
source "$SCRIPT_DIR/restore_common.sh"

trap 'log "restore_hmdfs failed at line ${LINENO}"' ERR

parse_dry_run_args "$@"
load_conf
require_root
check_dfs_type hmdfs

if [[ "$DRY_RUN" == "1" && -z "${HORCRUX_MOUNTS:-}" ]]; then
  log "dry-run: HORCRUX_MOUNTS is unset; using HMDFS_AGENT_MOUNTS for validation"
  if declare -p HMDFS_AGENT_MOUNTS >/dev/null 2>&1; then
    MOUNTS=("${HMDFS_AGENT_MOUNTS[@]}")
  else
    MOUNTS=()
  fi
else
  read_mounts
fi

: "${HMDFS_NODE_NUM:=3}"
: "${HMDFS_INIT_IP:=127.0.0.1}"
: "${HMDFS_AGENT_PORT:=12345}"
: "${HMDFS_AGENT_SAME_IP:=0}"
: "${HMDFS_AGENT_BASE_PORT:=}"
if [[ "$HMDFS_AGENT_SAME_IP" == "1" && -z "$HMDFS_AGENT_BASE_PORT" ]]; then
  HMDFS_AGENT_BASE_PORT="$HMDFS_AGENT_PORT"
fi
: "${HMDFS_AGENT_PATTERN:=hmdfs_agent}"
: "${HMDFS_AGENT_STAGGER_SEC:=3}"
: "${HMDFS_AGENT_EXIT_TIMEOUT_SEC:=10}"
: "${HMDFS_UNMOUNT_TIMEOUT_SEC:=30}"
: "${HMDFS_RSYNC_TIMEOUT_SEC:=60}"
: "${HMDFS_MOUNT_TIMEOUT_SEC:=30}"
: "${HMDFS_AGENT_READY_TIMEOUT_SEC:=30}"
: "${HMDFS_DROP_CACHES:=1}"

require_realpath

[[ "$HMDFS_NODE_NUM" =~ ^[0-9]+$ ]] || die "HMDFS_NODE_NUM must be an integer"
[[ "$HMDFS_NODE_NUM" -gt 0 ]] || die "HMDFS_NODE_NUM must be > 0"
[[ "$HMDFS_AGENT_SAME_IP" == "0" || "$HMDFS_AGENT_SAME_IP" == "1" ]] || \
  die "HMDFS_AGENT_SAME_IP must be 0 or 1"
if [[ "$HMDFS_AGENT_SAME_IP" == "1" ]]; then
  [[ "$HMDFS_AGENT_BASE_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || \
    die "HMDFS_AGENT_BASE_PORT must be a decimal integer 1-65535: $HMDFS_AGENT_BASE_PORT"
  if (( HMDFS_AGENT_BASE_PORT > 65535 )); then
    die "HMDFS_AGENT_BASE_PORT must be 1-65535: $HMDFS_AGENT_BASE_PORT"
  fi
  if (( HMDFS_AGENT_BASE_PORT + HMDFS_NODE_NUM - 1 > 65535 )); then
    die "HMDFS_AGENT_BASE_PORT range does not fit $HMDFS_NODE_NUM agents"
  fi
fi
[[ "${#MOUNTS[@]}" -eq "$HMDFS_NODE_NUM" ]] || \
  die "HORCRUX_MOUNTS has ${#MOUNTS[@]} entries, expected $HMDFS_NODE_NUM"

require_array_len HMDFS_AGENT_MOUNTS "$HMDFS_NODE_NUM"
require_array_len HMDFS_SOURCES "$HMDFS_NODE_NUM"
require_array_len HMDFS_CACHES "$HMDFS_NODE_NUM"
require_array_len HMDFS_BASELINES "$HMDFS_NODE_NUM"
require_array_len HMDFS_AGENT_LOGS "$HMDFS_NODE_NUM"

[[ -n "${HMDFS_CIDS:-}" ]] || die "HMDFS_CIDS is empty"
[[ "${HMDFS_CIDS}" != *"<FILL_"* ]] || \
  die "HMDFS_CIDS still contains a <FILL_...> placeholder"
[[ "${HMDFS_AGENT_BIN:-}" = /* ]] || \
  die "HMDFS_AGENT_BIN must be an absolute path: ${HMDFS_AGENT_BIN:-<empty>}"
[[ "${HMDFS_AGENT_BIN}" != *"<FILL_"* ]] || \
  die "HMDFS_AGENT_BIN still contains a <FILL_...> placeholder"
[[ -x "${HMDFS_AGENT_BIN:-}" ]] || die "HMDFS_AGENT_BIN is not executable: ${HMDFS_AGENT_BIN:-<empty>}"
if [[ "$HMDFS_AGENT_SAME_IP" == "1" ]]; then
  case "$(basename "$HMDFS_AGENT_BIN")" in
    *local3*) ;;
    *) die "HMDFS_AGENT_SAME_IP=1 requires hmdfs_agent_local3: $HMDFS_AGENT_BIN" ;;
  esac
  [[ "$HMDFS_AGENT_PATTERN" == *"local3"* ]] || \
    die "HMDFS_AGENT_SAME_IP=1 requires HMDFS_AGENT_PATTERN=hmdfs_agent_local3"
else
  case "$(basename "$HMDFS_AGENT_BIN")" in
    *local3*) log "WARNING: $HMDFS_AGENT_BIN is a local3 binary but HMDFS_AGENT_SAME_IP=0" ;;
  esac
fi

for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
  guard_nonroot_path "${HMDFS_AGENT_MOUNTS[$i]}" "HMDFS_AGENT_MOUNTS[$i]"
  guard_nonroot_path "${HMDFS_SOURCES[$i]}" "HMDFS_SOURCES[$i]"
  guard_nonroot_path "${HMDFS_CACHES[$i]}" "HMDFS_CACHES[$i]"
  guard_nonroot_path "${HMDFS_BASELINES[$i]}" "HMDFS_BASELINES[$i]"
  guard_nonroot_path "${HMDFS_AGENT_LOGS[$i]}" "HMDFS_AGENT_LOGS[$i]"

  guard_no_symlink_components "${HMDFS_SOURCES[$i]}" "HMDFS_SOURCES[$i]"
  guard_no_symlink_components "${HMDFS_BASELINES[$i]}" "HMDFS_BASELINES[$i]"

  require_dir "${HMDFS_SOURCES[$i]}"
  require_dir "${HMDFS_BASELINES[$i]}"
  HMDFS_AGENT_MOUNTS[$i]="$(canonical_path "${HMDFS_AGENT_MOUNTS[$i]}")"
  HMDFS_SOURCES[$i]="$(canonical_existing_path "${HMDFS_SOURCES[$i]}")"
  HMDFS_BASELINES[$i]="$(canonical_existing_path "${HMDFS_BASELINES[$i]}")"
  HMDFS_CACHES[$i]="$(canonical_path "${HMDFS_CACHES[$i]}")"
  HMDFS_AGENT_LOGS[$i]="$(canonical_parent_path "${HMDFS_AGENT_LOGS[$i]}")"

  guard_nonroot_path "${HMDFS_AGENT_MOUNTS[$i]}" "HMDFS_AGENT_MOUNTS[$i]"
  guard_nonroot_path "${HMDFS_SOURCES[$i]}" "HMDFS_SOURCES[$i]"
  guard_nonroot_path "${HMDFS_CACHES[$i]}" "HMDFS_CACHES[$i]"
  guard_nonroot_path "${HMDFS_BASELINES[$i]}" "HMDFS_BASELINES[$i]"
  guard_nonroot_path "${HMDFS_AGENT_LOGS[$i]}" "HMDFS_AGENT_LOGS[$i]"

  if path_within "${HMDFS_SOURCES[$i]}" "${HMDFS_BASELINES[$i]}" || \
     path_within "${HMDFS_BASELINES[$i]}" "${HMDFS_SOURCES[$i]}"; then
    die "HMDFS source/baseline at index $i contain each other; refusing"
  fi
  if path_within "${HMDFS_SOURCES[$i]}" "${HMDFS_AGENT_LOGS[$i]}" || \
     path_within "${HMDFS_BASELINES[$i]}" "${HMDFS_AGENT_LOGS[$i]}"; then
    die "HMDFS agent log at index $i is inside source/baseline; refusing"
  fi
  if path_within "${HMDFS_SOURCES[$i]}" "${HMDFS_CACHES[$i]}" || \
     path_within "${HMDFS_BASELINES[$i]}" "${HMDFS_CACHES[$i]}"; then
    die "HMDFS cache at index $i is inside source/baseline; refusing"
  fi
done

for ((i = 0; i < ${#MOUNTS[@]}; i++)); do
  guard_nonroot_path "${MOUNTS[$i]}" "HORCRUX_MOUNTS[$i]"
  MOUNTS[$i]="$(canonical_path "${MOUNTS[$i]}")"
  guard_nonroot_path "${MOUNTS[$i]}" "HORCRUX_MOUNTS[$i]"
done

# Every fuzzer TOP must be inside one of the agent mount points.
for top in "${MOUNTS[@]}"; do
  ok=0
  for mnt in "${HMDFS_AGENT_MOUNTS[@]}"; do
    if [[ "$top" == "$mnt" ]] || path_within "$mnt" "$top"; then
      ok=1
      break
    fi
  done
  [[ "$ok" -eq 1 ]] || \
    die "HORCRUX_MOUNTS entry '$top' is not under any HMDFS_AGENT_MOUNTS entry"
done

if [[ "$DRY_RUN" == "1" ]]; then
  log "HMDFS restore DRY-RUN (no changes will be made)"
fi

command -v sed >/dev/null 2>&1 || die "sed is required"
command -v awk >/dev/null 2>&1 || die "awk is required"
[[ -n "$HMDFS_AGENT_PATTERN" && "$HMDFS_AGENT_PATTERN" != *[[:space:]]* ]] || \
  die "HMDFS_AGENT_PATTERN must not be empty or contain whitespace"

# Match only argv[0] of the agent process so wrappers (e.g. campaign runner or
# guest recovery script passing HMDFS_AGENT_BIN/PATTERN in their own argv) are
# never targeted by pkill -f or miscounted by pgrep -f.
AGENT_PATTERN_ERE="$(printf '%s' "$HMDFS_AGENT_PATTERN" | sed 's/[][\(){}.+*?^$|]/\\&/g')"
if [[ "$HMDFS_AGENT_PATTERN" == */* ]]; then
  AGENT_ARGV0_ERE="^[^[:space:]]*${AGENT_PATTERN_ERE}[^[:space:]]*([[:space:]]|$)"
  AGENT_IDX_ERE_PREFIX="^[^[:space:]]*${AGENT_PATTERN_ERE}[^[:space:]]*[[:space:]].*local_idx="
else
  AGENT_ARGV0_ERE="^([^[:space:]]*/)?[^[:space:]]*${AGENT_PATTERN_ERE}[^[:space:]]*([[:space:]]|$)"
  AGENT_IDX_ERE_PREFIX="^([^[:space:]]*/)?[^[:space:]]*${AGENT_PATTERN_ERE}[^[:space:]]*[[:space:]].*local_idx="
fi

for mnt in "${HMDFS_AGENT_MOUNTS[@]}"; do
  if is_mounted "$mnt"; then
    fstype="$(mount_fstype "$mnt")"
    [[ "$fstype" == "hmdfs" ]] || \
      die "refusing to unmount $mnt: fstype '$fstype' is not hmdfs"
  fi
done

log "HMDFS restore: cd / and stop agents"
cd /

if [[ "$DRY_RUN" == "1" ]]; then
  log "[dry-run] would stop agents matching '$HMDFS_AGENT_PATTERN'"
else
  if pgrep -f "$AGENT_ARGV0_ERE" >/dev/null 2>&1; then
    pkill -f "$AGENT_ARGV0_ERE" || true
    exit_loops=$(( HMDFS_AGENT_EXIT_TIMEOUT_SEC * 10 ))
    for ((k = 0; k < exit_loops; k++)); do
      pgrep -f "$AGENT_ARGV0_ERE" >/dev/null 2>&1 || break
      sleep 0.1
    done
    if pgrep -f "$AGENT_ARGV0_ERE" >/dev/null 2>&1; then
      log "hmdfs agent did not exit within ${HMDFS_AGENT_EXIT_TIMEOUT_SEC}s; sending SIGKILL"
      pkill -9 -f "$AGENT_ARGV0_ERE" || true
      sleep 1
    fi
    if pgrep -f "$AGENT_ARGV0_ERE" >/dev/null 2>&1; then
      die "hmdfs agent did not exit even after SIGKILL"
    fi
  else
    log "no running hmdfs agent"
  fi
fi

log "HMDFS restore: unmount"
if [[ "$DRY_RUN" == "1" ]]; then
  for mnt in "${HMDFS_AGENT_MOUNTS[@]}"; do
    log "[dry-run] would umount -l $mnt (and verify)"
  done
else
  for mnt in "${HMDFS_AGENT_MOUNTS[@]}"; do
    if is_mounted "$mnt"; then
      timeout "$HMDFS_UNMOUNT_TIMEOUT_SEC" umount -l "$mnt" || true
    fi
  done
  for mnt in "${HMDFS_AGENT_MOUNTS[@]}"; do
    if is_mounted "$mnt"; then
      timeout "$HMDFS_UNMOUNT_TIMEOUT_SEC" umount -f "$mnt" || true
    fi
    if is_mounted "$mnt"; then
      die "mount point still mounted after umount: $mnt"
    fi
  done
fi

run_cmd sync
log "HMDFS restore: rsync baselines"
for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
  src="${HMDFS_SOURCES[$i]}"
  base="${HMDFS_BASELINES[$i]}"
  log "  rsync $base/ -> $src/"
  run_cmd timeout "$HMDFS_RSYNC_TIMEOUT_SEC" \
    rsync -a --numeric-ids --delete --one-file-system --checksum \
    "$base/" "$src/" || die "rsync failed for source $src"
done

run_cmd sync
if [[ "$HMDFS_DROP_CACHES" == "1" ]]; then
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] would drop caches: echo 3 > /proc/sys/vm/drop_caches"
  else
    log "HMDFS restore: drop caches"
    echo 3 > /proc/sys/vm/drop_caches || die "failed to drop caches"
  fi
fi

log "HMDFS restore: remount"
if [[ "$DRY_RUN" == "1" ]]; then
  for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
    log "[dry-run] would mount -t hmdfs -o merge,local_dst=${HMDFS_AGENT_MOUNTS[$i]},cache_dir=${HMDFS_CACHES[$i]} ${HMDFS_SOURCES[$i]} ${HMDFS_AGENT_MOUNTS[$i]}"
  done
else
  for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
    mnt="${HMDFS_AGENT_MOUNTS[$i]}"
    src="${HMDFS_SOURCES[$i]}"
    cache="${HMDFS_CACHES[$i]}"
    mkdir -p "$mnt" "$cache"
    timeout "$HMDFS_MOUNT_TIMEOUT_SEC" \
      mount -t hmdfs -o "merge,local_dst=${mnt},cache_dir=${cache}" \
      "$src" "$mnt" || die "mount failed: $src -> $mnt"
    if ! is_mounted "$mnt"; then
      die "mount point not present after mount: $mnt"
    fi
  done
fi

AGENT_NET_ARGS=()
if [[ "$HMDFS_AGENT_SAME_IP" == "1" ]]; then
  AGENT_NET_ARGS=(same_ip=1 "base_port=$HMDFS_AGENT_BASE_PORT")
else
  AGENT_NET_ARGS=("port=$HMDFS_AGENT_PORT")
fi
agent_net_desc="${AGENT_NET_ARGS[*]}"

log "HMDFS restore: start agents"
if [[ "$DRY_RUN" == "1" ]]; then
  for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
    log "[dry-run] would start agent: $HMDFS_AGENT_BIN node_num=$HMDFS_NODE_NUM init_ip=$HMDFS_INIT_IP local_idx=$i cids=$HMDFS_CIDS $agent_net_desc mount_point=${HMDFS_AGENT_MOUNTS[$i]} log_file=${HMDFS_AGENT_LOGS[$i]}"
  done
else
  for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
    mnt="${HMDFS_AGENT_MOUNTS[$i]}"
    log_file="${HMDFS_AGENT_LOGS[$i]}"
    mkdir -p "$(dirname "$log_file")"
    rm -f "$log_file"
    nohup "$HMDFS_AGENT_BIN" \
      node_num="$HMDFS_NODE_NUM" \
      init_ip="$HMDFS_INIT_IP" \
      local_idx="$i" \
      cids="$HMDFS_CIDS" \
      "${AGENT_NET_ARGS[@]}" \
      mount_point="$mnt" \
      log_file="$log_file" </dev/null >/dev/null 2>&1 &
    if [[ "$HMDFS_AGENT_STAGGER_SEC" -gt 0 ]]; then
      sleep "$HMDFS_AGENT_STAGGER_SEC"
    fi
  done
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "[dry-run] would wait for each agent to become ready"
else
  log "HMDFS restore: wait for agents"
  for ((i = 0; i < HMDFS_NODE_NUM; i++)); do
    ready=0
    ready_loops=$(( HMDFS_AGENT_READY_TIMEOUT_SEC * 5 ))
    for ((k = 0; k < ready_loops; k++)); do
      if pgrep -f "${AGENT_IDX_ERE_PREFIX}${i}([[:space:]]|$)" >/dev/null 2>&1; then
        ready=1
        break
      fi
      sleep 0.2
    done
    if [[ "$ready" -ne 1 ]]; then
      die "hmdfs agent local_idx=${i} did not become ready"
    fi
  done
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "HMDFS restore DRY-RUN complete"
else
  log "HMDFS restore complete"
fi
exit 0
