#!/usr/bin/env bash
# Idempotent GlusterFS volume initialization for the single-host setup.
#
# Ensures glusterd is running, creates horcrux-test-volume as a local
# replica-3 volume when it does not exist, or validates the existing volume
# and starts it when stopped.  It never deletes/recreates a volume, clears
# bricks, rewrites volume options, or starts the ucov broker/FUSE clients;
# GlusterFS campaign recovery must still use `setup_glusterfs.py --rebootstrap`.
set -euo pipefail

VOLUME="${VOLUME:-horcrux-test-volume}"
BRICK_ROOT="${BRICK_ROOT:-/root/horcrux-bricks}"
BRICK_HOST="${BRICK_HOST:-}"

log() {
  printf '[init_glusterfs_volume] %s\n' "$*" >&2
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
[[ -n "$VOLUME" ]] || die "VOLUME must not be empty"
[[ "$VOLUME" != *$'\n'* && "$VOLUME" != *$'\r'* && "$VOLUME" != *[[:space:]]* ]] || \
  die "VOLUME must not contain whitespace: $VOLUME"
[[ -n "$BRICK_ROOT" ]] || die "BRICK_ROOT must not be empty"
[[ "$BRICK_ROOT" == /* ]] || die "BRICK_ROOT must be absolute: $BRICK_ROOT"
[[ "$BRICK_ROOT" != "/" ]] || die "BRICK_ROOT must not be /"
[[ "$BRICK_ROOT" != *$'\n'* && "$BRICK_ROOT" != *$'\r'* ]] || \
  die "BRICK_ROOT must be one line"
[[ "/$BRICK_ROOT/" != *"/../"* ]] || \
  die "BRICK_ROOT must not contain '..': $BRICK_ROOT"
BRICK_ROOT="${BRICK_ROOT%/}"

require_command id
require_command systemctl
require_command gluster
require_command mkdir
require_command grep
require_command awk
require_command sleep

if [[ -z "$BRICK_HOST" ]]; then
  require_command hostname
  BRICK_HOST="$(hostname -I 2>/dev/null | awk '{print $1}')"
fi
[[ -n "$BRICK_HOST" ]] || die "cannot determine BRICK_HOST; set BRICK_HOST explicitly"
[[ "$BRICK_HOST" != *$'\n'* && "$BRICK_HOST" != *$'\r'* && \
   "$BRICK_HOST" != *[[:space:]]* ]] || die "invalid BRICK_HOST: '$BRICK_HOST'"
case "$BRICK_HOST" in
  127.*|localhost|::1|"[::1]")
    die "BRICK_HOST must not be loopback: $BRICK_HOST"
    ;;
esac

BRICK1="$BRICK_ROOT/gfs1"
BRICK2="$BRICK_ROOT/gfs2"
BRICK3="$BRICK_ROOT/gfs3"
PEER1="$BRICK_HOST:$BRICK1"
PEER2="$BRICK_HOST:$BRICK2"
PEER3="$BRICK_HOST:$BRICK3"

if ! systemctl is-active --quiet glusterd; then
  log "glusterd is inactive; starting glusterd"
  systemctl start glusterd || die "systemctl start glusterd failed"
fi
systemctl is-active --quiet glusterd || die "glusterd is not active"

# Wait until glusterd accepts commands.  A missing volume is still a
# successful `volume list`; command failure means glusterd is not ready.
list_volumes() {
  local attempt output
  for ((attempt = 1; attempt <= 30; attempt++)); do
    if output="$(gluster volume list 2>/dev/null)"; then
      printf '%s' "$output"
      return 0
    fi
    sleep 1
  done
  return 1
}

volume_list="$(list_volumes)" || die "glusterd did not become ready for volume queries"
volume_exists=0
if printf '%s\n' "$volume_list" | \
    awk -v volume="$VOLUME" '$0 == volume { found = 1 } END { exit(found ? 0 : 1) }'; then
  volume_exists=1
fi

query_volume_info() {
  local output
  if ! output="$(gluster volume info "$VOLUME" 2>&1)"; then
    die "cannot query volume info for '$VOLUME': $output"
  fi
  printf '%s' "$output"
}

validate_volume_info() {
  local info="$1"
  local brick_count
  if ! printf '%s\n' "$info" | \
      grep -Eq '^Type:[[:space:]]*Replicate[[:space:]]*$'; then
    die "volume '$VOLUME' is not Type: Replicate"
  fi
  brick_count="$(printf '%s\n' "$info" | \
    grep -Ec '^Brick[0-9]+:[[:space:]]')" || true
  brick_count="${brick_count:-0}"
  if [[ "$brick_count" -ne 3 ]]; then
    die "volume '$VOLUME' has $brick_count bricks; expected 3"
  fi
}

volume_status_from_info() {
  printf '%s\n' "$1" | \
    awk -F': *' '$1 == "Status" { print $2; exit }'
}

if [[ "$volume_exists" -eq 0 ]]; then
  log "creating GlusterFS volume '$VOLUME' (replica 3)"
  mkdir -p "$BRICK1" "$BRICK2" "$BRICK3" || die "cannot create brick directories"
  if ! gluster volume create "$VOLUME" replica 3 \
      "$PEER1" "$PEER2" "$PEER3" force; then
    die "gluster volume create failed for '$VOLUME'"
  fi
  if ! gluster volume start "$VOLUME"; then
    die "gluster volume start failed for '$VOLUME'"
  fi
else
  log "volume '$VOLUME' already exists; validating without recreating"
  existing_info="$(query_volume_info)"
  validate_volume_info "$existing_info"
  existing_status="$(volume_status_from_info "$existing_info")"
  case "$existing_status" in
    Started)
      :
      ;;
    Stopped|Created)
      log "volume '$VOLUME' status is '${existing_status}'; starting it"
      if ! gluster volume start "$VOLUME"; then
        die "gluster volume start failed for '$VOLUME'"
      fi
      ;;
    *)
      die "volume '$VOLUME' has unexpected status: '${existing_status:-<missing>}'"
      ;;
  esac
fi

info="$(query_volume_info)"
validate_volume_info "$info"
status="$(volume_status_from_info "$info")"
if [[ "$status" != "Started" ]]; then
  die "volume '$VOLUME' is not Started after initialization (status='${status:-<missing>}')"
fi

# Wait for all three bricks to report Online Y in `volume status`.
bricks_online() {
  local status_out line brick_count=0
  if ! status_out="$(gluster volume status "$VOLUME" 2>/dev/null)"; then
    return 1
  fi
  while IFS= read -r line; do
    [[ "$line" =~ ^Brick[[:space:]] ]] || continue
    brick_count=$((brick_count + 1))
    if [[ ! " $line " =~ [[:space:]]Y[[:space:]] ]]; then
      return 1
    fi
  done <<< "$status_out"
  [[ "$brick_count" -eq 3 ]]
}

online=0
for ((attempt = 1; attempt <= 30; attempt++)); do
  if bricks_online; then
    online=1
    break
  fi
  sleep 1
done
[[ "$online" -eq 1 ]] || die "volume '$VOLUME' does not have 3 online bricks"

status_out="$(gluster volume status "$VOLUME" 2>&1)" || \
  die "cannot query volume status for '$VOLUME': $status_out"

log "GlusterFS volume ready: $VOLUME (Replicate, 3 bricks online)"
printf '%s\n%s\n' "$info" "$status_out"
