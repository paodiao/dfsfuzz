#!/usr/bin/env bash
# OrangeFS multi-VM cluster setup for EIFuzz / Monarch.
# Usage: orangefs-config.sh <start_ip> <srv_cnt> <client_cnt> [mode]
set -euo pipefail

start_ip="$1"
srv_cnt="$2"
client_cnt="$3"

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

env_cmd='export ASAN_OPTIONS="detect_leaks=0:verify_asan_link_order=0:log_path=/root/daemon-log"'
export ASAN_OPTIONS="detect_leaks=0:verify_asan_link_order=0:log_path=/root/daemon-log"

BASELINE_SRC="/home/baseline/orangefs"
STORAGE_SNAP="/var/lib/orangefs-storage-baseline"
if [ ! -d "$BASELINE_SRC" ]; then
  echo "orangefs baseline directory missing: $BASELINE_SRC" >&2
  exit 1
fi

# Build comma-separated server IP list and array.
srv_ips="$start_ip"
srv_ip="$start_ip"
srv_list=("$start_ip")
i=0
while [ "$i" -lt $((srv_cnt - 1)) ]; do
  srv_ip=$(nextip "$srv_ip")
  srv_ips="${srv_ips},${srv_ip}"
  srv_list+=("$srv_ip")
  i=$((i + 1))
done

# Configure and start servers (nodes 0..srv_cnt-1).
srv_prep="pkill -x pvfs2-server 2>/dev/null || true; for _w in \$(seq 1 50); do pgrep -x pvfs2-server >/dev/null 2>&1 || break; sleep 0.2; done; pkill -9 -x pvfs2-server 2>/dev/null || true; rm -rf /opt/orangefs/storage/data /opt/orangefs/storage/meta ${STORAGE_SNAP} ${STORAGE_SNAP}.tmp.*; mkdir -p /opt/orangefs/storage/data /opt/orangefs/storage/meta"

cur_ip="$start_ip"
i=0
while [ "$i" -lt "$srv_cnt" ]; do
  srv_cmd1="/opt/orangefs/sbin/pvfs2-server -f -a $cur_ip /opt/orangefs/etc/orangefs-server.conf </dev/null >>/var/log/orangefs-start.log 2>&1"
  srv_cmd2="{ ulimit -n 65536 2>/dev/null || true; /opt/orangefs/sbin/pvfs2-server -a $cur_ip /opt/orangefs/etc/orangefs-server.conf </dev/null >>/var/log/orangefs-start.log 2>&1; }"
  if [ "$i" -eq 0 ]; then
    mkdir -p /opt/orangefs/etc
    rm -f /opt/orangefs/etc/orangefs-server.conf
    /opt/orangefs/bin/pvfs2-genconfig --quiet --protocol tcp \
      --ioservers "$srv_ips" --metaservers "$srv_ips" \
      /opt/orangefs/etc/orangefs-server.conf
    bash -c "$srv_prep"
    bash -c "$srv_cmd1 && $srv_cmd2"
  else
    sshpass -p "123456" ssh -n -o StrictHostKeyChecking=no "root@${cur_ip}" \
      "mkdir -p /opt/orangefs/etc"
    sshpass -p "123456" scp -o StrictHostKeyChecking=no \
      /opt/orangefs/etc/orangefs-server.conf \
      "root@${cur_ip}:/opt/orangefs/etc/orangefs-server.conf"
    sshpass -p "123456" ssh -n -o StrictHostKeyChecking=no "root@${cur_ip}" \
      "$env_cmd; $srv_prep; $srv_cmd1 && $srv_cmd2 && sync"
  fi
  cur_ip=$(nextip "$cur_ip")
  i=$((i + 1))
done

# Verify all pvfs2-server ports are listening before seeding.
for ip in "${srv_list[@]}"; do
  if ! wait_tcp "$ip" 3334 75; then
    echo "orangefs server ${ip}:3334 did not become ready" >&2
    exit 1
  fi
done

# Seed /eifuzz_root once via a temporary local mount on node 0, then cleanly
# stop all servers and snapshot each server's Trove storage locally so every
# fuzzing round restores in ~2-4s via local sparse cp instead of slow
# client-side FUSE deletes/copies.
seed_mnt="/mnt/ofs_seed"
seed_active=0
cleanup_seed() {
  if [ "$seed_active" -eq 1 ]; then
    timeout 5s umount "$seed_mnt" 2>/dev/null \
      || timeout 5s umount -f "$seed_mnt" 2>/dev/null \
      || umount -l "$seed_mnt" 2>/dev/null || true
    pkill -x pvfs2fuse 2>/dev/null || true
    for _w in $(seq 1 25); do
      pgrep -x pvfs2fuse >/dev/null 2>&1 || break
      sleep 0.2
    done
    pkill -9 -x pvfs2fuse 2>/dev/null || true
    for _w in $(seq 1 10); do
      pgrep -x pvfs2fuse >/dev/null 2>&1 || break
      sleep 0.1
    done
    umount -l "$seed_mnt" 2>/dev/null || true
    rmdir "$seed_mnt" 2>/dev/null || true
  fi
}
trap cleanup_seed EXIT

timeout 5s umount "$seed_mnt" 2>/dev/null \
  || timeout 5s umount -f "$seed_mnt" 2>/dev/null \
  || umount -l "$seed_mnt" 2>/dev/null || true
pkill -x pvfs2fuse 2>/dev/null || true
for _w in $(seq 1 25); do
  pgrep -x pvfs2fuse >/dev/null 2>&1 || break
  sleep 0.2
done
pkill -9 -x pvfs2fuse 2>/dev/null || true
for _w in $(seq 1 10); do
  pgrep -x pvfs2fuse >/dev/null 2>&1 || break
  sleep 0.1
done
umount -l "$seed_mnt" 2>/dev/null || true
mkdir -p "$seed_mnt"
seed_active=1
# One-time single-client seed: -o fs_spec=... keeps ncache enabled to speed up
# initial population. Fuzzing clients below mount via PVFS2TAB_FILE (0ms cache).
/opt/orangefs/bin/pvfs2fuse "$seed_mnt" \
  -o "fs_spec=tcp://${start_ip}:3334/orangefs" \
  </dev/null >>/var/log/orangefs-start.log 2>&1
ok=0
for _w in $(seq 1 75); do
  if mountpoint -q "$seed_mnt" && timeout 5s stat "$seed_mnt" >/dev/null 2>&1; then
    ok=1
    break
  fi
  sleep 0.2
done
if [ "$ok" -ne 1 ]; then
  echo "orangefs seed mount failed at $seed_mnt" >&2
  exit 1
fi
mkdir -p "${seed_mnt}/eifuzz_root"
timeout 120s rsync -a --numeric-ids --delete --one-file-system \
  "${BASELINE_SRC}/" "${seed_mnt}/eifuzz_root/"
sync
timeout 10s umount "$seed_mnt" || timeout 10s umount -f "$seed_mnt"
ok=0
for _w in $(seq 1 50); do
  if ! pgrep -x pvfs2fuse >/dev/null 2>&1 && ! mountpoint -q "$seed_mnt"; then
    ok=1
    break
  fi
  sleep 0.2
done
if [ "$ok" -ne 1 ]; then
  echo "orangefs seed pvfs2fuse did not exit cleanly" >&2
  exit 1
fi
rmdir "$seed_mnt" 2>/dev/null || true
seed_active=0

# Cleanly stop all servers via SIGTERM (no SIGKILL fallback!) so LMDB/BDB
# flushes and closes before snapshotting /opt/orangefs/storage/ with
# --sparse=always (LMDB data.mdb files are 512 MiB sparse files).
snap_cmd="pkill -x pvfs2-server 2>/dev/null || true; ok=0; for _w in \$(seq 1 75); do if ! pgrep -x pvfs2-server >/dev/null 2>&1; then ok=1; break; fi; sleep 0.2; done; if [ \"\$ok\" -ne 1 ]; then echo 'pvfs2-server did not exit cleanly before snapshot' >&2; exit 1; fi; sync && tmp_snap=\"${STORAGE_SNAP}.tmp.\$\$\" && rm -rf \"\$tmp_snap\" && mkdir -p \"\$tmp_snap\" && cp -a --sparse=always /opt/orangefs/storage/. \"\$tmp_snap/\" && test -d \"\$tmp_snap/meta\" && test -d \"\$tmp_snap/data\" && sync && rm -rf ${STORAGE_SNAP} && mv \"\$tmp_snap\" ${STORAGE_SNAP} && sync"

pids=""
i=0
for ip in "${srv_list[@]}"; do
  if [ "$i" -eq 0 ]; then
    bash -c "$snap_cmd" &
  else
    sshpass -p "123456" ssh -n -o StrictHostKeyChecking=no "root@${ip}" \
      "$snap_cmd" &
  fi
  pids="$pids $!"
  i=$((i + 1))
done
snap_fail=0
for pid in $pids; do
  if ! wait "$pid"; then
    snap_fail=1
  fi
done
if [ "$snap_fail" -ne 0 ]; then
  echo "orangefs server storage snapshot failed" >&2
  exit 1
fi

# Restart all servers from the freshly snapshotted storage (no -f format).
pids=""
i=0
for ip in "${srv_list[@]}"; do
  start_cmd="$env_cmd; ulimit -n 65536 2>/dev/null || true; /opt/orangefs/sbin/pvfs2-server -a ${ip} /opt/orangefs/etc/orangefs-server.conf </dev/null >>/var/log/orangefs-start.log 2>&1"
  if [ "$i" -eq 0 ]; then
    bash -c "$start_cmd" &
  else
    sshpass -p "123456" ssh -n -o StrictHostKeyChecking=no "root@${ip}" \
      "$start_cmd" &
  fi
  pids="$pids $!"
  i=$((i + 1))
done
start_fail=0
for pid in $pids; do
  if ! wait "$pid"; then
    start_fail=1
  fi
done
if [ "$start_fail" -ne 0 ]; then
  echo "orangefs server restart after snapshot failed" >&2
  exit 1
fi

for ip in "${srv_list[@]}"; do
  if ! wait_tcp "$ip" 3334 75; then
    echo "orangefs server ${ip}:3334 did not become ready after snapshot" >&2
    exit 1
  fi
done

# Mount pvfs2fuse clients (nodes srv_cnt..srv_cnt+client_cnt-1).
# Use PVFS2TAB_FILE (without -o fs_spec=...) so pvfs2fuse takes its
# fs_spec == NULL branch and sets ACACHE/NCACHE timeouts to 0 (avoiding
# 60s stale client cache entries across VMs).
i=0
pids=""
while [ "$i" -lt "$client_cnt" ]; do
  clt_cmd="timeout 5s umount /root/orangefs-client 2>/dev/null || timeout 5s umount -f /root/orangefs-client 2>/dev/null || umount -l /root/orangefs-client 2>/dev/null || true; pkill -x pvfs2fuse 2>/dev/null || true; for _w in \$(seq 1 25); do pgrep -x pvfs2fuse >/dev/null 2>&1 || break; sleep 0.2; done; pkill -9 -x pvfs2fuse 2>/dev/null || true; umount -l /root/orangefs-client 2>/dev/null || true; mkdir -p /opt/orangefs/etc /root/orangefs-client && printf 'tcp://%s:3334/orangefs /root/orangefs-client pvfs2 defaults,noauto 0 0\n' '${start_ip}' > /opt/orangefs/etc/pvfs2tab && PVFS2TAB_FILE=/opt/orangefs/etc/pvfs2tab /opt/orangefs/bin/pvfs2fuse /root/orangefs-client -o entry_timeout=0,negative_timeout=0,attr_timeout=0 </dev/null >>/var/log/orangefs-start.log 2>&1 && { ok=0; for _w in \$(seq 1 75); do if mountpoint -q /root/orangefs-client && timeout 5s test -d /root/orangefs-client/eifuzz_root; then ok=1; break; fi; sleep 0.2; done; [ \"\$ok\" -eq 1 ] && sync; }"
  sshpass -p "123456" ssh -n -o StrictHostKeyChecking=no "root@${cur_ip}" \
    "$env_cmd; $clt_cmd" &
  pids="$pids $!"
  cur_ip=$(nextip "$cur_ip")
  i=$((i + 1))
done

clt_fail=0
for pid in $pids; do
  if ! wait "$pid"; then
    clt_fail=1
  fi
done
if [ "$clt_fail" -ne 0 ]; then
  echo "orangefs client mount failed" >&2
  exit 1
fi

sync
echo "orangefs mount finished"
