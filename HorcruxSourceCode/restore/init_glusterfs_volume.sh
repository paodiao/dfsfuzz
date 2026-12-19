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

valid_nonloopback_ipv4() {
  local ip="$1"
  local -a octets
  local octet
  [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  IFS='.' read -r -a octets <<< "$ip"
  [[ "${#octets[@]}" -eq 4 ]] || return 1
  for octet in "${octets[@]}"; do
    [[ "$octet" =~ ^[0-9]+$ ]] || return 1
    ((10#$octet >= 0 && 10#$octet <= 255)) || return 1
  done
  local first=$((10#${octets[0]}))
  local second=$((10#${octets[1]}))
  [[ "$first" -ne 0 && "$first" -ne 127 ]] || return 1
  [[ "$first" -lt 224 ]] || return 1
  if [[ "$first" -eq 169 && "$second" -eq 254 ]]; then
    return 1
  fi
  return 0
}

require_command id
[[ "$(id -u)" -eq 0 ]] || die "must run as root"
[[ -n "$VOLUME" ]] || die "VOLUME must not be empty"
[[ "$VOLUME" != -* ]] || die "VOLUME must not start with '-': $VOLUME"
[[ "$VOLUME" != *"/"* ]] || die "VOLUME must not contain '/': $VOLUME"
[[ "$VOLUME" != *[[:space:]]* ]] || die "VOLUME must not contain whitespace: $VOLUME"
[[ "$VOLUME" != *"<FILL_"* ]] || die "VOLUME still contains a placeholder"
[[ -n "$BRICK_ROOT" ]] || die "BRICK_ROOT must not be empty"
[[ "$BRICK_ROOT" == /* ]] || die "BRICK_ROOT must be absolute: $BRICK_ROOT"
[[ "$BRICK_ROOT" != *$'\n'* && "$BRICK_ROOT" != *$'\r'* ]] || \
  die "BRICK_ROOT must be one line"
[[ "$BRICK_ROOT" != *[[:space:]]* ]] || \
  die "BRICK_ROOT must not contain whitespace: $BRICK_ROOT"
while [[ "$BRICK_ROOT" == */ && "$BRICK_ROOT" != "/" ]]; do
  BRICK_ROOT="${BRICK_ROOT%/}"
done
[[ "$BRICK_ROOT" != "/" ]] || die "BRICK_ROOT must not be /"
[[ "/$BRICK_ROOT/" != *"/../"* && "/$BRICK_ROOT/" != *"/./"* ]] || \
  die "BRICK_ROOT must not contain '.' or '..' components: $BRICK_ROOT"
[[ "$BRICK_ROOT" != *"<FILL_"* ]] || die "BRICK_ROOT still contains a placeholder"

require_command systemctl
require_command gluster
require_command mkdir
require_command grep
require_command awk
require_command python3
require_command sleep

if [[ -z "$BRICK_HOST" ]]; then
  require_command hostname
  host_output="$(hostname -I 2>/dev/null || true)"
  for candidate in $host_output; do
    if valid_nonloopback_ipv4 "$candidate"; then
      BRICK_HOST="$candidate"
      break
    fi
  done
  [[ -n "$BRICK_HOST" ]] || \
    die "cannot determine a non-loopback IPv4 BRICK_HOST; set BRICK_HOST explicitly"
else
  [[ "$BRICK_HOST" != *$'\n'* && "$BRICK_HOST" != *$'\r'* && \
     "$BRICK_HOST" != *[[:space:]]* ]] || die "invalid BRICK_HOST: '$BRICK_HOST'"
  [[ "$BRICK_HOST" != *":"* ]] || \
    die "BRICK_HOST must be IPv4 or hostname (IPv6 is not supported in host:path): $BRICK_HOST"
  if [[ "$BRICK_HOST" =~ ^[0-9.]+$ ]]; then
    valid_nonloopback_ipv4 "$BRICK_HOST" || \
      die "BRICK_HOST must be a usable non-loopback IPv4 address: $BRICK_HOST"
  else
    [[ "$BRICK_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || \
      die "invalid BRICK_HOST: '$BRICK_HOST'"
    case "$BRICK_HOST" in
      localhost|localhost.localdomain)
        die "BRICK_HOST must not be loopback: $BRICK_HOST"
        ;;
    esac
  fi
fi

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
    log "cannot query volume info for '$VOLUME': $output"
    return 1
  fi
  printf '%s' "$output"
}

validate_volume_info() {
  local info="$1"
  local line value expected
  local -a brick_lines=()
  local -A actual_bricks=()
  if ! printf '%s\n' "$info" | \
      grep -Eq '^Type:[[:space:]]*Replicate[[:space:]]*$'; then
    die "volume '$VOLUME' is not Type: Replicate"
  fi
  if ! printf '%s\n' "$info" | \
      grep -Eq '^Number of Bricks:[[:space:]]*1[[:space:]]*x[[:space:]]*3([[:space:]]*=[[:space:]]*3)?[[:space:]]*$'; then
    die "volume '$VOLUME' is not a 1 x 3 replica (arbiter/other layouts rejected)"
  fi
  mapfile -t brick_lines < <(
    printf '%s\n' "$info" | grep -E '^Brick[0-9]+:[[:space:]]' || true
  )
  if [[ "${#brick_lines[@]}" -ne 3 ]]; then
    die "volume '$VOLUME' has ${#brick_lines[@]} bricks; expected 3"
  fi
  for line in "${brick_lines[@]}"; do
    value="${line#*:}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%%[[:space:]]*}"
    [[ -n "$value" ]] || die "volume '$VOLUME' has an empty brick entry"
    actual_bricks["$value"]=1
  done
  if [[ "${#actual_bricks[@]}" -ne 3 ]]; then
    die "volume '$VOLUME' has duplicate/ambiguous brick entries"
  fi
  for expected in "$PEER1" "$PEER2" "$PEER3"; do
    if [[ -z "${actual_bricks[$expected]:-}" ]]; then
      die "volume '$VOLUME' brick '$expected' not found in volume info"
    fi
  done
}

volume_status_from_info() {
  printf '%s\n' "$1" | \
    awk -F': *' '$1 == "Status" { value=$2; gsub(/^[[:space:]]+|[[:space:]]+$/, "", value); print value; exit }'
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
  if ! existing_info="$(query_volume_info)"; then
    die "cannot query existing volume '$VOLUME'"
  fi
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

if ! info="$(query_volume_info)"; then
  die "cannot query volume info for '$VOLUME' after initialization"
fi
validate_volume_info "$info"
status="$(volume_status_from_info "$info")"
if [[ "$status" != "Started" ]]; then
  die "volume '$VOLUME' is not Started after initialization (status='${status:-<missing>}')"
fi

# Use XML status so long brick paths wrapped by the text CLI cannot hide the
# Online/status fields.  Every expected brick must have XML status == 1.
bricks_online() {
  local status_xml
  status_xml="$(gluster --xml volume status "$VOLUME" 2>/dev/null)" || return 1
  GLUSTER_STATUS_XML="$status_xml" python3 - "$PEER1" "$PEER2" "$PEER3" <<'PY'
import os
import sys
import xml.etree.ElementTree as ET

expected = set(sys.argv[1:4])
data = os.environ.get("GLUSTER_STATUS_XML", "")


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


try:
    root = ET.fromstring(data)
except ET.ParseError as exc:
    print("invalid gluster XML status: %s" % exc, file=sys.stderr)
    sys.exit(2)

for elem in root.iter():
    if local_name(elem.tag) == "opRet":
        value = (elem.text or "").strip()
        if value not in ("", "0"):
            print("gluster volume status opRet=%s" % value, file=sys.stderr)
            sys.exit(2)

bricks = {}
for elem in root.iter():
    if local_name(elem.tag) != "node":
        continue
    fields = {}
    for child in elem:
        fields[local_name(child.tag)] = (child.text or "").strip()
    if "hostname" in fields and "path" in fields and "status" in fields:
        bricks["%s:%s" % (fields["hostname"], fields["path"])] = fields["status"]

online = {peer for peer, status in bricks.items() if status == "1"}
if online != expected:
    missing = sorted(expected - online)
    unhealthy = sorted(
        peer for peer in expected if peer in bricks and bricks[peer] != "1"
    )
    extra = sorted(online - expected)
    print("expected bricks online=%s missing=%s unhealthy=%s extra_online=%s" %
          (sorted(expected), missing, unhealthy, extra), file=sys.stderr)
    sys.exit(1)
sys.exit(0)
PY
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
