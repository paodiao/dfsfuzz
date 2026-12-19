#!/usr/bin/env bash
# Pushed over SSH stdin by horcrux_vm_watchdog.py after a VM crash recovery
# restart.  It is idempotent and never runs during normal VM monitoring.
#
# Arguments (21 positional args, all required):
#   1 run_dir
#   2 feedback_dir
#   3 fuzzer_config
#   4 export_top
#   5 baseline
#   6 top_marker
#   7 mount_opts
#   8 segment_sec
#   9 total_fuzz_sec
#  10 hard_mount_age_sec
#  11 stall_timeout_sec
#  12 fuzz_checkpoint_interval_sec
#  13 mount_a
#  14 mount_b
#  15 mount_c
#  16 server_ip_a
#  17 server_ip_b
#  18 server_ip_c
#  19 hostname_a
#  20 hostname_b
#  21 hostname_c
set -euo pipefail

EXPECTED_ARGS=21

log() {
  printf '[guest-recover] %s\n' "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

require_command() {
  local name="$1"
  command -v "$name" >/dev/null 2>&1 || die "required command not found: $name"
}

[[ "$#" -eq "$EXPECTED_ARGS" ]] || \
  die "expected $EXPECTED_ARGS arguments, got $#"

run_dir="$1"
feedback_dir="$2"
fuzzer_config="$3"
export_top="$4"
baseline="$5"
top_marker="$6"
mount_opts="$7"
segment_sec="$8"
total_fuzz_sec="$9"
hard_mount_age_sec="${10}"
stall_timeout_sec="${11}"
fuzz_checkpoint_interval_sec="${12}"
mount_a="${13}"
mount_b="${14}"
mount_c="${15}"
ip_a="${16}"
ip_b="${17}"
ip_c="${18}"
host_a="${19}"
host_b="${20}"
host_c="${21}"

idx=0
for arg in "$@"; do
  idx=$((idx + 1))
  [[ -n "$arg" ]] || die "argument $idx is empty"
done

# Fixed VM repo path.  HORCRUX_VM_REPO_ROOT is intentionally not set by the
# host script; it exists only so the recovery script can be unit-tested
# against a temporary fake repo tree without touching /home/HorcruxSourceCode.
repo_root="${HORCRUX_VM_REPO_ROOT:-/home/HorcruxSourceCode}"

require_command mkdir
require_command flock
require_command python3
require_command bash
require_command dirname
require_command nohup
require_command kill
require_command cat
require_command awk
require_command tail
require_command sleep

mkdir -p "$run_dir/campaign" || die "cannot create $run_dir/campaign"

# 1. Idempotence/completion guards.  Check the campaign lock with a one-shot
#    flock so the lock is released immediately before we later start a runner.
lock_path="$run_dir/campaign.lock"
if flock -n "$lock_path" true 2>/dev/null; then
  :
else
  if [[ -e "$lock_path" ]]; then
    printf 'status=already_running\n'
    exit 0
  fi
  die "cannot check campaign lock: $lock_path"
fi

state_path="$run_dir/campaign/campaign_state.json"
if [[ -e "$state_path" ]]; then
  rc=0
  python3 - "$state_path" <<'PY' || rc=$?
import json
import math
import sys

path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("campaign_state.json is not a JSON object")
    values = []
    for key in ("target_fuzz_sec", "total_fuzz_sec"):
        raw = payload.get(key, 0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError("%s is not numeric" % key)
        value = float(raw)
        if not math.isfinite(value) or value < 0:
            raise ValueError("%s must be finite and >= 0" % key)
        values.append(value)
except Exception as exc:
    print("invalid campaign_state.json: %s" % exc, file=sys.stderr)
    sys.exit(2)

target, total = values
sys.exit(0 if target > 0 and total >= target else 3)
PY
  if [[ "$rc" -eq 0 ]]; then
    printf 'status=already_complete\n'
    exit 0
  elif [[ "$rc" -eq 3 ]]; then
    :
  else
    die "campaign_state.json is unreadable or invalid (python exit $rc)"
  fi
fi

# 2. Idempotent NFS server startup/export refresh.
start_nfs_script="$repo_root/restore/start_nfs_server.sh"
[[ -f "$start_nfs_script" ]] || die "missing $start_nfs_script"
export_root="$(dirname "$export_top")"
if ! EXPORT_ROOT="$export_root" bash "$start_nfs_script"; then
  die "NFS server startup failed"
fi

# 3. Pending recovery owns the next restore/remount; otherwise restore the
#    server export and remount all three NFS clients now.
pending_path="$run_dir/campaign/recovery_pending.json"
if [[ -e "$pending_path" ]]; then
  log "recovery_pending.json exists; leaving restore/remount to resume campaign"
else
  restore_script="$repo_root/restore/restore_nfs.sh"
  setup_script="$repo_root/restore/setup_nfs.py"
  [[ -f "$restore_script" ]] || die "missing $restore_script"
  [[ -f "$setup_script" ]] || die "missing $setup_script"

  if ! bash "$restore_script"; then
    die "restore_nfs.sh failed"
  fi
  if ! python3 "$setup_script" \
      --mounts "$mount_a" "$mount_b" "$mount_c" \
      --server-ips "$ip_a" "$ip_b" "$ip_c" \
      --hostnames "$host_a" "$host_b" "$host_c" \
      --mount-opts "$mount_opts" \
      --export-top "$export_top" \
      --baseline "$baseline" \
      --top-name "$top_marker" \
      --remount --check; then
    die "setup_nfs.py remount/check failed"
  fi
fi

# 4. Start the resume campaign detached.  Never pass --initial-setup,
#    --initial-seed-source, or --recovery-seed-source here.
runner="$repo_root/run_nfs_campaign.py"
[[ -f "$runner" ]] || die "missing $runner"

resume_log="$run_dir/campaign/watchdog-resume.log"
printf '\n[%s] watchdog recovery resume launch\n' \
  "$(date '+%Y-%m-%d %H:%M:%S')" >> "$resume_log"

cmd=(
  python3 "$runner"
  --run-dir "$run_dir"
  --feedback-dir "$feedback_dir"
  --mounts "$mount_a" "$mount_b" "$mount_c"
  --top-marker "$top_marker"
  --fuzzer-config "$fuzzer_config"
  --setup-server-ips "$ip_a" "$ip_b" "$ip_c"
  --setup-hostnames "$host_a" "$host_b" "$host_c"
  --setup-export-top "$export_top"
  --setup-baseline "$baseline"
  --setup-mount-opts "$mount_opts"
  --segment-sec "$segment_sec"
  --total-fuzz-sec "$total_fuzz_sec"
  --hard-mount-age-sec "$hard_mount_age_sec"
  --stall-timeout-sec "$stall_timeout_sec"
  --fuzz-checkpoint-interval-sec "$fuzz_checkpoint_interval_sec"
)
nohup "${cmd[@]}" >> "$resume_log" 2>&1 < /dev/null &
run_pid=$!

sleep 3
alive=0
if kill -0 "$run_pid" 2>/dev/null; then
  proc_state="$(awk '{ sub(/^.*\) /, ""); print $1 }' \
    "/proc/$run_pid/stat" 2>/dev/null || true)"
  if [[ -n "$proc_state" && "$proc_state" != "Z" && "$proc_state" != "X" ]]; then
    alive=1
  fi
fi

if [[ "$alive" -eq 1 ]]; then
  printf 'status=started\nrun_pid=%s\n' "$run_pid"
  exit 0
fi

printf 'ERROR: resume campaign did not stay running (pid=%s)\n' "$run_pid" >&2
tail -n 50 "$resume_log" >&2 || true
exit 1
