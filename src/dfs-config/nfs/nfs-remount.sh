#!/bin/bash
set -u

start_ip=$1
client_cnt=$2      # unused; kept for dfs_setup_params compatibility
mount_opts=$3
cur_idx=$4         # unused; kept for signature compatibility

ensure_statd() {
    if ! pgrep -x rpc.statd >/dev/null 2>&1; then
        systemctl start nfs-common 2>/dev/null || \
        systemctl start rpc-statd 2>/dev/null || \
        rpc.statd 2>/dev/null || \
        /sbin/rpc.statd 2>/dev/null || \
        /usr/sbin/rpc.statd 2>/dev/null || exit 1
    fi
}

opts="vers=4.2,timeo=1,retrans=1,soft"
if [ -n "$mount_opts" ]; then
    opts="$opts,$mount_opts"
fi

ensure_statd
cd /root || exit 1

if grep -q ' /root/nfs-client ' /proc/mounts; then
    # Mounted: EBUSY/hang must be fatal.  Silently continuing would stack a
    # second NFS mount over the old one and leave the old superblock alive.
    timeout 30s umount -f /root/nfs-client || exit 1
fi
mkdir -p /root/nfs-client
timeout 30s mount -t nfs -o "$opts" "$start_ip":/ /root/nfs-client || exit 1
