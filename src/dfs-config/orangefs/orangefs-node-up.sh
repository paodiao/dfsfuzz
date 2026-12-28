#!/usr/bin/env bash
# OrangeFS node recovery helper for EIFuzz / Monarch.
# Usage: orangefs-node-up.sh <start_ip> <srv_cnt> <clt_cnt> <cur_idx>
set -euo pipefail

start_ip="$1"
srv_cnt="$2"
clt_cnt="$3"
cur_idx="$4"

nextip() {
  local a b c d n
  IFS=. read -r a b c d <<< "$1"
  n=$(( (a << 24) | (b << 16) | (c << 8) | d ))
  n=$(( n + 1 ))
  printf '%d.%d.%d.%d\n' \
    $(( (n >> 24) & 255 )) \
    $(( (n >> 16) & 255 )) \
    $(( (n >> 8) & 255 )) \
    $(( n & 255 ))
}

wait_tcp() {
  local ip="$1"
  local port="$2"
  local tries="${3:-75}"
  local k=0
  while [ "$k" -lt "$tries" ]; do
    if (: > "/dev/tcp/${ip}/${port}") >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
    k=$((k + 1))
  done
  return 1
}

stop_proc() {
  local name="$1"
  pkill -x "$name" 2>/dev/null || true
  for _w in $(seq 1 25); do
    pgrep -x "$name" >/dev/null 2>&1 || return 0
    sleep 0.2
  done
  pkill -9 -x "$name" 2>/dev/null || true
  for _w in $(seq 1 10); do
    pgrep -x "$name" >/dev/null 2>&1 || return 0
    sleep 0.1
  done
}

export ASAN_OPTIONS="detect_leaks=0:verify_asan_link_order=0:log_path=/root/daemon-log"

srv_range="$srv_cnt"
clt_range=$((srv_range + clt_cnt))

if [ "$cur_idx" -lt "$srv_range" ]; then
  node_ip="$start_ip"
  step=0
  while [ "$step" -lt "$cur_idx" ]; do
    node_ip=$(nextip "$node_ip")
    step=$((step + 1))
  done
  stop_proc pvfs2-server
  ulimit -n 65536 2>/dev/null || true
  /opt/orangefs/sbin/pvfs2-server -a "$node_ip" /opt/orangefs/etc/orangefs-server.conf </dev/null >>/var/log/orangefs-start.log 2>&1
  if ! wait_tcp "$node_ip" 3334 75; then
    echo "orangefs server ${node_ip}:3334 did not become ready" >&2
    exit 1
  fi
elif [ "$cur_idx" -lt "$clt_range" ]; then
  # Unmount any dead/stale ENOTCONN FUSE mount and stop leftover pvfs2fuse
  # BEFORE mkdir -p (mkdir -p stats existing paths and fails on ENOTCONN).
  timeout 5s umount /root/orangefs-client 2>/dev/null \
    || timeout 5s umount -f /root/orangefs-client 2>/dev/null \
    || umount -l /root/orangefs-client 2>/dev/null || true
  stop_proc pvfs2fuse
  umount -l /root/orangefs-client 2>/dev/null || true
  mkdir -p /opt/orangefs/etc /root/orangefs-client
  # Pick the first reachable server in 0..srv_cnt-1 so recovery still works
  # when server 0 is down, falling back to start_ip.
  cfg_ip="$start_ip"
  cand="$start_ip"
  step=0
  while [ "$step" -lt "$srv_cnt" ]; do
    if (: > "/dev/tcp/${cand}/3334") >/dev/null 2>&1; then
      cfg_ip="$cand"
      break
    fi
    cand=$(nextip "$cand")
    step=$((step + 1))
  done
  # Mount via PVFS2TAB_FILE (without -o fs_spec=...) so pvfs2fuse disables
  # its 60s default acache/ncache timeouts.
  printf 'tcp://%s:3334/orangefs /root/orangefs-client pvfs2 defaults,noauto 0 0\n' "${cfg_ip}" \
    > /opt/orangefs/etc/pvfs2tab
  PVFS2TAB_FILE=/opt/orangefs/etc/pvfs2tab /opt/orangefs/bin/pvfs2fuse /root/orangefs-client \
    -o "entry_timeout=0,negative_timeout=0,attr_timeout=0" \
    </dev/null >>/var/log/orangefs-start.log 2>&1
  ok=0
  for _w in $(seq 1 75); do
    if mountpoint -q /root/orangefs-client && stat /root/orangefs-client >/dev/null 2>&1; then
      ok=1
      break
    fi
    sleep 0.2
  done
  if [ "$ok" -ne 1 ]; then
    echo "orangefs client mount failed at /root/orangefs-client" >&2
    exit 1
  fi
else
  echo "invalid orangefs cur_idx=$cur_idx (srv=$srv_cnt clt=$clt_cnt)" >&2
  exit 1
fi
