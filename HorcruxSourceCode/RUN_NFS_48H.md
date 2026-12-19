# NFS 48h 运行记录

> 状态：**Historical** — NFS 单机 3-mount **standalone 48h / legacy 基线**；记录日期：2026-11-30。
> 当前 72h 自动分段、反馈续跑和恢复 campaign 见
> [`restore/NFS_CAMPAIGN.md`](restore/NFS_CAMPAIGN.md)。
> 本文旧运行的 baseline 为历史路径 `/mnt/tbdisk/horcrux-nfs-baseline`；当前
> campaign/`restore.conf` 使用 `/home/baseline/nfs`，不要按本文旧路径部署新运行。
> Restore 脚本参考：[`restore/README.md`](restore/README.md)。
> 文档索引：[`../docs/README.md`](../docs/README.md)。

本文件记录 NFS 单机 3-mount 的 5 分钟 smoke 和 48 小时正式运行命令。

环境：`xy@eis-CUNW-FPB-R0201:~/HorcruxSourceCode`。

> 2026-11-30 更新：mount 设置改为三个独立 NFSv4 client：
> `127.0.0.2/3/4` + 每个 mount 独立 UTS hostname。
> 2026-11-29 的旧 48h 记录使用 `127.0.0.1` 的三个共享 client mount；
> 新旧结果不要混在一起。
>
> 2026-12-15 更新：当前 EIFuzz 对齐挂载参数为
> `vers=4.2,timeo=1,retrans=1,soft`（不再默认使用 `actimeo=0,noac`）；
> 下方 2026-11-30 的 48h 结果按旧参数统计，不要与对齐后的新运行混用。
>
> 完整对比见
> [`../docs/single-host-multi-client.md`](../docs/single-host-multi-client.md)。

## 路径

| 项 | 路径 |
|---|---|
| fuzzer TOP（client） | `/mnt/nfsA/test_dfs_fuzzer` |
| 另外两个 mount | `/mnt/nfsB/test_dfs_fuzzer`、`/mnt/nfsC/test_dfs_fuzzer` |
| NFS export root（server） | `/mnt/tbdisk/horcrux-nfs` |
| NFS export TOP | `/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer` |
| baseline（历史） | `/mnt/tbdisk/horcrux-nfs-baseline`（当前用 `/home/baseline/nfs`） |
| run dirs | `/mnt/tbdisk/horcrux-runs/` |
| repo | `~/HorcruxSourceCode` |
| restore conf | `~/HorcruxSourceCode/restore/restore.conf` |

三个 mount 是同一台 NFS server 的同一份 export 的三个**独立 NFSv4
client**。每个 mount 使用不同的 loopback server address 和独立 UTS
hostname，因此 client 侧有三个 `nfs_client`，server 侧有三个不同
`clientid`/lease。oracle 比较三个 client view。

mount 按下面的三独立 client 设置挂好；48h 前不要退回到 `127.0.0.1`
单 client 模式。

## 三独立 client mount 设置

前提：

- VM 刚启动或 nfsd 未运行时，先按
  [`restore/NFS_CAMPAIGN.md`](restore/NFS_CAMPAIGN.md) 的
  “VM boot / NFS server startup” 运行幂等脚本
  `restore/start_nfs_server.sh`，或按其中的命令用幂等 start 启动
  nfsd/rpc.statd 并 `exportfs -ra`；不要 `systemctl restart nfs-kernel-server`。
- nfsd 监听通配地址 2049：

  ```bash
  cat /proc/fs/nfsd/portlist
  ss -ltn | grep ':2049'
  ```

  需要看到 `0.0.0.0:2049` 或 `*:2049`。
- util-linux 的 `unshare` 和 `hostname` 命令存在。
- 如果 `/mnt/nfsA/B/C` 还是旧的 `127.0.0.1` mount，先停 fuzzer 并卸载；
  不要用 `|| true` 掩盖 `umount` 失败，否则新 mount 会叠在旧 mount 上：

  ```bash
  for m in /mnt/nfsA /mnt/nfsB /mnt/nfsC; do
    if mountpoint -q "$m"; then
      umount "$m" || { echo "umount failed: $m"; exit 1; }
    fi
  done
  ```

挂载：

```bash
mnts=(/mnt/nfsA /mnt/nfsB /mnt/nfsC)
hosts=(nfsA nfsB nfsC)
ips=(127.0.0.2 127.0.0.3 127.0.0.4)

for i in 0 1 2; do
  mkdir -p "${mnts[$i]}"
  unshare --uts sh -c \
    "hostname ${hosts[$i]}; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft ${ips[$i]}:/ ${mnts[$i]}"
done
```

验证：

```bash
cat /proc/fs/nfsfs/servers
for d in /proc/fs/nfsd/clients/*; do
  grep -E '^(clientid|name):' "$d/info"
done
grep nfs /proc/self/mountinfo
```

期望：

- client 侧三条 `v4` 记录，地址 `127.0.0.2/3/4`；
- server 侧三个不同 `clientid`，name 类似 `Linux NFSv4.2 nfsA/B/C`；
- mountinfo 三个不同 `addr=127.0.0.2/3/4`。

`clientaddr=127.0.0.1` 只是 callback 地址，不代表三个 mount 共用一个
client。`unshare --uts` 只切 UTS，不切 mount namespace；不要用
`ip netns exec`。

## 初始树

之前使用的生成命令：

```bash
python3 generate_test_files.py shared \
  --num-large-files 0 --num-files 45 --num-dirs 35 \
  --max-depth 6 --num-empty-dirs 18 --seed 1
```

生成器的参数是统计/上限值，实际 seed-1 树可能略有差异（约 57 files、
max depth 约 7）；以 mount 里看到的实际树为准。

生成后复制到 export TOP，例如：

```bash
rsync -a --delete shared/ /mnt/nfsA/test_dfs_fuzzer/
```

B/C 是同一 export 的另外两个独立 client view，不需要分别复制。

## restore.conf 关键字段（历史记录）

以下是旧 48h standalone 运行使用的值，baseline 为旧路径；当前 72h
campaign 的 `restore.conf` 应使用 `/home/baseline/nfs`（见
`restore/NFS_CAMPAIGN.md`）：

```bash
NFS_SERVER="local"
NFS_EXPORT_TOP="/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer"
NFS_BASELINE="/mnt/tbdisk/horcrux-nfs-baseline"
TOP_GUARD_MARKER="test_dfs_fuzzer"
```

`NFS_EXPORT_TOP` 必须对应客户端 TOP；`NFS_BASELINE` 里放 TOP 的内容。
正式跑前确认 baseline 与初始树一致；必要时先手动跑一次
`sudo bash restore/restore_nfs.sh`。

## 5 分钟 smoke

实际使用：

```bash
cd ~/HorcruxSourceCode
HORCRUX="${HORCRUX:-$HOME/HorcruxSourceCode}"

sudo python3 dfsFuzzer.py \
  --dfs-type nfs \
  --mounts /mnt/nfsA/test_dfs_fuzzer \
           /mnt/nfsB/test_dfs_fuzzer \
           /mnt/nfsC/test_dfs_fuzzer \
  --initial-tree generated \
  --duration 5m \
  --max-iterations 3 \
  --per-op-delay-sec 0 \
  --seed 1 \
  --run-dir /mnt/tbdisk/horcrux-runs/nfs_smoke_$(date +%H%M%S) \
  --restore-cmd "bash $HORCRUX/restore/restore_nfs.sh" \
  --restore-conf "$HORCRUX/restore/restore.conf"
```

smoke 用 `--per-op-delay-sec 0` 和 `--max-iterations 3` 只是为了快速验证。

## 48 小时正式运行

```bash
cd ~/HorcruxSourceCode
HORCRUX="${HORCRUX:-$HOME/HorcruxSourceCode}"

sudo python3 dfsFuzzer.py \
  --dfs-type nfs \
  --mounts /mnt/nfsA/test_dfs_fuzzer \
           /mnt/nfsB/test_dfs_fuzzer \
           /mnt/nfsC/test_dfs_fuzzer \
  --initial-tree generated \
  --duration 48h \
  --per-op-delay-sec 1 \
  --seed 1 \
  --run-dir /mnt/tbdisk/horcrux-runs/nfs_48h_$(date +%Y%m%d_%H%M%S) \
  --restore-cmd "bash $HORCRUX/restore/restore_nfs.sh" \
  --restore-conf "$HORCRUX/restore/restore.conf"
```

说明：

- fuzzer 用 `sudo` 跑，所以 restore-cmd 里用 `bash`，不要再套 `sudo`。
- `HORCRUX` 未 export 时 fallback 到 `$HOME/HorcruxSourceCode`；仓库位置不同就手动改。
- 默认 oracle 是 5 次检查、每次间隔 10s：NFS 15/25/35/45/55s。
- 不要传旧的 `--oracle-retries 2` / `--oracle-retry-sec 25`。
- `--seed 1` 是 fuzzer 的操作选择种子；初始树生成用的 `--seed 1` 是另一件事。

## 跑之前检查

1. `driver.log` 第一行应包含：
   ```text
   'oracle_retries': 5, 'oracle_retry_sec': 10.0,
   'oracle_settle_sec': 15.0,
   'restore_settle_sec': 15.0, 'restore_retry_settle_sec': 25.0
   ```
2. startup check 必须通过。如果失败，看 `startup_diff.txt`，不要直接
   `--skip-initial-check`。
3. run dir 在 `/mnt/tbdisk/horcrux-runs/` 下，不能放在 mount 里。
4. mount 必须是三个独立 client：
   - `/proc/fs/nfsfs/servers` 有三条 `v4`，地址 `127.0.0.2/3/4`；
   - `/proc/fs/nfsd/clients/*/info` 有三个不同 `clientid`，name 为
     `Linux NFSv4.2 nfsA/B/C`；
   - mountinfo 有三个不同 `addr=`。
5. restore 是 server-side local：
   - 不 unmount client；
   - 不重启 nfsd；
   - 只清空并 rsync `NFS_EXPORT_TOP`。
6. 不要删除（历史运行记录；当前 campaign baseline 见 `NFS_CAMPAIGN.md`）：
   - `/mnt/tbdisk/horcrux-nfs`（export）
   - `/mnt/tbdisk/horcrux-nfs-baseline`（旧历史 baseline；当前为 `/home/baseline/nfs`）
   - `restore/restore.conf`

## CSV / 冻结行为

- `consistency.csv`：
  - `period` = 执行时间；
  - `confirm_period` = 从执行开始到最终确认一致的 Horcrux 反馈时钟；
  - 新加列：`max_period`、`updated`、`update_count`、`dirty_start`。
- `summary.json`：
  - `max_period`、`update_count`、`last_update_iteration`、
    `updated_cells`、`total_cells`。
- Horcrux 原版规则：全局 max，只有 `confirm_period >= max_period` 才更新表；
  clean bug 轮也更新，dirty 轮不更新。一次 25s/35s/55s 的 transient 就可能把
  max 顶死，后面正常 15s 轮次不再更新。
