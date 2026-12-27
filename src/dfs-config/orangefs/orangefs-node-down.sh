#!/usr/bin/env bash
# Stop local OrangeFS server or client processes cleanly (without unmounting
# /root/orangefs-client so client crash semantics stay ENOTCONN rather than
# falling through to rootfs).
pkill -x pvfs2-server 2>/dev/null || true
pkill -x pvfs2fuse 2>/dev/null || true
for _w in $(seq 1 25); do
  if ! pgrep -x pvfs2-server >/dev/null 2>&1 && ! pgrep -x pvfs2fuse >/dev/null 2>&1; then
    exit 0
  fi
  sleep 0.2
done
pkill -9 -x pvfs2-server 2>/dev/null || true
pkill -9 -x pvfs2fuse 2>/dev/null || true
