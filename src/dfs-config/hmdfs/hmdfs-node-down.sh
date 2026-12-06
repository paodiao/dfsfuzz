MOUNT_POINT="/mnt/hmdfs/100/non_account"

echo "Simulating HMDFS node crash..."

# 1. Kill agent
echo "Killing hmdfs_agent processes..."
ps -aux|grep hmdfs_|awk '{print $2}'|while read line ; do kill $line; done

# Give the agent time to process SIGTERM and send CMD_OFF_LINE before the
# mount/sbi is detached. Heuristic only; multi-peer cleanup may take longer.
sleep 3

# 2. umount hmdfs
echo "Unmounting hmdfs..."
umount -l "$MOUNT_POINT" 2>/dev/null || echo "Already unmounted"

echo "HMDFS node crash simulation complete."