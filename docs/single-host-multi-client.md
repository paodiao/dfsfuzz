# 单机多 client / 多节点 DFS 配置记录

> 状态：拓扑与配置记录，不是完整 runbook；记录日期：2026-11-30。
> 当前操作入口：GlusterFS 见
> [`HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md`](../HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md)；
> NFS 见 [`HorcruxSourceCode/RUN_NFS_48H.md`](../HorcruxSourceCode/RUN_NFS_48H.md)；
> restore 见 [`HorcruxSourceCode/restore/README.md`](../HorcruxSourceCode/restore/README.md)。
> 文档索引：[`README.md`](README.md)。

> 日期：2026-11-30
> 范围：`HorcruxSourceCode` 的单机 3-mount fuzzing，覆盖 GlusterFS、HMDFS、NFS。
> 目标：在同一台 Linux 主机上，为每个 mount 提供独立的 client/peer 身份、
> cache 和 open/lock/lease 状态，而不是三个 mount 共用一个 client。
> 相关：`HorcruxSourceCode/restore/README.md`、
> `HorcruxSourceCode/RUN_NFS_48H.md`、
> `docs/glusterfs-config-and-scripts.md`、
> `docs/executor-file-tree-restore.md`、
> `docs/horcrux-feedback-measurement.md`（覆盖/DAG 采集设计，measurement only）。

## 1. 术语和边界

- **多 mount view**：三个 mount 指向同一 client/superblock，数据 cache、
  attribute cache、lease、锁状态共享。oracle 可以比较三个路径，但它不是
  三个 client。
- **多 client**：每个 mount 有独立的 client 实例、cache、open/lock/lease
  状态。server 端也能看到多个 client。
- **多 node/peer**：协议层的独立 node/peer 身份。HMDFS 用 CID，
  GlusterFS 用 brick/volume 拓扑，NFS 用 NFSv4 clientid。

本文的“单机多节点”指**协议层独立身份**，不是把多台物理机压到一台机器上。
它适合测 client cache 一致性、close-to-open、锁/delegation、复制/合并视图
等路径，但不提供真实的主机/磁盘故障隔离。

三个 DFS 的独立性和共享范围不同：

- GlusterFS：三个 FUSE mount 是三个 client 进程，但读写同一个 replica 3
  volume。
- HMDFS：三个 mount 各有自己的本地 source 和 agent/CID，通过 `merge_view`
  合并成分布式视图。
- NFS：三个 mount 是同一个 nfsd/export 的三个 NFSv4 client。

## 2. 对比表

| DFS | 单机侧拓扑 | client/peer 身份 | 独立性来源 | 当前状态 |
|---|---|---|---|---|
| GlusterFS | 1 个 glusterd + 3 个本地 brick + replica 3 volume | 3 个 FUSE mount / 3 个 `glusterfs` client 进程 | 每个 mount 启动独立 `glusterfs` client 进程 | 单机拓扑已确认；正式 smoke 按检查项验证 |
| HMDFS | 3 个本地 source + 3 个 `hmdfs_agent_local3` | 3 个 agent/CID + 3 个 HMDFS mount | 每个 agent/mount 独立 CID，独立 HMDFS device/superblock | `hmdfs_agent_local3` 已编译，restore dry-run 通过；真实三 agent 运行待验证 |
| NFS | 1 个 nfsd + 1 个 export | 3 个 mount，连接 `127.0.0.2/3/4` | 3 个 `nfs_client` + 3 个 NFSv4 clientid/lease | 2026-11-30 已实测通过 |

## 3. GlusterFS：1 glusterd + 3 brick + replica 3 + 3 FUSE mount

### 3.1 拓扑

不是三个独立 glusterd。单机只运行一个 `glusterd`，在同一个 trusted storage
pool 里放三个本地 brick，创建一个 `replica 3` volume，然后从同一主机做三个
FUSE mount。每个 FUSE mount 都有自己的 `glusterfs` client 进程和缓存。

### 3.2 创建 volume

brick 目录必须存在且为空。示例：

```bash
sudo systemctl enable --now glusterd

sudo mkdir -p /bricks/gfs1 /bricks/gfs2 /bricks/gfs3

# brick host 不能是 127.0.0.1，gluster volume create 会拒绝；
# 取主网卡第一个地址；多网卡或为空时手动改成可达的非回环 IP。
export BRICK_HOST=$(hostname -I | awk '{print $1}')

sudo gluster volume create test-volume replica 3 \
  "$BRICK_HOST":/bricks/gfs1 \
  "$BRICK_HOST":/bricks/gfs2 \
  "$BRICK_HOST":/bricks/gfs3 force

sudo gluster volume start test-volume
```

`force` 是因为三个 brick 都在同一台主机；真实多机部署通常不需要。
brick host 必须是非回环 hostname/IP；下面的 FUSE mount 仍可使用
`127.0.0.1`。

### 3.3 三个 FUSE client

```bash
sudo mkdir -p /mnt/gfsA /mnt/gfsB /mnt/gfsC

# 注意：brick host 在 volume create 时必须是非回环 IP；
# 这里 client mount source 允许用 127.0.0.1，也可以用实际 host IP。
sudo mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsA
sudo mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsB
sudo mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsC
```

实际 VM 的 volume 名可能是 `horcrux-test-volume`；把示例里的
`test-volume` 换成实际名称即可。

验证：

```bash
gluster volume info test-volume
gluster volume status
mount | grep gfs
ps -ef | grep '[g]lusterfs'
```

期望：

- `gluster volume info`：`Type: Replicate`，`Number of Bricks: 1 x 3`。
- `gluster volume status`：三个 brick 都是 `Online`。
- `mount | grep gfs`：三个 FUSE mount。
- `ps -ef | grep '[g]lusterfs'`：能看到多个 client/brick 进程；
  三个 mount 各自有独立的 client 上下文。

### 3.4 ucov 池、角色和 client/server hand-off（feedback 必需）

只有 GlusterFS 且启用 `--collect-feedback` 时需要；HMDFS/NFS 不使用 libucov。
顺序必须固定为：

```text
native/ucov/bootstrap.py
  -> native/ucov/broker.py       （持有 /root/areas + areas-collect）
  -> systemctl start glusterd    （UCOV_ROLE=server）
  -> gluster volume start
  -> 3 个 mount                  （UCOV_SPEC_SHMS + 各自的 UCOV_SPEC_FIFO）
  -> fuzzer
```

1. 先停 glusterd、卸载三个 mount，再创建池：

```bash
sudo python3 HorcruxSourceCode/native/ucov/bootstrap.py
```

它创建 210 个 server area、16 个 client area、`/root/areas`、
`/root/areas-collect`、`/root/shmID-tid-A/B/C` 和
`/root/horcrux-ucov-pool.json`。池大小由 libucov 固定（210/16/256 KiB），
`--spec-fifos` 至少 3 条且不能重复。池只能由 bootstrap 创建，fuzzer 只
attach；`--reset` 会删除旧 shm/FIFO 后重建，必须在 glusterd 停止时执行。

FIFO 是 pipe，close 后未读数据会丢。bootstrap 退出后不能靠它预填；
server 侧启动 broker 持有 fd：

```bash
sudo python3 HorcruxSourceCode/native/ucov/broker.py \
  --pool-file /root/horcrux-ucov-pool.json \
  --areas-fifo /root/areas \
  --collect-fifo /root/areas-collect \
  --pid-file /run/horcrux-ucov-broker.pid &
```

VM 重启后 broker 不会自动启动；先跑 `setup_glusterfs.py --rebootstrap`，
不要只跑 `init_glusterfs_volume.sh` 或先 `systemctl start glusterd` 启动
glusterd/brick。否则 glusterd 可能先起来，brick 会空读并 latch。

2. glusterd 用 server 角色启动，brick 继承同一环境：

```bash
sudo mkdir -p /etc/systemd/system/glusterd.service.d
printf '[Service]\nEnvironment=UCOV_ROLE=server\n' | \
  sudo tee /etc/systemd/system/glusterd.service.d/ucov-role.conf
sudo systemctl daemon-reload
sudo systemctl start glusterd
```

3. 每个 mount 用自己的 FIFO 身份，并通过 `UCOV_SPEC_SHMS` 传 16 个
client shmid，同时去掉 server 角色：

```bash
SHMS=$(python3 -c 'import json; print(",".join(str(x) for x in json.load(open("/root/horcrux-ucov-pool.json"))["client"]))')

sudo env -u UCOV_ROLE \
  UCOV_SPEC_FIFO=/root/shmID-tid-A UCOV_SPEC_SHMS="$SHMS" \
  mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsA
sudo env -u UCOV_ROLE \
  UCOV_SPEC_FIFO=/root/shmID-tid-B UCOV_SPEC_SHMS="$SHMS" \
  mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsB
sudo env -u UCOV_ROLE \
  UCOV_SPEC_FIFO=/root/shmID-tid-C UCOV_SPEC_SHMS="$SHMS" \
  mount -t glusterfs -o attribute-timeout=0,entry-timeout=0 \
  127.0.0.1:/test-volume /mnt/gfsC
```

如果镜像不是把 `libucov` 链接进 GlusterFS 二进制，还需要在 glusterd
systemd drop-in 或启动环境中设置 `LD_PRELOAD=/root/dfs-fuzzing/libucov.so`；
用 `/proc/<pid>/maps` 确认 glusterd/brick/FUSE 都映射了 `libucov`。

4. 验证：

```bash
ipcs -m | grep 262144 | wc -l        # 226
cat /run/horcrux-ucov-broker.pid
tr '\0' '\n' < /proc/<brick-pid>/environ | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<fuse-pid>/environ  | grep UCOV_SPEC_SHMS
tr '\0' '\n' < /proc/<fuse-pid>/environ  | grep UCOV_ROLE=server  # 应无输出
grep -c SYSV /proc/<brick-pid>/maps      # > 0
grep -c SYSV /proc/<fuse-pid>/maps       # 16 个 client area
```

刚 mount 完还没访问时，FUSE 的 `SYSV` 可能是 0；先 `stat`/`ls` mount
触发首个 FUSE 请求。FIFO 是 pipe，不是持久文件，读完后 fd 会关闭；不要用
`/proc/<fuse-pid>/fd` 判断映射，用 environ 和 `maps`。池缺失或损坏时
`FeedbackSession` 直接 `RuntimeError`，不会以 0 覆盖率继续。每个通过一致性
检查的轮次应留下非空的 `clientN.ucov.jsonl` 和 `server.ucov.jsonl`。
构建和部署细节见 `HorcruxSourceCode/native/ucov/README.md`。

### 3.5 fuzzer 路径和 restore

示例：

```text
/mnt/gfsA/test_dfs_fuzzer
/mnt/gfsB/test_dfs_fuzzer
/mnt/gfsC/test_dfs_fuzzer
```

三个 mount 是同一个 volume，所以初始树只需要通过任意一个 mount 写入一次。
`restore_glusterfs.sh` 仍然只对第一个 `HORCRUX_MOUNTS` 做一次 client-side
逻辑恢复：

```text
find "$TOP" -mindepth 1 -delete
rsync -a --numeric-ids --delete "$GLUSTER_BASELINE/" "$TOP/"
sync
```

它不 unmount、不停止/启动 volume、不直接写 server brick。因为三个 mount
指向同一个 volume，一次逻辑恢复会让另外两个 view 也看到恢复后的树。
`restore_glusterfs.sh` 在真正清空 TOP 前会用 `findmnt -T` 确认三个 TOP
都在活动的 GlusterFS mount 上，并确认它们指向同一 volume；dry-run 只
warning，实际 restore 失败即退出。

一次性 mount/bootstrap 可以用：

```bash
sudo python3 restore/setup_glusterfs.py --dry-run
sudo python3 restore/setup_glusterfs.py --rebootstrap \
  --server "$BRICK_HOST" --seed-source /path/to/shared
```

`"$BRICK_HOST"` 来自前面 volume create 的例子；新 shell 先重新
`export BRICK_HOST=<IPv4>`，或者直接把 IP 填到 `--server`。

这个脚本不参与每轮 restore。`--rebootstrap` 会重新 bootstrap ucov 池并
重启 broker，所以不能被塞进 `restore_glusterfs.sh`。它要求 volume 是
replica 3 / `1 x 3`、三个 brick online，并等待所有 `glusterfsd`/shd
停止后才重建 ucov shm/FIFO；不会在 shd 还映射旧 shm 时执行 `--reset`。
在卸载或停 glusterd 之前，它还会解析 `glusterfs`/`glusterfsd` 实际加载的
`libucov.so`，要求包含 Horcrux 的
`UCOV_ROLE`/`UCOV_SPEC_FIFO`/`UCOV_SPEC_SHMS`；stock GlusterFS 或
EIFuzz 原版库会直接失败，不会先拆环境。

`setup_glusterfs.py --mounts` 是三个 FUSE 挂载根
（`/mnt/gfsA`、`/mnt/gfsB`、`/mnt/gfsC`）；fuzzer 的 `--mounts` 必须是
TOP（`<root>/test_dfs_fuzzer`）。传挂载根会绕过 cleanup guard，并让
restore 默认把整个 volume 根当 TOP。

### 3.6 注意

- 三个 brick 在同一台机器上，不构成真实主机/磁盘故障域。
- 不要启动三个 glusterd；单机方案是一个 glusterd 管理三个本地 brick。
- 正规恢复不要重启 glusterd/volume；只有 failure/crash 场景才使用
  `glusterfs-node-down.sh` / `glusterfs-node-up.sh`。
- 多 VM 3-3 方案见 `docs/glusterfs-config-and-scripts.md`；本文只记录
  单机 3-brick/3-FUSE 的变体。

## 4. HMDFS：3 source + 3 local3 agent + 3 mount

### 4.1 拓扑

每个 mount 使用自己的本地 source 和独立的 `hmdfs_agent_local3`。三个 agent
共享 `127.0.0.1`，但监听不同端口，并使用不同 CID。HMDFS 以 CID 识别 peer，
所以 HMDFS 层能形成三个独立 peer/device；每个 mount 的 `merge_view` 是
挂载后自动生成的分布式根目录。

原始 `hmdfs_agent.c` 保持给跨 VM 使用；单机必须使用 `hmdfs_agent_local3`。

### 4.2 restore.conf 关键项

```bash
HMDFS_NODE_NUM=3
HMDFS_INIT_IP="127.0.0.1"

HMDFS_AGENT_BIN="/path/to/hmdfs_agent_local3"
HMDFS_AGENT_PATTERN="hmdfs_agent_local3"
HMDFS_AGENT_SAME_IP=1
HMDFS_AGENT_BASE_PORT=12345
HMDFS_AGENT_PORT=12345

HMDFS_CIDS="<cid0>;<cid1>;<cid2>"

HMDFS_AGENT_MOUNTS=(
  "/mnt/hmdfs/100/non_account"
  "/mnt/hmdfs/101/non_account"
  "/mnt/hmdfs/102/non_account"
)

HMDFS_SOURCES=(
  "/data/service/el2/100/non_account"
  "/data/service/el2/101/non_account"
  "/data/service/el2/102/non_account"
)

HMDFS_CACHES=(
  "/var/cache/hmdfs/100"
  "/var/cache/hmdfs/101"
  "/var/cache/hmdfs/102"
)

HMDFS_BASELINES=(
  "/home/baseline/hmdfs/100"
  "/home/baseline/hmdfs/101"
  "/home/baseline/hmdfs/102"
)
```

`HORCRUX_MOUNTS` 是 fuzzer 的 TOP，不是 restore 的挂载根：

```bash
--mounts /mnt/hmdfs/100/non_account/merge_view \
         /mnt/hmdfs/101/non_account/merge_view \
         /mnt/hmdfs/102/non_account/merge_view
```

不要在 `merge_view` 下再套 `test_dfs_fuzzer`。`merge_view` 由 HMDFS
挂载自动生成，restore 不会 mkdir/rm/rsync 它。

如果使用 `--initial-tree horcrux`（或依赖 cleanup guard），fuzzer 的
`--top-marker` 必须与 TOP 匹配：HMDFS 用 `--top-marker merge_view`，默认的
`test_dfs_fuzzer` 不匹配 `merge_view`。`--initial-tree generated` 不需要该
marker。

### 4.3 挂载和 agent

restore 对每个节点执行：

```bash
mount -t hmdfs \
  -o "merge,local_dst=${mnt},cache_dir=${cache}" \
  "$src" "$mnt"

hmdfs_agent_local3 \
  node_num=3 \
  init_ip=127.0.0.1 \
  local_idx="$i" \
  cids="$HMDFS_CIDS" \
  same_ip=1 \
  base_port=12345 \
  mount_point="$mnt" \
  log_file="$log"
```

`mount_point` 是挂载根，不是 `merge_view`。agent `i` 监听
`base_port + i`，并连接其他 agent 的 `base_port + i` 端口。

### 4.4 验证

```bash
ss -ltnp | grep -E ':12345|:12346|:12347'
```

每个 agent 日志应出现 CID hello / CID match；每个挂载根下应有：

```bash
ls "$mnt/device_view"
ls "$mnt/merge_view"
```

创建文件后，通过另一个 mount 的 `merge_view` 读取，应能看到合并后的视图。
真实运行前还要确认 `HMDFS_AGENT_SAME_IP=1` 时 binary 和 pattern 都包含
`local3`，否则 restore 会直接失败，避免原 agent 忽略
`same_ip`/`base_port`。

HMDFS `merge_view` 的 rename 只支持同目录；跨目录 rename 返回 `EPERM`。
fuzzer 对 HMDFS 的 rename 目标会保持在 source 目录，GlusterFS/NFS 则
保留跨目录 rename。

### 4.5 restore

`restore_hmdfs.sh` 会：

1. 停止匹配 `HMDFS_AGENT_PATTERN` 的 agent；
2. unmount `HMDFS_AGENT_MOUNTS`；
3. rsync `HMDFS_BASELINES -> HMDFS_SOURCES`；
4. 重新 mount；
5. 用 `same_ip=1 base_port=...` 启动三个 `hmdfs_agent_local3`；
6. 按 pattern + `local_idx` 等待 agent 就绪。

它只 unmount/remount 挂载根，不 unmount `merge_view`。

## 5. NFS：1 nfsd + 1 export + 3 个 NFSv4 client

> 72h 自动分段、反馈续跑和恢复 campaign 见
> [`../HorcruxSourceCode/restore/NFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/NFS_CAMPAIGN.md)；
> 本节保留拓扑和单次运行/restore 说明。

### 5.1 拓扑

单机仍然是 1 个 nfsd 和 1 个 export。关键是让三个 mount 使用不同的
`nfs_client`：不同 loopback server address，加上每个 mount 独立的 UTS
hostname，使 NFSv4 的 `co_ownerid` 不同。

已验证的挂载方式：

```bash
mkdir -p /mnt/nfsA /mnt/nfsB /mnt/nfsC

unshare --uts sh -c \
  'hostname nfsA; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.2:/ /mnt/nfsA'

unshare --uts sh -c \
  'hostname nfsB; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.3:/ /mnt/nfsB'

unshare --uts sh -c \
  'hostname nfsC; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.4:/ /mnt/nfsC'
```

如果已有旧的 `127.0.0.1` 三个 mount，先停 fuzzer 并卸载旧 mount，再执行
上面的命令；旧 mount 会共用同一个 `nfs_client`。

`unshare --uts` 只切 UTS namespace，不切 mount namespace，所以 mount 仍然
出现在 host mount namespace，fuzzer 可以直接访问。不要用
`ip netns exec` 来做这件事：它会额外创建临时 mount namespace，mount 会留在
临时 namespace 里。

### 5.2 验证

client 侧：

```bash
cat /proc/fs/nfsfs/servers
grep nfs /proc/self/mountinfo
```

期望三条新的 `v4` 记录，server 地址分别是 `127.0.0.2/3/4`，mountinfo 里
`addr=` 也是这三个地址。

server 侧：

```bash
for d in /proc/fs/nfsd/clients/*; do
  echo "== $d"
  grep -E '^(clientid|name):' "$d/info"
done
```

期望三个不同 `clientid`，name 类似：

```text
name: "Linux NFSv4.2 nfsA"
name: "Linux NFSv4.2 nfsB"
name: "Linux NFSv4.2 nfsC"
```

跨 client 读写：

```bash
echo hello > /mnt/nfsA/foo
cat /mnt/nfsB/foo
```

`clientaddr=127.0.0.1` 是 callback 地址，不代表三个 mount 共用一个 client。
NFSv4.1/4.2 的 callback 走 session backchannel；server 端 `address` 里的
`127.0.0.1:port` 是客户端源端口，真正区分 client 的是 `clientid` 和 name。

### 5.3 前置条件

- nfsd 监听通配地址 2049：

  ```bash
  cat /proc/fs/nfsd/portlist
  ss -ltn | grep ':2049'
  ```

  需要看到 `0.0.0.0:2049` 或 `*:2049`；如果只绑 `127.0.0.1:2049`，
  `127.0.0.2/3/4` 连不上。

- NFSv4.2 只需要 2049，不需要 rpcbind、rpc.statd、mountd 或 lockd。
  客户端工具包要安装（Debian/Ubuntu：`nfs-common`；RHEL/CentOS：
  `nfs-utils`），它提供 `mount.nfs`/`nfsidmap`，但
  `nfs-common`/`rpc-statd` 服务不是 v4.2 mount 的前置条件。

- 如果系统没有 `unshare`，安装 util-linux；如果 `hostname` 命令缺失，
  安装 hostname 包。

### 5.4 为什么 `nosharecache` 不够

`nfs(5)` 的 `nosharecache` 只让每个 mount 拥有独立的 data/attribute cache；
`nfs_client`、NFSv4 clientid 和 lease 仍然共享。它适合做 cache 不一致的
局部实验，但不算三个独立 client。本文用不同 server address + 独立 UTS
hostname 来拆 `nfs_client` 和 `co_ownerid`。

### 5.5 备选方案

- **NFSv4.0**：默认 `nomigration` 的 nonuniform `co_ownerid` 包含 server
  address，所以三个不同 loopback server address 即可得到三个 client，
  不需要 UTS。代价是协议降到 4.0。
- **network namespace**：3 个 netns + veth，每个 netns 写唯一
  `/sys/fs/nfs/net/nfs_client/identifier`，用 `nsenter --net=... mount`
  挂载（不要用 `ip netns exec`）。这是更重的“真三 client”方案，适合
  需要不同源 IP 的场景。

### 5.6 restore

`restore_nfs.sh` 仍然只恢复 **server-side export directory**：

```bash
find "$NFS_EXPORT_TOP" -mindepth 1 -delete
rsync -a --numeric-ids --delete "$NFS_BASELINE/" "$NFS_EXPORT_TOP/"
sync
```

它不 unmount client，不重启 nfsd，也不重建三个 client。三个 client 在
restore 后继续使用原来的 superblock/clientid，通过 server export 看到
恢复后的树。

当前 EIFuzz 对齐示例使用 `vers=4.2,timeo=1,retrans=1,soft`
（来自 `src/dfs-config/nfs/nfs-remount.sh` 与 `nfs-1-3-normal.cfg` 的
`dfs_setup_params: "3 ''"`），保留默认 attribute cache 和 cto。若恢复后
出现非 `.nfs` 的 stale-attr 差异，再通过
`--setup-mount-opts "vers=4.2,timeo=1,retrans=1,soft,noac"` 回退到
`noac`（对应原始配置的 `3 'noac'` fallback），并相应增大 settle。

## 6. fuzzer 和 restore 对照

| DFS | fuzzer `--mounts` | restore | unmount client |
|---|---|---|---|
| GlusterFS | `/mnt/gfsA/B/C/test_dfs_fuzzer` | `restore_glusterfs.sh` | 否 |
| HMDFS | `<HMDFS_AGENT_MOUNTS[i]>/merge_view` | `restore_hmdfs.sh` | 是，unmount/remount |
| NFS | `/mnt/nfsA/B/C/test_dfs_fuzzer` | `restore_nfs.sh` | 否 |

三个 restore 脚本都不需要为了多 client 修改：

- GlusterFS：一次 client-side 逻辑恢复，三个 mount 看到同一个 volume。
- HMDFS：停/起三个 agent，unmount/remount 三个挂载根，rsync 三个 source。
- NFS：只恢复 server export，不动 client。

## 7. 验证清单

### GlusterFS

```bash
gluster volume info test-volume
gluster volume status
mount | grep gfs
ps -ef | grep '[g]lusterfs'
```

确认 `replica 3`、三个 brick Online、三个 FUSE mount、独立 client 进程。

### HMDFS

```bash
ss -ltnp | grep -E ':12345|:12346|:12347'
ls <mount>/device_view
ls <mount>/merge_view
```

确认三个端口、三个 agent 日志中的 CID hello/match、每个 mount 的
`device_view/<cid>` 和跨 mount 的 `merge_view` 可见性。

### NFS

```bash
cat /proc/fs/nfsfs/servers
for d in /proc/fs/nfsd/clients/*; do grep -E '^(clientid|name):' "$d/info"; done
grep nfs /proc/self/mountinfo
```

确认三条 `v4` client、三个不同 clientid/name、三个不同 `addr=`，并做一次
跨 mount 读写。

## 8. 已知限制

- 单机方案不提供物理主机/磁盘故障隔离；它提供的是协议层独立 client/peer。
- GlusterFS 的三个 brick 在同一台机器上，replica 3 的故障域仍然是单机。
- HMDFS 单机必须三个 agent 都用 `hmdfs_agent_local3`；它和原
  `hmdfs_agent` 的 CID hello 不兼容。原 agent 留给跨 VM。
- NFS 三个 client 的源 IP 都是 `127.0.0.1`，靠 NFSv4 clientid 区分；
  不要用 NFSv3 的 NLM 行为来推断这个设置。
- 当前默认挂载保留 attribute cache（`vers=4.2,timeo=1,retrans=1,soft`）；
  如果为了恢复稳定性回退到 `noac`，会降低 attribute cache 相关 bug 的
  暴露，统计时要注明挂载参数。
- 旧 NFS 48h 记录使用的是三个共享 client 的 `127.0.0.1` mount；新三 client
  设置的结果不能和旧结果直接混在一起。
