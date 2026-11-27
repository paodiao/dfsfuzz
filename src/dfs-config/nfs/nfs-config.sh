#!/bin/bash
set -u

start_ip=$1
client_cnt=$2
mount_opts=$3

nextip() {
    IP=$1
    IP_HEX=$(printf '%.2X%.2X%.2X%.2X\n' $(echo "$IP" | sed -e 's/\./ /g'))
    NEXT_IP_HEX=$(printf %.8X $(echo $((0x$IP_HEX + 1))))
    NEXT_IP=$(printf '%d.%d.%d.%d\n' $(echo "$NEXT_IP_HEX" | sed -r 's/(..)/0x\1 /g'))
    echo "$NEXT_IP"
}

ensure_statd() {
    if ! pgrep -x rpc.statd >/dev/null 2>&1; then
        systemctl start nfs-common 2>/dev/null || \
        systemctl start rpc-statd 2>/dev/null || \
        rpc.statd 2>/dev/null || \
        /sbin/rpc.statd 2>/dev/null || \
        /usr/sbin/rpc.statd 2>/dev/null || exit 1
    fi
}

# Server: idempotent start, never `systemctl restart`.  A restart of nfsd on
# 5.15 can hit svc_destroy's BUG_ON and panic the server VM.
ensure_statd
if ! systemctl is-active --quiet nfs-kernel-server; then
    systemctl start nfs-kernel-server || exit 1
fi
if [ "$(cat /proc/fs/nfsd/threads 2>/dev/null || echo 0)" = "0" ]; then
    rpc.nfsd 8 || exit 1
fi

# Keep the image's existing export line/options; only add one if it is missing.
if ! grep -q '^/root/nfs-server[[:space:]]' /etc/exports 2>/dev/null; then
    echo '/root/nfs-server *(async,rw,fsid=0,no_root_squash)' >> /etc/exports
fi
exportfs -ra || exit 1

# Clients: nfs-remount.sh owns statd + umount + mkdir + mount.
cur_ip=$(nextip "$start_ip")
i=0
rc=0
while [ "$i" -lt "$client_cnt" ]; do
    timeout 60s sshpass -p 123456 ssh -o StrictHostKeyChecking=no \
        "root@$cur_ip" \
        "bash /root/nfs-remount.sh '$start_ip' '$client_cnt' '$mount_opts' $i" || rc=1
    cur_ip=$(nextip "$cur_ip")
    i=$((i + 1))
done
[ "$rc" -eq 0 ] || exit 1
