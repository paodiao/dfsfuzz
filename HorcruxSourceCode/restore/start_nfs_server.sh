#!/usr/bin/env bash
# Idempotent NFS server startup and export refresh.
#
# Starts rpc.statd/nfs-kernel-server only when needed, runs rpc.nfsd when
# /proc/fs/nfsd/threads is 0, refreshes exports with exportfs -ra, and
# verifies threads, port 2049, and the configured export root.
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

[[ "$(id -u)" -eq 0 ]] || die "must run as root"
[[ -n "$EXPORT_ROOT" ]] || die "EXPORT_ROOT must not be empty"
[[ "$EXPORT_ROOT" == /* ]] || die "EXPORT_ROOT must be an absolute path: $EXPORT_ROOT"
[[ "$EXPORT_ROOT" != "/" ]] || die "EXPORT_ROOT must not be /"
[[ "$EXPORT_ROOT" != *$'\n'* && "$EXPORT_ROOT" != *$'\r'* ]] || \
  die "EXPORT_ROOT must be one line"
[[ "/$EXPORT_ROOT/" != *"/../"* ]] || \
  die "EXPORT_ROOT must not contain '..': $EXPORT_ROOT"
[[ "$NFSD_THREADS" =~ ^[1-9][0-9]*$ ]] || \
  die "NFSD_THREADS must be a positive integer: $NFSD_THREADS"
[[ -d "$EXPORT_ROOT" ]] || die "export root directory not found: $EXPORT_ROOT"

require_command id
require_command pgrep
require_command systemctl
require_command rpc.nfsd
require_command exportfs
require_command cat
require_command awk
require_command sleep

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
  # Preserve the image/project fallback chain; ignore individual start errors
  # and verify the final process state below.
  systemctl start nfs-common >/dev/null 2>&1 || \
    systemctl start rpc-statd >/dev/null 2>&1 || \
    rpc.statd >/dev/null 2>&1 || \
    /sbin/rpc.statd >/dev/null 2>&1 || \
    /usr/sbin/rpc.statd >/dev/null 2>&1 || true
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

if ! exportfs -v 2>/dev/null | \
    awk -v root="$EXPORT_ROOT" '$1 == root { found = 1 } END { exit(found ? 0 : 1) }'; then
  die "export root '$EXPORT_ROOT' is not visible in exportfs -v"
fi

if command -v ss >/dev/null 2>&1; then
  if ! ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq '(:|\.)2049$'; then
    die "port 2049 is not listening (ss -ltn)"
  fi
elif [[ -r /proc/fs/nfsd/portlist ]]; then
  if ! grep -Eq '(^|[^0-9])2049([^0-9]|$)' /proc/fs/nfsd/portlist; then
    die "port 2049 is not present in /proc/fs/nfsd/portlist"
  fi
else
  die "cannot verify port 2049: ss and /proc/fs/nfsd/portlist unavailable"
fi

log "NFS server ready: threads=$threads export=$EXPORT_ROOT"
