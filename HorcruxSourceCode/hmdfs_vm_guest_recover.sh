#!/usr/bin/env bash
# Pushed over SSH stdin by hmdfs_vm_watchdog.py after a VM crash recovery
# restart.  It is idempotent and never runs during normal VM monitoring.
#
# Arguments (29 positional args, all required):
#   1 run_dir
#   2 feedback_dir
#   3 fuzzer_config
#   4 top_marker
#   5 agent_bin
#   6 agent_pattern
#   7 cids (cid0;cid1;cid2)
#   8 init_ip
#   9 base_port
#  10 segment_sec
#  11 total_fuzz_sec
#  12 hard_mount_age_sec
#  13 stall_timeout_sec
#  14 fuzz_checkpoint_interval_sec
#  15 mount_0
#  16 mount_1
#  17 mount_2
#  18 source_0
#  19 source_1
#  20 source_2
#  21 cache_0
#  22 cache_1
#  23 cache_2
#  24 baseline_0
#  25 baseline_1
#  26 baseline_2
#  27 agent_log_0
#  28 agent_log_1
#  29 agent_log_2
set -euo pipefail

EXPECTED_ARGS=29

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
top_marker="$4"
agent_bin="$5"
agent_pattern="$6"
cids="$7"
init_ip="$8"
base_port="$9"
segment_sec="${10}"
total_fuzz_sec="${11}"
hard_mount_age_sec="${12}"
stall_timeout_sec="${13}"
fuzz_checkpoint_interval_sec="${14}"
mount_0="${15}"
mount_1="${16}"
mount_2="${17}"
source_0="${18}"
source_1="${19}"
source_2="${20}"
cache_0="${21}"
cache_1="${22}"
cache_2="${23}"
baseline_0="${24}"
baseline_1="${25}"
baseline_2="${26}"
agent_log_0="${27}"
agent_log_1="${28}"
agent_log_2="${29}"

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
require_command realpath
require_command nohup
require_command kill
require_command awk
require_command tail
require_command sleep
require_command date

[[ -d "$repo_root" ]] || die "repo root not found: $repo_root"
restore_script="$repo_root/restore/restore_hmdfs.sh"
setup_script="$repo_root/restore/setup_hmdfs.py"
runner="$repo_root/run_hmdfs_campaign.py"
for required_file in "$restore_script" "$setup_script" "$runner"; do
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
#    this shell until exit; all child commands close fd 9 and detach stdin
#    so a background agent or runner can never inherit the recovery lock or
#    keep the SSH pipe open.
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
  --mounts "$mount_0" "$mount_1" "$mount_2"
  --top-marker "$top_marker"
  --fuzzer-config "$fuzzer_config"
  --setup-sources "$source_0" "$source_1" "$source_2"
  --setup-caches "$cache_0" "$cache_1" "$cache_2"
  --setup-baselines "$baseline_0" "$baseline_1" "$baseline_2"
  --setup-agent-logs "$agent_log_0" "$agent_log_1" "$agent_log_2"
  --setup-agent-bin "$agent_bin"
  --setup-agent-pattern "$agent_pattern"
  --setup-cids "$cids"
  --setup-init-ip "$init_ip"
  --setup-base-port "$base_port"
  --segment-sec "$segment_sec"
  --total-fuzz-sec "$total_fuzz_sec"
  --hard-mount-age-sec "$hard_mount_age_sec"
  --stall-timeout-sec "$stall_timeout_sec"
  --fuzz-checkpoint-interval-sec "$fuzz_checkpoint_interval_sec"
)

# 4. Preflight the exact runner arguments and fuzzer config BEFORE touching
#    HMDFS mounts, sources, or agents.  Also resolve the fuzzer config's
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
    import run_hmdfs_campaign as campaign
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
restore_cmd = str(config.get("restore_cmd") or "").strip()
if not restore_cmd:
    print("fuzzer config must include --restore-cmd", file=sys.stderr)
    sys.exit(2)
if "restore_hmdfs_shared" in restore_cmd or \
        "restore_hmdfs.sh" not in restore_cmd:
    print("fuzzer config --restore-cmd must invoke restore_hmdfs.sh "
          "(got %r)" % (restore_cmd,), file=sys.stderr)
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

# 5. Verify restore.conf explicitly defines this watchdog's HMDFS local3
#    topology before any destructive restore/remount.  Inherited environment
#    values and restore_hmdfs.sh defaults must not fill in missing keys.
conf_dump="$(bash -c '
set -euo pipefail
unset HMDFS_NODE_NUM HMDFS_INIT_IP HMDFS_AGENT_SAME_IP HMDFS_AGENT_BASE_PORT \
  HMDFS_AGENT_BIN HMDFS_AGENT_PATTERN HMDFS_CIDS \
  HMDFS_AGENT_MOUNTS HMDFS_SOURCES HMDFS_CACHES HMDFS_BASELINES HMDFS_AGENT_LOGS
source "$1"

for key in HMDFS_NODE_NUM HMDFS_INIT_IP HMDFS_AGENT_SAME_IP HMDFS_AGENT_BASE_PORT \
  HMDFS_AGENT_BIN HMDFS_AGENT_PATTERN HMDFS_CIDS; do
  decl="$(declare -p "$key" 2>/dev/null || true)"
  if [[ -z "$decl" ]]; then
    printf "restore config missing required %s: %s\n" "$key" "$1" >&2
    exit 2
  fi
  if [[ "$decl" == "declare -a "* || "$decl" == "declare -A "* ]]; then
    printf "restore config %s must be a scalar, not an array: %s\n" "$key" "$1" >&2
    exit 2
  fi
  if [[ -z "${!key:-}" ]]; then
    printf "restore config missing required %s: %s\n" "$key" "$1" >&2
    exit 2
  fi
done

check_arr() {
  local name="$1"
  local conf="$2"
  local decl
  decl="$(declare -p "$name" 2>/dev/null || true)"
  if [[ -z "$decl" ]]; then
    printf "restore config missing required %s: %s\n" "$name" "$conf" >&2
    exit 2
  fi
  if [[ "$decl" != "declare -a "* ]]; then
    printf "restore config %s must be an indexed array: %s\n" "$name" "$conf" >&2
    exit 2
  fi
  local -n ref="$name"
  if [[ "${#ref[@]}" -ne 3 ]]; then
    printf "restore config %s must have 3 entries (got %d): %s\n" "$name" "${#ref[@]}" "$conf" >&2
    exit 2
  fi
  local i
  for i in 0 1 2; do
    if [[ -z "${ref[$i]:-}" ]]; then
      printf "restore config %s[%d] is empty: %s\n" "$name" "$i" "$conf" >&2
      exit 2
    fi
  done
}

for arr in HMDFS_AGENT_MOUNTS HMDFS_SOURCES HMDFS_CACHES HMDFS_BASELINES HMDFS_AGENT_LOGS; do
  check_arr "$arr" "$1"
done

printf "%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s\x1f%s" \
  "$HMDFS_NODE_NUM" \
  "$HMDFS_AGENT_SAME_IP" \
  "$HMDFS_INIT_IP" \
  "$HMDFS_AGENT_BASE_PORT" \
  "$HMDFS_AGENT_BIN" \
  "$HMDFS_AGENT_PATTERN" \
  "$HMDFS_CIDS" \
  "${HMDFS_AGENT_MOUNTS[0]}" "${HMDFS_AGENT_MOUNTS[1]}" "${HMDFS_AGENT_MOUNTS[2]}" \
  "${HMDFS_SOURCES[0]}" "${HMDFS_SOURCES[1]}" "${HMDFS_SOURCES[2]}" \
  "${HMDFS_CACHES[0]}" "${HMDFS_CACHES[1]}" "${HMDFS_CACHES[2]}" \
  "${HMDFS_BASELINES[0]}" "${HMDFS_BASELINES[1]}" "${HMDFS_BASELINES[2]}" \
  "${HMDFS_AGENT_LOGS[0]}" "${HMDFS_AGENT_LOGS[1]}" "${HMDFS_AGENT_LOGS[2]}"
' _ "$restore_conf" < /dev/null 9>&-)" || die "cannot load restore config: $restore_conf"

IFS=$'\x1f' read -r \
  conf_node_num conf_same_ip conf_init_ip conf_base_port \
  conf_agent_bin conf_agent_pattern conf_cids \
  conf_mount_0 conf_mount_1 conf_mount_2 \
  conf_source_0 conf_source_1 conf_source_2 \
  conf_cache_0 conf_cache_1 conf_cache_2 \
  conf_baseline_0 conf_baseline_1 conf_baseline_2 \
  conf_log_0 conf_log_1 conf_log_2 <<< "$conf_dump"

[[ "$conf_node_num" == "3" ]] || \
  die "restore config HMDFS_NODE_NUM must be 3 (got '${conf_node_num}')"
[[ "$conf_same_ip" == "1" ]] || \
  die "restore config HMDFS_AGENT_SAME_IP must be 1 (got '${conf_same_ip}')"
[[ "$conf_init_ip" == "$init_ip" ]] || \
  die "restore config HMDFS_INIT_IP ($conf_init_ip) does not match init_ip ($init_ip)"
[[ "$conf_base_port" == "$base_port" ]] || \
  die "restore config HMDFS_AGENT_BASE_PORT ($conf_base_port) does not match base_port ($base_port)"
[[ "$conf_agent_pattern" == "$agent_pattern" ]] || \
  die "restore config HMDFS_AGENT_PATTERN ($conf_agent_pattern) does not match agent_pattern ($agent_pattern)"
[[ "$conf_cids" == "$cids" ]] || \
  die "restore config HMDFS_CIDS does not match configured cids"

canon_agent_bin="$(realpath -e -- "$agent_bin" 2>/dev/null || true)"
canon_conf_agent_bin="$(realpath -e -- "$conf_agent_bin" 2>/dev/null || true)"
[[ -n "$canon_agent_bin" && -x "$canon_agent_bin" ]] || \
  die "agent_bin not found or not executable: $agent_bin"
[[ -n "$canon_conf_agent_bin" && "$canon_conf_agent_bin" == "$canon_agent_bin" ]] || \
  die "restore config HMDFS_AGENT_BIN ($conf_agent_bin) does not match agent_bin ($agent_bin)"

expected_mounts=("$mount_0" "$mount_1" "$mount_2")
conf_mounts=("$conf_mount_0" "$conf_mount_1" "$conf_mount_2")
expected_sources=("$source_0" "$source_1" "$source_2")
conf_sources=("$conf_source_0" "$conf_source_1" "$conf_source_2")
expected_caches=("$cache_0" "$cache_1" "$cache_2")
conf_caches=("$conf_cache_0" "$conf_cache_1" "$conf_cache_2")
expected_baselines=("$baseline_0" "$baseline_1" "$baseline_2")
conf_baselines=("$conf_baseline_0" "$conf_baseline_1" "$conf_baseline_2")
expected_logs=("$agent_log_0" "$agent_log_1" "$agent_log_2")
conf_logs=("$conf_log_0" "$conf_log_1" "$conf_log_2")

for i in 0 1 2; do
  canon_mnt="$(realpath -m -- "${expected_mounts[$i]}")"
  canon_conf_mnt="$(realpath -m -- "${conf_mounts[$i]}")"
  [[ "$canon_conf_mnt" == "$canon_mnt" ]] || \
    die "restore config HMDFS_AGENT_MOUNTS[$i] (${conf_mounts[$i]}) does not match mount ($canon_mnt)"

  canon_src="$(realpath -e -- "${expected_sources[$i]}" 2>/dev/null || true)"
  canon_conf_src="$(realpath -e -- "${conf_sources[$i]}" 2>/dev/null || true)"
  [[ -n "$canon_src" && -d "$canon_src" ]] || \
    die "source[$i] directory not found: ${expected_sources[$i]}"
  [[ -n "$canon_conf_src" && "$canon_conf_src" == "$canon_src" ]] || \
    die "restore config HMDFS_SOURCES[$i] (${conf_sources[$i]}) does not match source ($canon_src)"

  canon_base="$(realpath -e -- "${expected_baselines[$i]}" 2>/dev/null || true)"
  canon_conf_base="$(realpath -e -- "${conf_baselines[$i]}" 2>/dev/null || true)"
  [[ -n "$canon_base" && -d "$canon_base" ]] || \
    die "baseline[$i] directory not found: ${expected_baselines[$i]}"
  [[ -n "$canon_conf_base" && "$canon_conf_base" == "$canon_base" ]] || \
    die "restore config HMDFS_BASELINES[$i] (${conf_baselines[$i]}) does not match baseline ($canon_base)"

  canon_cache="$(realpath -m -- "${expected_caches[$i]}")"
  canon_conf_cache="$(realpath -m -- "${conf_caches[$i]}")"
  [[ "$canon_conf_cache" == "$canon_cache" ]] || \
    die "restore config HMDFS_CACHES[$i] (${conf_caches[$i]}) does not match cache ($canon_cache)"

  canon_log="$(realpath -m -- "${expected_logs[$i]}")"
  canon_conf_log="$(realpath -m -- "${conf_logs[$i]}")"
  [[ "$canon_conf_log" == "$canon_log" ]] || \
    die "restore config HMDFS_AGENT_LOGS[$i] (${conf_logs[$i]}) does not match agent_log ($canon_log)"
done

# 6. Pending recovery owns the next restore/remount; otherwise restore all
#    three HMDFS sources, mount, start the three local3 agents, and wait for
#    peer readiness before launching the resume campaign.
if [[ -e "$pending_path" ]]; then
  log "recovery_pending.json exists; leaving restore/remount to resume campaign"
else
  hmdfs_tops="$(printf '%s/%s\n%s/%s\n%s/%s' \
    "$mount_0" "$top_marker" \
    "$mount_1" "$top_marker" \
    "$mount_2" "$top_marker")"
  if ! HORCRUX_MOUNTS="$hmdfs_tops" \
       HORCRUX_DFS_TYPE="hmdfs" \
       HORCRUX_TOP_MARKER="$top_marker" \
       HORCRUX_RESTORE_CONF="$restore_conf" \
       bash "$restore_script" < /dev/null 9>&-; then
    die "restore_hmdfs.sh failed"
  fi
  if ! python3 "$setup_script" \
      --mounts "$mount_0" "$mount_1" "$mount_2" \
      --sources "$source_0" "$source_1" "$source_2" \
      --caches "$cache_0" "$cache_1" "$cache_2" \
      --baselines "$baseline_0" "$baseline_1" "$baseline_2" \
      --agent-logs "$agent_log_0" "$agent_log_1" "$agent_log_2" \
      --agent-bin "$agent_bin" \
      --agent-pattern "$agent_pattern" \
      --cids "$cids" \
      --init-ip "$init_ip" \
      --base-port "$base_port" \
      --top-name "$top_marker" \
      --check --wait --settle < /dev/null 9>&-; then
    die "setup_hmdfs.py readiness check failed"
  fi
fi

# 7. Start the resume campaign detached.  Never pass --initial-setup,
#    --initial-seed-sources, or --recovery-seed-sources here.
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
