#!/usr/bin/env bash
# Pushed over SSH stdin by orangefs_vm_watchdog.py after a VM crash recovery
# restart.  It is idempotent and never runs during normal VM monitoring.
#
# Arguments (24 positional args, all required):
#   1 run_dir
#   2 feedback_dir
#   3 fuzzer_config
#   4 top_marker
#   5 fs_name
#   6 port
#   7 server_root
#   8 server_bin
#   9 fuse_bin
#  10 segment_sec
#  11 total_fuzz_sec
#  12 hard_mount_age_sec
#  13 stall_timeout_sec
#  14 fuzz_checkpoint_interval_sec
#  15 recover_reset_ucov
#  16 mount_0
#  17 mount_1
#  18 mount_2
#  19 fifo_0
#  20 fifo_1
#  21 fifo_2
#  22 server_0
#  23 server_1
#  24 server_2
set -euo pipefail

EXPECTED_ARGS=24

log() {
  printf '[guest-recover] %s\n' "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

# Non-interactive SSH does not source /etc/profile or /root/.bashrc.  Ensure
# standard sbin/bin directories are present (preserving any earlier entries
# such as unit-test harness directories) so setup_orangefs.py, restore scripts,
# and detached run_orangefs_campaign.py resolve tools consistently.
ensure_standard_path() {
  local -a parts=()
  local -a out=()
  local p extra found
  IFS=':' read -r -a parts <<< "${PATH:-}"
  for p in ${parts[@]+"${parts[@]}"}; do
    [[ -n "$p" ]] || continue
    out+=("$p")
  done
  for extra in /usr/local/sbin /usr/local/bin /usr/sbin /sbin; do
    found=0
    for p in ${out[@]+"${out[@]}"}; do
      if [[ "$p" == "$extra" ]]; then
        found=1
        break
      fi
    done
    if [[ "$found" -eq 0 ]]; then
      out+=("$extra")
    fi
  done
  local IFS=':'
  PATH="${out[*]}"
  export PATH
}

ensure_standard_path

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
fs_name="$5"
port="$6"
server_root="$7"
server_bin="$8"
fuse_bin="$9"
segment_sec="${10}"
total_fuzz_sec="${11}"
hard_mount_age_sec="${12}"
stall_timeout_sec="${13}"
fuzz_checkpoint_interval_sec="${14}"
recover_reset_ucov="${15}"
mount_0="${16}"
mount_1="${17}"
mount_2="${18}"
fifo_0="${19}"
fifo_1="${20}"
fifo_2="${21}"
server_0="${22}"
server_1="${23}"
server_2="${24}"

idx=0
for arg in "$@"; do
  idx=$((idx + 1))
  [[ -n "$arg" ]] || die "argument $idx is empty"
done

require_command mkdir
require_command dirname
require_command basename
require_command realpath
require_command kill
require_command awk
require_command sleep
require_command tail
require_command date
require_command python3
require_command flock
require_command nohup
require_command bash
require_command findmnt
require_command rsync

repo_root="${HORCRUX_VM_REPO_ROOT:-/home/HorcruxSourceCode}"
runner="$repo_root/run_orangefs_campaign.py"
setup_script="$repo_root/restore/setup_orangefs.py"
restore_script="$repo_root/restore/restore_orangefs.sh"

[[ -d "$repo_root" ]] || die "repo root not found: $repo_root"
[[ -f "$runner" ]] || die "campaign runner not found: $runner"
[[ -f "$setup_script" ]] || die "setup script not found: $setup_script"
[[ -f "$restore_script" ]] || die "restore script not found: $restore_script"
[[ -f "$fuzzer_config" ]] || die "fuzzer config not found: $fuzzer_config"

cd "$repo_root" || die "cannot cd to $repo_root"
mkdir -p "$run_dir/campaign" || die "cannot create $run_dir/campaign"

pending_json="$run_dir/campaign/recovery_pending.json"
state_json="$run_dir/campaign/campaign_state.json"

check_completion_guard() {
  local state_rc=0
  python3 - "$state_json" "$pending_json" "$repo_root" "$total_fuzz_sec" 9>&- <<'PY' || state_rc=$?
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
    log "campaign already complete according to $state_json"
    printf 'status=already_complete\n'
    exit 0
  elif [[ "$state_rc" -ne 3 ]]; then
    die "campaign state/target validation failed (python exit $state_rc)"
  fi
}

# 1) Check whether run_orangefs_campaign.py already holds campaign.lock.
campaign_lock="$run_dir/campaign.lock"
lock_rc=0
flock -n -E 75 "$campaign_lock" true < /dev/null 2>/dev/null || lock_rc=$?
if [[ "$lock_rc" -eq 75 ]]; then
  log "campaign.lock is already held; refusing duplicate launch"
  printf 'status=already_running\n'
  exit 0
elif [[ "$lock_rc" -ne 0 ]]; then
  die "failed to probe campaign.lock (rc=$lock_rc)"
fi

# 2) Completion guard: pending recovery takes precedence over target budget.
check_completion_guard

# 3) Serialize concurrent watchdog recovery attempts on this run_dir.
recovery_lock="$run_dir/campaign/watchdog-recovery.lock"
exec 9>>"$recovery_lock" || die "cannot open recovery lock: $recovery_lock"
rlock_rc=0
flock -n -E 75 9 < /dev/null 2>/dev/null || rlock_rc=$?
if [[ "$rlock_rc" -eq 75 ]]; then
  die "watchdog-recovery.lock is already held by another recovery attempt"
elif [[ "$rlock_rc" -ne 0 ]]; then
  die "failed to acquire watchdog-recovery.lock (rc=$rlock_rc)"
fi

# Re-check campaign.lock and completion guard after acquiring recovery lock.
lock_rc=0
flock -n -E 75 "$campaign_lock" true < /dev/null 2>/dev/null 9>&- || lock_rc=$?
if [[ "$lock_rc" -eq 75 ]]; then
  printf 'status=already_running\n'
  exit 0
elif [[ "$lock_rc" -ne 0 ]]; then
  die "failed to re-probe campaign.lock (rc=$lock_rc)"
fi
check_completion_guard

runner_flags=(
  --fuzzer-config "$fuzzer_config"
  --run-dir "$run_dir"
  --feedback-dir "$feedback_dir"
  --mounts "$mount_0" "$mount_1" "$mount_2"
  --fifos "$fifo_0" "$fifo_1" "$fifo_2"
  --servers "$server_0" "$server_1" "$server_2"
  --port "$port"
  --fs-name "$fs_name"
  --server-root "$server_root"
  --server-bin "$server_bin"
  --fuse-bin "$fuse_bin"
  --top-marker "$top_marker"
  --segment-sec "$segment_sec"
  --total-fuzz-sec "$total_fuzz_sec"
  --hard-mount-age-sec "$hard_mount_age_sec"
  --stall-timeout-sec "$stall_timeout_sec"
  --fuzz-checkpoint-interval-sec "$fuzz_checkpoint_interval_sec"
  --recover-reset-ucov "$recover_reset_ucov"
)

# 4) Preflight runner CLI + fuzzer config + restore-cmd before touching cluster.
preflight_rc=0
restore_conf="$(python3 - "$repo_root" "$top_marker" "${runner_flags[@]}" 9>&- <<'PY'
import os
import posixpath
import sys

repo_root = sys.argv[1]
top_marker = sys.argv[2]
runner_argv = sys.argv[3:]
sys.path.insert(0, repo_root)
os.chdir(repo_root)
try:
    import run_orangefs_campaign as runner
    args = runner._parse_args(runner_argv)
    cfg = runner._load_fuzzer_config(args.fuzzer_config)
except SystemExit as exc:
    code = exc.code if isinstance(exc.code, int) else 1
    print("runner config preflight failed (SystemExit %s)" % code,
          file=sys.stderr)
    sys.exit(2)
except Exception as exc:
    print("runner config preflight failed: %s" % exc, file=sys.stderr)
    sys.exit(2)

cfg_top = cfg.get("top_marker")
if cfg_top is not None and cfg_top != top_marker:
    print("fuzzer config --top-marker (%r) != %r" % (cfg_top, top_marker),
          file=sys.stderr)
    sys.exit(2)
cfg_fuse = cfg.get("orangefs_fuse_bin")
default_fuse = getattr(
    getattr(runner, "ofs_setup", None),
    "DEFAULT_FUSE_BIN",
    "/opt/orangefs/bin/pvfs2fuse",
)
eff_fuse = posixpath.normpath(cfg_fuse) if cfg_fuse else default_fuse
if eff_fuse != args.fuse_bin:
    print("fuzzer config --orangefs-fuse-bin (%r -> %r) != %r" %
          (cfg_fuse, eff_fuse, args.fuse_bin), file=sys.stderr)
    sys.exit(2)
cfg_trace_root = cfg.get("orangefs_trace_root")
eff_trace_root = (
    runner.DEFAULT_TRACE_ROOT if cfg_trace_root is None
    else str(cfg_trace_root).strip("/"))
if eff_trace_root != top_marker:
    print("fuzzer config --orangefs-trace-root (%r) != %r" %
          (eff_trace_root, top_marker), file=sys.stderr)
    sys.exit(2)

restore_cmd = str(cfg.get("restore_cmd") or "").strip()
if "restore_orangefs.sh" not in restore_cmd:
    print("fuzzer config --restore-cmd must invoke restore_orangefs.sh: %r" %
          (restore_cmd,), file=sys.stderr)
    sys.exit(2)
restore_conf = str(cfg.get("restore_conf") or "").strip()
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
  die "preflight validation failed (python exit $preflight_rc)"
fi
[[ -n "$restore_conf" && -f "$restore_conf" ]] || \
  die "restore config not found: $restore_conf"

# 5) Validate restore.conf with isolated env before destructive actions.
#    Avoid calling realpath directly on FUSE mountpoints so a stale/hung FUSE
#    mount cannot fail (ENOTCONN) or hang preflight before --rebootstrap.
bash -c '
set -euo pipefail
conf="$1"
top_marker="$2"
expected_top="$3"
mount_0="$4"
mount_1="$5"
mount_2="$6"
server_root="$7"
unset ORANGEFS_BASELINE ORANGEFS_TOP_OVERRIDE ORANGEFS_RESTORE_MODE ORANGEFS_SERVER_ROOT ORANGEFS_STORAGE_SNAPSHOT TOP_GUARD_MARKER
# shellcheck source=/dev/null
source "$conf" >&2

check_scalar() {
  local key="$1"
  local decl
  decl="$(declare -p "$key" 2>/dev/null || true)"
  if [[ -z "$decl" ]]; then
    return 1
  fi
  case "$decl" in
    "declare -a "*|"declare -A "*)
      printf "%s must be a scalar, not an array, in %s\n" "$key" "$conf" >&2
      exit 1
      ;;
  esac
  return 0
}

check_scalar ORANGEFS_BASELINE || {
  printf "ORANGEFS_BASELINE is missing in %s\n" "$conf" >&2
  exit 1
}
[[ -n "${ORANGEFS_BASELINE:-}" && "${ORANGEFS_BASELINE}" != *"<FILL_"* ]] || {
  printf "ORANGEFS_BASELINE is empty or placeholder in %s\n" "$conf" >&2
  exit 1
}
[[ "${ORANGEFS_BASELINE}" == /* && "/${ORANGEFS_BASELINE}/" != *"/../"* ]] || {
  printf "ORANGEFS_BASELINE must be an absolute path without ..: %s\n" \
    "$ORANGEFS_BASELINE" >&2
  exit 1
}
[[ -d "${ORANGEFS_BASELINE}" ]] || {
  printf "ORANGEFS_BASELINE directory not found: %s\n" "$ORANGEFS_BASELINE" >&2
  exit 1
}

# If TOP_GUARD_MARKER is defined in restore.conf (including explicit empty ""),
# require it to equal top_marker so restore_orangefs.sh guard_top is active.
if check_scalar TOP_GUARD_MARKER; then
  if [[ "${TOP_GUARD_MARKER}" != "$top_marker" ]]; then
    printf "TOP_GUARD_MARKER (%s) does not match top_marker (%s) in %s\n" \
      "$TOP_GUARD_MARKER" "$top_marker" "$conf" >&2
    exit 1
  fi
fi

# Canonicalize only parent directories of mountpoints (never lstat the FUSE
# mountpoint itself).
mount_parent_canon() {
  local lex parent base cparent
  lex="$(realpath -s -m -- "$1")"
  parent="$(dirname "$lex")"
  base="$(basename "$lex")"
  cparent="$(realpath -m -- "$parent")"
  printf "%s/%s" "${cparent%/}" "$base"
}

canon_m0="$(mount_parent_canon "$mount_0")"
if check_scalar ORANGEFS_TOP_OVERRIDE && [[ -n "${ORANGEFS_TOP_OVERRIDE:-}" ]]; then
  [[ "${ORANGEFS_TOP_OVERRIDE}" != *"<FILL_"* ]] || {
    printf "ORANGEFS_TOP_OVERRIDE contains placeholder in %s\n" "$conf" >&2
    exit 1
  }
  [[ "${ORANGEFS_TOP_OVERRIDE}" == /* && "/${ORANGEFS_TOP_OVERRIDE}/" != *"/../"* ]] || {
    printf "ORANGEFS_TOP_OVERRIDE must be an absolute path without ..: %s\n" \
      "$ORANGEFS_TOP_OVERRIDE" >&2
    exit 1
  }
  lex_override="$(realpath -s -m -- "$ORANGEFS_TOP_OVERRIDE")"
  lex_expected="$(realpath -s -m -- "$expected_top")"
  canon_expected="${canon_m0%/}/$top_marker"
  if [[ "$lex_override" != "$lex_expected" && "$lex_override" != "$canon_expected" ]]; then
    printf "ORANGEFS_TOP_OVERRIDE (%s) does not match %s in %s\n" \
      "$lex_override" "$lex_expected" "$conf" >&2
    exit 1
  fi
fi

if check_scalar ORANGEFS_RESTORE_MODE && [[ -n "${ORANGEFS_RESTORE_MODE:-}" ]]; then
  case "$ORANGEFS_RESTORE_MODE" in
    storage|client) ;;
    *)
      printf "invalid ORANGEFS_RESTORE_MODE (%s) in %s\n" "$ORANGEFS_RESTORE_MODE" "$conf" >&2
      exit 1
      ;;
  esac
fi

if check_scalar ORANGEFS_SERVER_ROOT && [[ -n "${ORANGEFS_SERVER_ROOT:-}" ]]; then
  [[ "${ORANGEFS_SERVER_ROOT}" != *"<FILL_"* ]] || {
    printf "ORANGEFS_SERVER_ROOT contains placeholder in %s\n" "$conf" >&2
    exit 1
  }
  [[ "${ORANGEFS_SERVER_ROOT}" == /* && "/${ORANGEFS_SERVER_ROOT}/" != *"/../"* ]] || {
    printf "ORANGEFS_SERVER_ROOT must be an absolute path without ..: %s\n" \
      "$ORANGEFS_SERVER_ROOT" >&2
    exit 1
  }
  lex_cfg_srv="$(realpath -s -m -- "$ORANGEFS_SERVER_ROOT")"
  canon_cfg_srv="$(realpath -m -- "$ORANGEFS_SERVER_ROOT")"
  lex_arg_srv="$(realpath -s -m -- "$server_root")"
  canon_arg_srv="$(realpath -m -- "$server_root")"
  if [[ "$lex_cfg_srv" != "$lex_arg_srv" && "$canon_cfg_srv" != "$canon_arg_srv" ]]; then
    printf "ORANGEFS_SERVER_ROOT (%s) does not match server_root (%s) in %s\n" \
      "$ORANGEFS_SERVER_ROOT" "$server_root" "$conf" >&2
    exit 1
  fi
fi

if check_scalar ORANGEFS_STORAGE_SNAPSHOT && [[ -n "${ORANGEFS_STORAGE_SNAPSHOT:-}" ]]; then
  [[ "${ORANGEFS_STORAGE_SNAPSHOT}" != *"<FILL_"* ]] || {
    printf "ORANGEFS_STORAGE_SNAPSHOT contains placeholder in %s\n" "$conf" >&2
    exit 1
  }
  [[ "${ORANGEFS_STORAGE_SNAPSHOT}" == /* && "/${ORANGEFS_STORAGE_SNAPSHOT}/" != *"/../"* ]] || {
    printf "ORANGEFS_STORAGE_SNAPSHOT must be an absolute path without ..: %s\n" \
      "$ORANGEFS_STORAGE_SNAPSHOT" >&2
    exit 1
  }
  canon_snap="$(realpath -m -- "$ORANGEFS_STORAGE_SNAPSHOT")"
  [[ "$canon_snap" != "/" ]] || {
    printf "ORANGEFS_STORAGE_SNAPSHOT must not be / in %s\n" "$conf" >&2
    exit 1
  }
fi

canon_baseline="$(realpath -e -- "$ORANGEFS_BASELINE")"
[[ "$canon_baseline" != "/" ]] || {
  printf "ORANGEFS_BASELINE must not be / in %s\n" "$conf" >&2
  exit 1
}
for m in "$mount_0" "$mount_1" "$mount_2"; do
  lex_m="$(realpath -s -m -- "$m")"
  canon_m="$(mount_parent_canon "$m")"
  for candidate in "$lex_m" "$canon_m"; do
    if [[ "$canon_baseline" == "$candidate" || \
          "$canon_baseline" == "${candidate%/}"/* || \
          "$candidate" == "${canon_baseline%/}"/* ]]; then
      printf "ORANGEFS_BASELINE (%s) overlaps mount (%s) in %s\n" \
        "$canon_baseline" "$candidate" "$conf" >&2
      exit 1
    fi
  done
done
lex_srv="$(realpath -s -m -- "$server_root")"
canon_srv="$(realpath -m -- "$server_root")"
for candidate in "$lex_srv" "$canon_srv"; do
  if [[ "$canon_baseline" == "$candidate" || \
        "$canon_baseline" == "${candidate%/}"/* || \
        "$candidate" == "${canon_baseline%/}"/* ]]; then
    printf "ORANGEFS_BASELINE (%s) overlaps server_root (%s) in %s\n" \
      "$canon_baseline" "$candidate" "$conf" >&2
    exit 1
  fi
done
' _ "$restore_conf" "$top_marker" "$mount_0/$top_marker" "$mount_0" "$mount_1" "$mount_2" "$server_root" < /dev/null 9>&- \
  || die "restore.conf validation failed: $restore_conf"

# 6) Re-bootstrap the single-host 3-server/3-client OrangeFS cluster and ucov
#    pool when recovery_pending.json is absent.  After a VM crash reboot, the
#    SysV shmids from the previous boot no longer exist, so pass --reset-ucov
#    and bump coverage_epoch in campaign_state.json when it exists.
if [[ -e "$pending_json" ]]; then
  log "recovery_pending.json exists; leaving rebootstrap/restore to resume campaign"
else
  setup_log="$run_dir/campaign/watchdog-setup.log"
  printf '\n[%s] watchdog recovery setup_orangefs --rebootstrap --reset-ucov\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" >> "$setup_log" || \
    die "cannot append to $setup_log"
  log "rebootstrapping OrangeFS cluster + ucov pool (--reset-ucov) -> $setup_log"
  if ! python3 "$setup_script" \
      --mounts "$mount_0" "$mount_1" "$mount_2" \
      --fifos "$fifo_0" "$fifo_1" "$fifo_2" \
      --servers "$server_0" "$server_1" "$server_2" \
      --port "$port" \
      --fs-name "$fs_name" \
      --server-root "$server_root" \
      --server-bin "$server_bin" \
      --fuse-bin "$fuse_bin" \
      --top-name "$top_marker" \
      --rebootstrap \
      --reset-ucov \
      >> "$setup_log" 2>&1 < /dev/null 9>&-; then
    tail -n 50 "$setup_log" >&2 || true
    die "setup_orangefs.py --rebootstrap --reset-ucov failed"
  fi

  if [[ -f "$state_json" ]]; then
    python3 - "$state_json" 9>&- <<'PY' || \
      die "failed to bump coverage_epoch in $state_json"
import json
import os
import sys

state_path = sys.argv[1]
with open(state_path, "r", encoding="utf-8") as handle:
    payload = json.load(handle)
if not isinstance(payload, dict):
    raise SystemExit("campaign_state.json is not a JSON object")
payload["coverage_epoch"] = int(payload.get("coverage_epoch", 1) or 1) + 1
tmp = "%s.tmp.%d" % (state_path, os.getpid())
try:
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, state_path)
except Exception:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
  fi

  top_0="$mount_0/$top_marker"
  top_1="$mount_1/$top_marker"
  top_2="$mount_2/$top_marker"
  log "restoring OrangeFS TOP via $restore_script"
  HORCRUX_RUN_DIR="$run_dir" \
  HORCRUX_DFS_TYPE="orangefs" \
  HORCRUX_TOP_MARKER="$top_marker" \
  HORCRUX_ORANGEFS_SERVER_ROOT="$server_root" \
  HORCRUX_RESTORE_CONF="$restore_conf" \
  HORCRUX_RESTORE_DRY_RUN="0" \
  HORCRUX_MOUNTS="$(printf '%s\n%s\n%s' "$top_0" "$top_1" "$top_2")" \
    bash "$restore_script" < /dev/null >&2 9>&- \
    || die "restore_orangefs.sh failed"
fi

# 7) Launch run_orangefs_campaign.py detached (closing fd 9 and stdin).
resume_log="$run_dir/campaign/watchdog-resume.log"
printf '\n[%s] watchdog recovery resume launch\n' \
  "$(date '+%Y-%m-%d %H:%M:%S')" >> "$resume_log" || \
  die "cannot append to $resume_log"

log "launching detached run_orangefs_campaign.py -> $resume_log"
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

exit_rc=0
wait "$run_pid" 2>/dev/null || exit_rc=$?
if [[ "$exit_rc" -eq 0 ]]; then
  printf 'status=already_complete\n'
  exit 0
fi
printf 'ERROR: run_orangefs_campaign.py exited early (pid=%s rc=%d)\n' \
  "$run_pid" "$exit_rc" >&2
tail -n 50 "$resume_log" >&2 || true
exit 1
