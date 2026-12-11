MOUNT_POINT="/mnt/hmdfs/100/non_account"

echo "Simulating HMDFS node crash..."

# 1. Kill agent
echo "Killing hmdfs_agent processes..."
pkill -f hmdfs_agent 2>/dev/null || true

# Give the agent time to process SIGTERM and send CMD_OFF_LINE before the
# mount/sbi is detached. Heuristic only; multi-peer cleanup may take longer.
for _ in $(seq 1 10); do
    pgrep -f hmdfs_agent >/dev/null 2>&1 || break
    sleep 1
done

if pgrep -f hmdfs_agent >/dev/null 2>&1; then
    echo "hmdfs_agent did not exit; sending SIGKILL"
    pkill -9 -f hmdfs_agent 2>/dev/null || true
    sleep 1
fi

# 2. umount hmdfs
echo "Unmounting hmdfs..."
umount -l "$MOUNT_POINT" 2>/dev/null || echo "Already unmounted"

echo "HMDFS node crash simulation complete."