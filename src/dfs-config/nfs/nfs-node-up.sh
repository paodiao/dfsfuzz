#!/bin/bash
set -u

start_ip=$1
client_cnt=$2
mount_opts=$3
cur_idx=$4

ensure_statd() {
    if ! pgrep -x rpc.statd >/dev/null 2>&1; then
        systemctl start nfs-common 2>/dev/null || \
        systemctl start rpc-statd 2>/dev/null || \
        rpc.statd 2>/dev/null || \
        /sbin/rpc.statd 2>/dev/null || \
        /usr/sbin/rpc.statd 2>/dev/null || exit 1
    fi
}

# Node start / crash recovery only.  Per-round client remounts live in
# nfs-remount.sh and are driven by the executor's post_restore hook.
if [ "$cur_idx" -lt 1 ]; then
    ensure_statd
    if ! systemctl is-active --quiet nfs-kernel-server; then
        systemctl start nfs-kernel-server || exit 1
    fi
    if [ "$(cat /proc/fs/nfsd/threads 2>/dev/null || echo 0)" = "0" ]; then
        rpc.nfsd 8 || exit 1
    fi
    exportfs -ra || exit 1
else
    exec bash /root/nfs-remount.sh "$start_ip" "$client_cnt" "$mount_opts" "$cur_idx"
fi
