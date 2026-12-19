#!/usr/bin/env bash
# Pushed over SSH stdin by nfs_vm_watchdog.py after a VM crash recovery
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
require_command realpath
require_command nohup
require_command kill
require_command awk
require_command tail
require_command sleep
require_command date

[[ -d "$repo_root" ]] || die "repo root not found: $repo_root"
start_nfs_script="$repo_root/restore/start_nfs_server.sh"
restore_script="$repo_root/restore/restore_nfs.sh"
setup_script="$repo_root/restore/setup_nfs.py"
runner="$repo_root/run_nfs_campaign.py"
for required_file in "$start_nfs_script" "$restore_script" \
                     "$setup_script" "$runner"; do
  [[ -f "$required_file" ]] || die "missing $required_file"
done

# Run all Python imports / relative fuzzer-config paths from the repo root,
# independent of the SSH session's default cwd.
cd "$repo_root" || die "cannot cd to $repo_root"
mkdir -p "$run_dir/campaign" || die "cannot create $run_dir/campaign"

# 1. If the campaign runner already holds campaign.lock, recovery is done.
lock_path="$run_dir/campaign.lock"
flock_rc=0
flock -n -E 75 "$lock_path" true 2>/dev/null || flock_rc=$?
if [[ "$flock_rc" -eq 75 ]]; then
  printf 'status=already_running\n'
  exit 0
elif [[ "$flock_rc" -ne 0 ]]; then
  die "cannot check campaign lock $lock_path (flock rc=$flock_rc)"
fi

# 2. Completion guard: pending recovery takes precedence over the stored
#    state target; the effective target is the watchdog's total_fuzz_sec
#    (the runner overwrites state target_fuzz_sec with this same value).
state_path="$run_dir/campaign/campaign_state.json"
pending_path="$run_dir/campaign/recovery_pending.json"
state_rc=0
python3 - "$state_path" "$pending_path" "$repo_root" "$total_fuzz_sec" <<'PY' || state_rc=$?
import json
import math
import os
import sys

state_path, pending_path, repo_root, total_text = sys.argv[1:5]
sys.path.insert(0, repo_root)
try:
    from config import parse_duration
except Exception as exc:
    print("cannot import config.parse_duration: %s" % exc, file=sys.stderr)
    sys.exit(2)
try:
    target = float(parse_duration(total_text))
except Exception as exc:
    print("invalid total_fuzz_sec %r: %s" % (total_text, exc), file=sys.stderr)
    sys.exit(2)
if not math.isfinite(target) or target < 0:
    print("total_fuzz_sec must be finite and >= 0", file=sys.stderr)
    sys.exit(2)

total = 0.0
if os.path.exists(state_path):
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("not a JSON object")
        raw = payload.get("total_fuzz_sec", 0)
        if raw is None:
            raw = 0
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError("total_fuzz_sec is not numeric")
        total = float(raw)
        if not math.isfinite(total) or total < 0:
            raise ValueError("total_fuzz_sec must be finite and >= 0")
    except Exception as exc:
        print("invalid campaign_state.json: %s" % exc, file=sys.stderr)
        sys.exit(2)

if os.path.exists(pending_path):
    sys.exit(3)
if target > 0 and total >= target:
    sys.exit(0)
sys.exit(3)
PY
if [[ "$state_rc" -eq 0 ]]; then
  printf 'status=already_complete\n'
  exit 0
elif [[ "$state_rc" -eq 3 ]]; then
  :
else
  die "campaign state/target validation failed (python exit $state_rc)"
fi

# 3. Serialize the destructive boot/recovery phase.  This lock is held by
#    this shell until exit; all child commands close fd 9 so a background
#    runner or daemon can never inherit the recovery lock.
recovery_lock="$run_dir/campaign/watchdog-recovery.lock"
exec 9>"$recovery_lock" || die "cannot open recovery lock: $recovery_lock"
flock_rc=0
flock -n -E 75 9 2>/dev/null || flock_rc=$?
if [[ "$flock_rc" -eq 75 ]]; then
  die "another watchdog recovery is already in progress"
elif [[ "$flock_rc" -ne 0 ]]; then
  die "cannot acquire recovery lock $recovery_lock (flock rc=$flock_rc)"
fi

runner_flags=(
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

# 4. Preflight the exact runner arguments and fuzzer config BEFORE touching
#    NFS services or the export tree.  Also resolve the fuzzer config's
#    --restore-conf so direct restore uses the same file as runner recovery.
preflight_rc=0
restore_conf="$(python3 - "$repo_root" "${runner_flags[@]}" 9>&- <<'PY'
import os
import sys

repo_root = sys.argv[1]
argv = sys.argv[2:]
sys.path.insert(0, repo_root)
os.chdir(repo_root)
try:
    import run_nfs_campaign as campaign
    args = campaign._parse_args(argv)
    config = campaign._load_fuzzer_config(args.fuzzer_config)
except SystemExit as exc:
    code = exc.code if isinstance(exc.code, int) else 1
    print("runner config preflight failed (SystemExit %s)" % code,
          file=sys.stderr)
    sys.exit(2)
except Exception as exc:
    print("runner config preflight failed: %s" % exc, file=sys.stderr)
    sys.exit(2)
if not str(config.get("restore_cmd") or "").strip():
    print("fuzzer config must include --restore-cmd", file=sys.stderr)
    sys.exit(2)
restore_conf = str(config.get("restore_conf") or "").strip()
if not restore_conf:
    restore_conf = os.path.join(repo_root, "restore", "restore.conf")
if not os.path.isabs(restore_conf):
    restore_conf = os.path.abspath(restore_conf)
if not os.path.isfile(restore_conf):
    print("restore config not found: %s" % restore_conf, file=sys.stderr)
    sys.exit(2)
print(restore_conf)
PY
)" || preflight_rc=$?
if [[ "$preflight_rc" -ne 0 ]]; then
  die "runner/fuzzer config preflight failed (python exit $preflight_rc)"
fi
[[ -n "$restore_conf" ]] || die "cannot determine restore config path"
[[ -f "$restore_conf" ]] || die "restore config not found: $restore_conf"

# 5. Verify restore.conf explicitly defines this watchdog's NFS topology
#    before any destructive restore/remount.  Inherited environment values
#    and restore_nfs.sh defaults must not fill in missing keys.
conf_dump="$(bash -c '
set -euo pipefail
unset NFS_SERVER NFS_EXPORT_TOP NFS_BASELINE TOP_GUARD_MARKER
source "$1"
for key in NFS_SERVER NFS_EXPORT_TOP NFS_BASELINE TOP_GUARD_MARKER; do
  if [[ ! -v "$key" ]]; then
    printf "restore config missing required %s: %s\n" "$key" "$1" >&2
    exit 2
  fi
done
printf "%s\x1f%s\x1f%s\x1f%s" "${NFS_SERVER:-}" "${NFS_EXPORT_TOP:-}" "${NFS_BASELINE:-}" "${TOP_GUARD_MARKER:-}"
' _ "$restore_conf" 9>&-)" || die "cannot load restore config: $restore_conf"
IFS=$'\x1f' read -r conf_server conf_export conf_baseline conf_marker <<< "$conf_dump"
[[ "$conf_server" == "local" ]] || \
  die "restore config NFS_SERVER must be 'local' (got '${conf_server}')"
canon_export_top="$(realpath -e -- "$export_top" 2>/dev/null || true)"
canon_baseline="$(realpath -e -- "$baseline" 2>/dev/null || true)"
canon_conf_export="$(realpath -e -- "$conf_export" 2>/dev/null || true)"
canon_conf_baseline="$(realpath -e -- "$conf_baseline" 2>/dev/null || true)"
[[ -n "$canon_export_top" ]] || die "export_top directory not found: $export_top"
[[ -n "$canon_baseline" ]] || die "baseline directory not found: $baseline"
[[ -n "$canon_conf_export" && "$canon_conf_export" == "$canon_export_top" ]] || \
  die "restore config NFS_EXPORT_TOP ($conf_export) does not match export_top ($export_top)"
[[ -n "$canon_conf_baseline" && "$canon_conf_baseline" == "$canon_baseline" ]] || \
  die "restore config NFS_BASELINE ($conf_baseline) does not match baseline ($baseline)"
[[ "$conf_marker" == "$top_marker" ]] || \
  die "restore config TOP_GUARD_MARKER ($conf_marker) does not match top_marker ($top_marker)"

# 6. Idempotent NFS server startup/export refresh.
export_root="$(dirname "$export_top")"
if ! EXPORT_ROOT="$export_root" bash "$start_nfs_script" 9>&-; then
  die "NFS server startup failed"
fi

# 7. Pending recovery owns the next restore/remount; otherwise restore the
#    server export and remount all three NFS clients now.
if [[ -e "$pending_path" ]]; then
  log "recovery_pending.json exists; leaving restore/remount to resume campaign"
else
  if ! HORCRUX_RESTORE_CONF="$restore_conf" bash "$restore_script" 9>&-; then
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
      --remount --check 9>&-; then
    die "setup_nfs.py remount/check failed"
  fi
fi

# 8. Start the resume campaign detached.  Never pass --initial-setup,
#    --initial-seed-source, or --recovery-seed-source here.
resume_log="$run_dir/campaign/watchdog-resume.log"
printf '\n[%s] watchdog recovery resume launch\n' \
  "$(date '+%Y-%m-%d %H:%M:%S')" >> "$resume_log" || \
  die "cannot append to $resume_log"

nohup python3 "$runner" "${runner_flags[@]}" \
  >> "$resume_log" 2>&1 < /dev/null 9>&- &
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

runner_rc=0
wait "$run_pid" 2>/dev/null || runner_rc=$?
if [[ "$runner_rc" -eq 0 ]]; then
  printf 'status=already_complete\n'
  exit 0
fi

printf 'ERROR: resume campaign exited during startup (pid=%s rc=%d)\n' \
  "$run_pid" "$runner_rc" >&2
tail -n 50 "$resume_log" >&2 || true
exit 1
