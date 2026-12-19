#!/usr/bin/env bash
# Idempotent NFS server startup and export refresh.
#
# Starts rpc.statd/nfs-kernel-server only when needed, runs rpc.nfsd when
# /proc/fs/nfsd/threads is 0, refreshes exports with exportfs -ra, and
# verifies threads, wildcard port 2049, and the configured export root with
# fsid=0.
#
# Never runs `systemctl restart nfs-kernel-server`: on the 5.15 target an
# unconditional restart can hit svc_destroy's BUG_ON and panic the VM.
set -euo pipefail

EXPORT_ROOT="${EXPORT_ROOT:-/mnt/tbdisk/horcrux-nfs}"
NFSD_THREADS="${NFSD_THREADS:-8}"

log() {
  printf '[start_nfs_server] %s\n' "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

require_command() {
  local name="$1"
  command -v "$name" >/dev/null 2>&1 || die "required command not found: $name"
}

require_command id
[[ "$(id -u)" -eq 0 ]] || die "must run as root"
[[ -n "$EXPORT_ROOT" ]] || die "EXPORT_ROOT must not be empty"
[[ "$EXPORT_ROOT" == /* ]] || die "EXPORT_ROOT must be an absolute path: $EXPORT_ROOT"
[[ "$EXPORT_ROOT" != *$'\n'* && "$EXPORT_ROOT" != *$'\r'* ]] || \
  die "EXPORT_ROOT must be one line"
[[ "$NFSD_THREADS" =~ ^[1-9][0-9]*$ ]] || \
  die "NFSD_THREADS must be a positive integer: $NFSD_THREADS"
[[ -d "$EXPORT_ROOT" ]] || die "export root directory not found: $EXPORT_ROOT"

require_command pgrep
require_command systemctl
require_command rpc.nfsd
require_command exportfs
require_command cat
require_command awk
require_command grep
require_command sleep
require_command realpath

canonical_root="$(realpath -e -- "$EXPORT_ROOT" 2>/dev/null)" || \
  die "cannot resolve export root: $EXPORT_ROOT"
[[ "$canonical_root" != "/" ]] || die "EXPORT_ROOT must not be /"
EXPORT_ROOT="$canonical_root"

wait_for_statd() {
  local attempt
  for attempt in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
    if pgrep -x rpc.statd >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
  done
  return 1
}

if ! pgrep -x rpc.statd >/dev/null 2>&1; then
  # Try each fallback until pgrep actually observes rpc.statd; do not rely on
  # a unit's exit status alone.
  for candidate in systemctl-nfs-common systemctl-rpc-statd rpc.statd \
                   /sbin/rpc.statd /usr/sbin/rpc.statd; do
    if pgrep -x rpc.statd >/dev/null 2>&1; then
      break
    fi
    case "$candidate" in
      systemctl-nfs-common)
        systemctl start nfs-common >/dev/null 2>&1 || true
        ;;
      systemctl-rpc-statd)
        systemctl start rpc-statd >/dev/null 2>&1 || true
        ;;
      rpc.statd)
        rpc.statd >/dev/null 2>&1 || true
        ;;
      /sbin/rpc.statd)
        /sbin/rpc.statd >/dev/null 2>&1 || true
        ;;
      /usr/sbin/rpc.statd)
        /usr/sbin/rpc.statd >/dev/null 2>&1 || true
        ;;
    esac
  done
fi
wait_for_statd || die "rpc.statd is not running after startup attempts"

if ! systemctl is-active --quiet nfs-kernel-server; then
  log "nfs-kernel-server is inactive; starting it (never restarting)"
  systemctl start nfs-kernel-server || die "systemctl start nfs-kernel-server failed"
fi
systemctl is-active --quiet nfs-kernel-server || \
  die "nfs-kernel-server is not active"

read_threads() {
  local value
  value="$(cat /proc/fs/nfsd/threads 2>/dev/null || true)"
  value="${value//$'\r'/}"
  value="${value//$'\n'/}"
  value="${value//[[:space:]]/}"
  printf '%s' "$value"
}

threads="$(read_threads)"
[[ -n "$threads" ]] || threads=0
[[ "$threads" =~ ^[0-9]+$ ]] || die "invalid nfsd threads value: '$threads'"

if [[ "$threads" -eq 0 ]]; then
  log "nfsd threads=0; running rpc.nfsd $NFSD_THREADS"
  rpc.nfsd "$NFSD_THREADS" || die "rpc.nfsd $NFSD_THREADS failed"
fi

threads="$(read_threads)"
[[ "$threads" =~ ^[0-9]+$ ]] || die "invalid nfsd threads value after start: '$threads'"
[[ "$threads" -gt 0 ]] || die "nfsd threads did not become > 0"

exportfs -ra || die "exportfs -ra failed"

export_output="$(exportfs -v 2>/dev/null)" || die "exportfs -v failed"
export_ok=0
in_target=0
while IFS= read -r line; do
  if [[ "$line" =~ ^[[:space:]] ]]; then
    if [[ "$in_target" -eq 1 && \
          "$line" =~ (^|[[:space:],])fsid=0([[:space:],]|$) ]]; then
      export_ok=1
    fi
    continue
  fi
  [[ -n "$line" ]] || { in_target=0; continue; }
  read -r first _ <<< "$line"
  path="${first%\"}"
  path="${path#\"}"
  canon_path="$(realpath -m -- "$path" 2>/dev/null || true)"
  if [[ -n "$canon_path" && "$canon_path" == "$EXPORT_ROOT" ]]; then
    in_target=1
    if [[ "$line" =~ (^|[[:space:],])fsid=0([[:space:],]|$) ]]; then
      export_ok=1
    fi
  else
    in_target=0
  fi
done <<< "$export_output"
[[ "$export_ok" -eq 1 ]] || \
  die "export root '$EXPORT_ROOT' with fsid=0 is not visible in exportfs -v"

if command -v ss >/dev/null 2>&1; then
  if ! ss -ltn 2>/dev/null | awk '
      {
        addr = $4
        if (addr ~ /^(0\.0\.0\.0|\[::\]|\*):2049$/) {
          found = 1
        }
      }
      END { exit(found ? 0 : 1) }
    '; then
    die "port 2049 is not listening on a wildcard address (ss -ltn)"
  fi
elif [[ -r /proc/fs/nfsd/portlist ]]; then
  if ! grep -Eq '(^|[^0-9])2049([^0-9]|$)' /proc/fs/nfsd/portlist; then
    die "port 2049 is not present in /proc/fs/nfsd/portlist"
  fi
else
  die "cannot verify port 2049: ss and /proc/fs/nfsd/portlist unavailable"
fi

log "NFS server ready: threads=$threads export=$EXPORT_ROOT"
