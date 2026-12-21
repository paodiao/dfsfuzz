# Horcrux 单机 GlusterFS 手动准备与启动

> 状态：当前 GlusterFS 单机环境准备与 standalone 调试 runbook；最后核对：2026-12-19。
> 文档索引：[`../../docs/README.md`](../../docs/README.md)。
> **72h 自动分段/恢复 campaign 的权威运行手册：[`GLUSTERFS_CAMPAIGN.md`](GLUSTERFS_CAMPAIGN.md)。**

本文记录 Horcrux 单机 GlusterFS 实验中，**必须手动完成**的准备工作、`setup_glusterfs.py`
的行为和直接运行 `dfsFuzzer.py` 的短跑/调试方法。72h 运行请按第 0 节走 campaign 流程；
第 11.1 节给出 campaign 启动命令，后文的 standalone fuzzer/resume 仅用于短跑调试。

适用范围：

```text
1 台 VM
1 个 glusterd
3 个本地 brick
1 个 replica 3 volume
3 个 FUSE client，挂载到 /mnt/gfsA、/mnt/gfsB、/mnt/gfsC
```

不适用于 EIFuzz 原版的 3 server VM + 3 client VM 拓扑。

## 0. 启动 VM 后的执行顺序

每次 VM 启动、登录 root 后按这个顺序：

1. **环境检查**：确认没有旧 `dfsFuzzer.py`/`run_glusterfs_campaign.py` 进程；
   设置 `BRICK_HOST`；`df -h`；确认 volume/brick/libucov/drop-in/baseline/seed/
   `restore.conf`/mountpoint 状态。
2. **首次环境**：完成第 3～7 节的一次性手动准备（volume 与 volume options、
   Horcrux `libucov.so`、glusterd `UCOV_ROLE=server` drop-in、baseline、seed source、
   mountpoint、`restore.conf`）。已有环境在 setup/campaign recovery 之后做第 10 节的
   关键抽查。
   VM 重启后 ucov broker 不会自动在 glusterd 前启动；由下面 campaign 的
   initial setup 或 recovery 负责重建，不要手工只拉 glusterd 就启动 fuzzer。
3. **72h campaign（推荐）**：
   - 新建一个全新的 run-dir（`/root/horcrux-runs/<campaign>`）和 fuzzer config JSON；
   - 首次启动加 `--initial-rebootstrap --initial-seed-source /home/HorcruxSourceCode/shared`
     （首次/池不确定时可加 `--initial-reset-ucov`）；campaign 会执行 initial
     `setup_glusterfs.py --rebootstrap` + seed，然后开始 6 分钟分段循环；
   - 不要同时再手动跑第 8 节 setup 或手动 seed TOP；
   - 在 `tmux`/`screen`/systemd 中运行，按第 11.1 节命令启动；
   - 停止后用同一 run-dir、去掉所有 `--initial-*` 参数重新启动；campaign 会先处理
     `campaign/recovery_pending.json`，否则正常 remount；失败时自动 recovery。
4. **短跑/调试 only**：只有做 standalone 测试时才直接使用第 8～11.3 节的
   `setup_glusterfs.py --rebootstrap` + `dfsFuzzer.py`（不会自动分段或自动恢复）。

## 1. 固定路径

| 路径 | 用途 |
|---|---|
| `/home/HorcruxSourceCode` | Horcrux 源码和脚本 |
| `/home/baseline/glusterfs` | 每轮 restore 的 baseline，内容是 TOP 的内容 |
| `/root/horcrux-bricks` | 3 个本地 brick 的根目录 |
| `/mnt/gfsA` `/mnt/gfsB` `/mnt/gfsC` | 三个 FUSE 挂载根 |
| `/mnt/gfsA/test_dfs_fuzzer` | fuzzer 的第一个 TOP |
| `/mnt/gfsB/test_dfs_fuzzer` | 第二个 TOP |
| `/mnt/gfsC/test_dfs_fuzzer` | 第三个 TOP |
| `/root/horcrux-runs/<campaign>` | 推荐的 run dir / feedback root 示例 |
| `/root/dfs-fuzzing/libucov.so` | Horcrux 版 ucov 运行时 |
| `/root/shmID-tid-A/B/C` | spec FIFO；正常 client 改走 `UCOV_SPEC_SHMS`，这里只做兼容/身份 |
| `/root/areas` | 210 个 server area 的 FIFO；`broker.py` 持有 fd |
| `/root/areas-collect` | server area 回收 FIFO；`broker.py` 持有 fd |
| `/root/horcrux-ucov-pool.json` | ucov pool 元数据 |
| `/run/horcrux-ucov-broker.pid` | ucov server broker pid |
| `/var/log/horcrux-ucov-broker.log` | ucov server broker 日志 |
| `/etc/systemd/system/glusterd.service.d/ucov-role.conf` | glusterd 的 server role |
| `/home/HorcruxSourceCode/restore/restore.conf` | 每轮 restore 配置 |
| `<feedback-root>/feedback_state.jsonl` | 崩溃后继续累计 coverage/DAG 的状态 |
| `<run-dir>/guidance_state.json` | 分段/恢复后继续使用的 guidance 权重、period、RNG 状态 |
| `<run-dir>/campaign/campaign_state.json` | campaign 累计时间、剩余预算、segment 编号、恢复计数、progress baseline |
| `<run-dir>/campaign/recovery_pending.json` | 待执行的 recovery 标记（bug/ASan/timeout/unhealthy/remount failure/startup_inconsistent 等） |
| `<run-dir>/campaign/campaign.jsonl` | 每段 campaign 记录（outcome/recovery reason/action/summary 摘要） |
| `<run-dir>/campaign/campaign.log` | campaign 日志（与 campaign.jsonl 同步的事件日志） |
| `<run-dir>/campaign/segment-NNNNNN.fuzzer.log` | 每段 fuzzer 的 stdout/stderr |
| `<run-dir>/fuzzer_started.json` | fuzzer 通过 startup check 并进入主循环后的启动标记 |
| `<run-dir>/campaign/recovery/asan-<segment>/` | real ASan 崩溃前的 daemon 日志副本与 SHA-256 记录 |
| `<run-dir>/campaign/recovery/startup-<segment>/` | startup consistency 拒绝时的 diff/summary/segment 日志副本与 SHA-256 记录 |

推荐目录布局：

```text
/root/horcrux-bricks/{gfs1,gfs2,gfs3}   # 3 个 brick
/home/baseline/glusterfs                 # baseline
/mnt/gfsA, /mnt/gfsB, /mnt/gfsC          # 3 个 FUSE 挂载根
/mnt/gfsA/B/C/test_dfs_fuzzer            # TOP
/root/horcrux-runs/<campaign>            # run dir + 默认 feedback root
```

`/root/horcrux-runs` 在 VM 根盘，不是 GlusterFS mount；它和
`/root/horcrux-bricks`、`/home/baseline/glusterfs` 可能共用同一块盘。
长跑前先 `df -h`；`--feedback-keep summary` 会删除成功轮次的 raw round。

## 2. 职责边界

| 工作 | 手动 | `setup_glusterfs.py` | fuzzer / restore / campaign |
|---|---|---|---|
| 创建 volume / brick | 是 | 否 | 否 |
| 设置 EIFuzz 对齐的 volume 参数 | 是 | 否 | 否 |
| 编译/替换 Horcrux `libucov.so` | 是 | 否 | 否 |
| 写 glusterd `UCOV_ROLE=server` drop-in | 是 | 否 | 否 |
| 准备 baseline 实际文件树 | 是 | 否 | 否 |
| 准备 seed source | 是 | 否 | 否 |
| 创建空的 mountpoint | 可选 | 会 `mkdir -p` | 否 |
| 停旧 FUSE client | 否 | 是（`--remount` / `--rebootstrap` 都先按 FIFO force-stop） | 否 |
| 停旧 glusterd / brick / broker | 否 | 仅 `--rebootstrap` | 否 |
| 创建 ucov shm / FIFO / pool / broker | 否 | 仅 `--rebootstrap` | 否 |
| 启动 glusterd / volume | 否 | 仅 `--rebootstrap`（`--remount` 要求已有服务在运行） | 否 |
| 挂载 A/B/C | 否 | 是（`--remount` 只换 FUSE client；`--rebootstrap` 重建后挂载） | 否 |
| 校验 server role、FUSE SHMS、brick SYSV | 否 | 是 | 否 |
| 铺 TOP / baseline | 可选 | 仅 `--seed-source` | 否 |
| 启动 fuzzer | 是（仅 standalone 短跑） | 否 | campaign 启动 |
| 6 分钟分段 / 每段 remount / monitor / 自动 recovery / state | 否 | 否 | campaign runner（`run_glusterfs_campaign.py`） |
| 正常一轮 fuzzer restore | 否 | 否 | fuzzer 调用 `restore_glusterfs.sh` 清 TOP + rsync baseline（不 remount） |
| bug/ASan/timeout/remount failure 恢复 | 否 | 否 | campaign 写 pending -> `--rebootstrap` -> tree restore -> `--resume-feedback` |

一句话：

```text
手动准备“环境和数据”；
setup --remount 只替换三个 FUSE client（不重启 server/broker/pool）；
setup --rebootstrap 停旧服务 + bootstrap ucov pool + 启动 broker/glusterd + 挂三个 FUSE + 校验；
fuzzer 负责“扫描 TOP + 开始 fuzz”；
restore_glusterfs.sh 负责“正常一轮清 TOP + rsync baseline”，不 remount；
run_glusterfs_campaign.py 负责“6 分钟分段 + 每段 remount + 累计 feedback/guidance + pending/state + 自动 recovery”。
```

## 3. 手动准备 GlusterFS volume

### 3.1 创建 volume

如果 volume 已经存在，跳过本节。

推荐使用幂等初始化脚本：

```bash
sudo bash /home/HorcruxSourceCode/restore/init_glusterfs_volume.sh
```

脚本默认使用：

```text
VOLUME=horcrux-test-volume
BRICK_HOST=$(hostname -I | awk '{print $1}')
BRICK_ROOT=/root/horcrux-bricks
```

都允许用环境变量覆盖。脚本的行为：

- `glusterd` 未运行时执行 `systemctl start glusterd` 并确认启动；
- volume 不存在时创建
  `$BRICK_ROOT/{gfs1,gfs2,gfs3}`，执行 `gluster volume create ... replica 3 ... force`
  然后 `gluster volume start`；
- volume 已存在时校验 `Type: Replicate` 和 3 个 brick，必要时只执行
  `gluster volume start`；不会重建 volume、清 brick 或重置已有 volume options；
- 最后打印 `gluster volume info/status` 摘要，校验失败返回非零。

注意：`init_glusterfs_volume.sh` 只负责 `glusterd`/volume/brick 生命周期，
**不启动 ucov broker、`libucov` 或 FUSE 挂载**。VM 重启后 GlusterFS
campaign 的恢复仍必须走 `setup_glusterfs.py --rebootstrap`，以保证 ucov
broker 在 glusterd 前启动。

如果这里报：

```text
Connection failed. Please check if gluster daemon is operational.
```

先查 glusterd，不要先怀疑 volume/brick：

```bash
systemctl status glusterd --no-pager
journalctl -u glusterd -n 100 --no-pager
```

常见原因是 glusterd 没启动，或 `setup_glusterfs.py --rebootstrap` 在
`stop glusterd` 之后失败，把 glusterd 留在了 stopped。

要求：

```text
Type: Replicate
Number of Bricks: 1 x 3
3 个 brick 都是 Online
```

注意：

- `gluster volume create` 的 brick host 不能是 `127.0.0.1`；
  取主网卡的非回环 IP 或 hostname。
- FUSE client mount 可以使用 `127.0.0.1`，这两件事不要混。
- `export BRICK_HOST=...` 是为了后面的 setup 命令继续用 `"$BRICK_HOST"`；
  换新 shell 要重新 export，或直接填 IP。
- `hostname -I` 可能返回多个地址或 IPv6；确保 `$BRICK_HOST` 是可用的非回环 IPv4。
- 三个 brick 在同一台机器上时通常需要 `force`。
- 不要用 `disperse` 代替 `replica 3`。

### 3.2 对齐 EIFuzz 的 volume 参数

`setup_glusterfs.py` 只校验 volume 类型和 brick 数，**不会设置**这些参数。
如果你要和 EIFuzz 的缓存/写回行为对齐，需要手动补：

```bash
VOL=horcrux-test-volume

gluster volume set "$VOL" network.ping-timeout 1

gluster volume set "$VOL" performance.open-behind off
gluster volume set "$VOL" performance.quick-read off
gluster volume set "$VOL" performance.write-behind off
# EIFuzz 原配置；当前 GlusterFS 11dev 没有这个开关，
# 执行会报 "option : performance.md-cache does not exist"，可忽略。
gluster volume set "$VOL" performance.md-cache off
gluster volume set "$VOL" performance.flush-behind off
gluster volume set "$VOL" performance.stat-prefetch off
gluster volume set "$VOL" performance.cache-capability-xattrs off
gluster volume set "$VOL" performance.write-behind-trickling-writes off
gluster volume set "$VOL" performance.lazy-open off
gluster volume set "$VOL" performance.read-after-open off
gluster volume set "$VOL" performance.client-io-threads off
gluster volume set "$VOL" performance.force-readdirp off
gluster volume set "$VOL" performance.enable-least-priority off

gluster volume set "$VOL" features.cache-invalidation on
gluster volume set "$VOL" performance.cache-invalidation on
```

说明：

- EIFuzz 的 `glusterfs-config.sh` 里 `performance.flush-behind off` 写了两遍，实际设一次即可。
- `performance.md-cache` 是 EIFuzz 原配置里的开关；当前 11dev 的
  glusterd 没有注册它，执行会报
  `option : performance.md-cache does not exist`。这是版本差异，不影响
  其他 volume option；旧 EIFuzz 日志里也是继续执行。
- 如果要显式压低 md-cache，可以用 `performance.md-cache-timeout`
  （默认 `1` 秒，范围 `0..600`）：
  `gluster volume set "$VOL" performance.md-cache-timeout 0`。
  `0` 表示缓存立即过期。`performance.stat-prefetch off` 已经会阻止
  client graph 加载 `performance/md-cache`，所以通常不需要再设。
- 这些参数不是 `setup_glusterfs.py` 的硬性校验项；不设也能挂载，但行为不和 EIFuzz 对齐。
- 这些参数应在 volume 启动后设置。

验证：

```bash
gluster volume info "$VOL"
gluster volume status "$VOL"
gluster volume get "$VOL" all | \
  grep -E 'network.ping-timeout|open-behind|quick-read|write-behind|md-cache|stat-prefetch|cache-invalidation'
```

这些是**持久 volume options**。`setup_glusterfs.py --rebootstrap` 只会
stop/start volume 和 glusterd，不会重置这些参数；只有
`gluster volume delete` + 重新 create，或 `gluster volume reset` 才会丢。
setup 完成后建议再跑一次上面的 `volume get` 抽查。

## 4. 编译并替换 Horcrux `libucov.so`

### 4.1 不要在 host glibc 2.35 上编给 focal 镜像用

如果 host 是 Ubuntu 22.04/24.04，而镜像是 focal/20.04，不要直接把 host 编的
`libucov.so` 放进去。focal 的 glibc 是 2.31，host 编的库可能引用
`GLIBC_2.34`，加载会失败。

检查：

```bash
# host
ldd --version | head -1

# 镜像/VM
ldd --version | head -1
```

### 4.2 在 VM 或 focal 容器里编译

在 VM/focal 内：

```bash
cd /home/HorcruxSourceCode/native/ucov

make clean
make

strings libucov.so | \
  grep -E 'UCOV_ROLE|UCOV_SPEC_FIFO|UCOV_SPEC_SHMS'
objdump -T libucov.so | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail
```

`GLIBC_*` 不应该出现 `2.34` 或更高。

如果 VM 里没有编译工具：

```bash
sudo apt-get update
sudo apt-get install -y build-essential
```

或者在 host 上用 Ubuntu 20.04 容器：

```bash
cd /home/HorcruxSourceCode/native/ucov

docker run --rm \
  -v "$PWD":/src -w /src \
  ubuntu:20.04 \
  bash -lc 'apt-get update && apt-get install -y build-essential && make clean && make'
```

源码中的 `userspace-kcov.c` 必须包含：

```c
open("/root/log", O_RDWR | O_CREAT | O_APPEND, 0600)
```

不能是缺少 `mode` 参数的旧写法，否则较新的 GCC/glibc 会直接编译失败。

### 4.3 备份并替换

```bash
sudo cp -a /root/dfs-fuzzing/libucov.so \
           /root/dfs-fuzzing/libucov.eifuzz.so

sudo install -m 0755 /home/HorcruxSourceCode/native/ucov/libucov.so \
  /root/dfs-fuzzing/libucov.so

sudo chown root:root /root/dfs-fuzzing/libucov.so
sudo chmod 0755 /root/dfs-fuzzing/libucov.so
sudo ldconfig
```

验证：

```bash
strings /root/dfs-fuzzing/libucov.so | \
  grep -E 'UCOV_ROLE|UCOV_SPEC_FIFO|UCOV_SPEC_SHMS'

export PATH=/usr/local/sbin:$PATH
ldd "$(command -v glusterfs)"  | grep libucov
ldd "$(command -v glusterfsd)" | grep libucov
```

期望：

```text
libucov.so => /root/dfs-fuzzing/libucov.so
```

如果 `glusterfs`/`glusterfsd` 不在 PATH 里，`setup_glusterfs.py` 的预检会失败；
先保证 PATH 包含 `/usr/local/sbin`。

## 5. glusterd 的 server role

单机 3 brick 只需要在 `glusterd` 上设置，brick 继承：

```bash
sudo mkdir -p /etc/systemd/system/glusterd.service.d

sudo tee /etc/systemd/system/glusterd.service.d/ucov-role.conf >/dev/null <<'EOF'
[Service]
Environment=UCOV_ROLE=server
EOF

sudo chown root:root \
  /etc/systemd/system/glusterd.service.d/ucov-role.conf
sudo chmod 644 \
  /etc/systemd/system/glusterd.service.d/ucov-role.conf

sudo systemctl daemon-reload
```

验证 unit 环境：

```bash
systemctl show glusterd -p Environment
systemctl cat glusterd
```

期望：

```text
Environment=UCOV_ROLE=server
```

注意：

- 不要给 FUSE mount 设置 `UCOV_ROLE=server`；`setup_glusterfs.py` 挂载时会
  显式 `env -u UCOV_ROLE`。
- 如果 brick 或 `glustershd` 是从独立 systemd unit 启动的，对应 unit 也要加
  同样的环境；当前单机方案通常由 glusterd 启动，所以一个 drop-in 足够。
- `UCOV_ROLE=server` 不是 GlusterFS 拓扑配置，只影响 `libucov` 的覆盖率路径。

## 6. baseline、seed source 和 mountpoint

### 6.1 baseline

`/home/baseline/glusterfs` 里放实际文件树：

```text
/home/baseline/glusterfs/
  Eris_xxx_123.txt
  Eris_yyy_456.d/
  ...
```

不要多一层：

```text
/home/baseline/glusterfs/shared/...   # 错误
```

检查：

```bash
ls /home/baseline/glusterfs
```

应该直接看到文件/目录，而不是只有一个 `shared` 目录。

### 6.2 seed source

可选：

```text
/home/HorcruxSourceCode/shared/
```

它用于：

```bash
--seed-source /home/HorcruxSourceCode/shared
```

`setup_glusterfs.py` 会复制它的**内容**到 TOP 和 baseline，不会带
`shared/` 这一层。

重要：

- `--seed-source` 使用 `rsync --delete`，会覆盖/删除 baseline 中多余的文件。
- seed source 和 baseline 必须是两个不同路径；不能直接传
  `/home/baseline/glusterfs`。
- 如果 baseline 才是唯一标准，可以复制一份：

```bash
sudo cp -a /home/baseline/glusterfs /home/seed-glusterfs
```

然后 `--seed-source /home/seed-glusterfs`。

### 6.3 mountpoint

可以手动创建：

```bash
sudo mkdir -p /mnt/gfsA /mnt/gfsB /mnt/gfsC
```

只建到挂载根，不要提前创建：

```text
/mnt/gfsA/test_dfs_fuzzer    # 未挂载时创建会导致 mountpoint 非空
```

如果未挂载时 mountpoint 非空，`setup_glusterfs.py` 会拒绝挂载：

```text
mountpoint is not empty and is not mounted: /mnt/gfsA
```

### 6.4 manifest 说明

`shared.file`、`shared.dir`、`shared.tmpdir`、`empty_dirs.info` 是
EIFuzz/Monarch Go fuzzer 使用的 manifest。

Horcrux 的 Python fuzzer 启动时扫描实际 TOP，不读这些 manifest。它们放在
`HorcruxSourceCode` 下不会影响 Horcrux 启动，但也不是 Horcrux 的启动前提。

## 7. restore.conf

```bash
cd /home/HorcruxSourceCode/restore
cp restore.conf.example restore.conf
```

至少设置：

```bash
TOP_GUARD_MARKER="test_dfs_fuzzer"
GLUSTER_BASELINE="/home/baseline/glusterfs"
GLUSTER_TOP_OVERRIDE=""
```

说明：

- `GLUSTER_TOP_OVERRIDE=""` 表示使用 fuzzer 的第一个 `--mounts`（TOP）作为 restore TOP。
- 如果设成挂载根，restore 会清空整个 volume 根，不要这样做。
- `restore_glusterfs.sh` 不 remount、不重启 volume、不重启 glusterd。

## 8. 执行 setup_glusterfs.py

> 72h campaign 首次启动时，`run_glusterfs_campaign.py --initial-rebootstrap
> --initial-seed-source ...` 会执行等价的 `--rebootstrap` + seed；通常不需要先
> 手工执行本节，避免重复 rebootstrap。本节用于 standalone 短跑/环境诊断，或单独
> 验证 setup。

### 8.1 dry-run

```bash
sudo python3 /home/HorcruxSourceCode/restore/setup_glusterfs.py \
  --dry-run --rebootstrap \
  --server "$BRICK_HOST" \
  --volume horcrux-test-volume
```

`"$BRICK_HOST"` 来自第 3.1 节；如果换了新 shell，先重新
`export BRICK_HOST=<IPv4>`，或者直接把 IP 填到 `--server`。
`--server` 也可以填 `127.0.0.1`（仅用于 client mount）。

确认输出里包含正确的 fuzzer mounts：

```text
fuzzer --mounts=/mnt/gfsA/test_dfs_fuzzer /mnt/gfsB/test_dfs_fuzzer /mnt/gfsC/test_dfs_fuzzer
```

### 8.2 正式执行

首次在新镜像上，或旧 ucov pool 不确定时：

```bash
sudo python3 /home/HorcruxSourceCode/restore/setup_glusterfs.py \
  --rebootstrap --reset-ucov \
  --server "$BRICK_HOST" \
  --volume horcrux-test-volume
```

如果已有有效 pool，可以省略 `--reset-ucov`。

如果让 setup 自动铺 TOP 和 baseline：

```bash
sudo python3 /home/HorcruxSourceCode/restore/setup_glusterfs.py \
  --rebootstrap --reset-ucov \
  --server "$BRICK_HOST" \
  --volume horcrux-test-volume \
  --seed-source /home/HorcruxSourceCode/shared
```

VM 重启后 broker 不会自动在 glusterd 前启动。必须重新跑
`--rebootstrap`；不要只跑 `init_glusterfs_volume.sh` 或先
`systemctl start glusterd` 启动 glusterd/brick。否则 glusterd 可能先启动，
brick 会在 `/root/areas` 为空时 latch，server 覆盖无法恢复。

### 8.3 setup 实际做什么

`--rebootstrap` 和 `--remount` 共用前置检查，但后续动作不同。当前顺序是：

1. 检查 root、PATH、`gluster`、`systemctl`、`mount`、`umount`、`rsync`、`pgrep`、
   `pkill`（`--rebootstrap` 还要求 `python3`）。
2. 检查 `native/ucov/bootstrap.py` 存在（`--rebootstrap`）；检查 `dfsFuzzer.py`
   没有运行。
3. 用 `ldd` 执行 `check_ucov_binaries()`：检查 `glusterfs`/`glusterfsd` 加载的是
   Horcrux 版 `libucov`，且带有 `UCOV_ROLE`/`UCOV_SPEC_FIFO`/`UCOV_SPEC_SHMS` 标记。
4. **提前 force-stop 旧 FUSE generation**：`force_stop_fuse_clients(args.fifos)`
   按 `UCOV_SPEC_FIFO` 身份停止旧 client；失败则 setup 退出。它在后面可能很慢的
   server/brick/ucov-area 校验和 unmount 路径解析之前执行，避免旧 FUSE generation
   活到 600 秒的 known-ASan 窗口。
5. 之后按模式分支：

**`--rebootstrap` 额外做：**

6. 如果 glusterd 在运行，校验 volume 是 `Replicate` 且 `1 x 3`；检查 glusterd unit
   环境包含 `UCOV_ROLE=server`；检查 mountpoints；卸载旧的三个 FUSE 并等待配置的
   FUSE client 退出。
7. 如果 glusterd 在运行，执行 `gluster volume stop <volume> force --mode=script`
   （已 stopped 则跳过）；停 glusterd；等 glusterd inactive；清理残留
   `glusterfsd`/`glustershd`（先 TERM，再 KILL）；停旧 ucov broker。
8. 运行 `bootstrap.py --spec-fifos`（仅 `--reset-ucov` 时加 `--reset`）：
   210 个 server shm、16 个 client shm、`/root/areas`、`/root/areas-collect`、
   `/root/shmID-tid-A/B/C`、`/root/horcrux-ucov-pool.json`。
9. 启动 `broker.py`，让它打开 `/root/areas` 和 `/root/areas-collect`、写入 210 个
   server shmid 并保持 fd 打开；启动 glusterd；校验 volume 并确保 Started；
   检查 server ucov。
10. 用 `env -u UCOV_ROLE UCOV_SPEC_FIFO=A/B/C UCOV_SPEC_SHMS=<16 ids>` 挂载三个
    FUSE（`attribute-timeout=0,entry-timeout=0`）；校验三个 mount 同一 volume、
    每个 FUSE 的 FIFO/SHMS/16 个 SYSV client area、server areas/brick SYSV>0。
11. 如果传了 `--seed-source`：铺 TOP、铺 baseline、校验 A/B/C 三视图一致。
12. 打印 fuzzer 应使用的 `--mounts`（三个 TOP）。

**`--remount` 额外做：**

6. 不重建 ucov pool/broker、不重启 glusterd/volume；要求 glusterd active、volume
   `Started`、三个 brick Online；校验 ucov pool、broker、server ucov areas 和 client
   SHMS；检查 mountpoints。
7. 卸载旧 FUSE（允许 dead），等待旧 client 退出；用同样的 env/zero-timeout 选项
   重新挂载三个 FUSE；校验 mount 是同一 volume、FUSE FIFO/SHMS/16 个 client area。
8. 不执行 `bootstrap.py` 或 seed；完成后输出 remount complete。因为它只替换 client，
   如果后续校验失败或 FUSE 立刻又死，campaign 会按 mount failure/remount failure
   进入 recovery/`--rebootstrap`。

FIFO 是 pipe，不是持久队列：所有 fd 关闭后，未读 shmid 会被丢弃。
所以 `bootstrap.py` 不能只写 FIFO 后退出；server 侧必须由 broker 持有，
client 侧改用 `UCOV_SPEC_SHMS`。

`attribute-timeout`/`entry-timeout` 是 GlusterFS 用户态选项，不会出现在
`findmnt` / `/proc/mounts`；不要用 `findmnt` 判断。

### 8.4 setup 不做什么

```text
不创建 volume / brick
不设置 EIFuzz volume 参数
不安装/替换 libucov
不写 glusterd drop-in
不生成实际文件树
不生成 manifest
不创建 restore.conf
不启动 fuzzer
不做每轮 restore
--remount 不重启 glusterd/brick/broker、不重建 ucov pool
```

没有 `--seed-source` 时，setup **不会**创建 TOP 或填充 baseline。
`--rebootstrap` 做完后 ucov pool/broker 会重建，但 volume 本身和 volume options
不会被创建或改写。

`--rebootstrap` 会先 `stop glusterd`；如果 setup 在 stop 之后失败，glusterd
可能保持 stopped。重新跑 setup 或手动 create volume 前，先：

```bash
systemctl status glusterd --no-pager
sudo systemctl start glusterd
```

## 9. 手动铺 TOP

> 走 11.1 campaign 的 `--initial-seed-source` 时，campaign 的 initial setup 会
> 自动铺 TOP 和 baseline，不需要再执行本节；本节用于 standalone 或 setup 未带
> `--seed-source` 的情况。

如果 setup 没有用 `--seed-source`，挂载完成后手动铺：

```bash
sudo mkdir -p /mnt/gfsA/test_dfs_fuzzer

sudo rsync -a --numeric-ids --delete \
  /home/baseline/glusterfs/ \
  /mnt/gfsA/test_dfs_fuzzer/

sudo sync
```

确认三个 mount：

```bash
for m in /mnt/gfsA /mnt/gfsB /mnt/gfsC; do
  echo -n "$m: "
  find "$m/test_dfs_fuzzer" -type f | wc -l
done
```

三个文件数应一致。

首轮 `restore_glusterfs.sh` 也可以把 baseline 当作 prefill，但前提是
TOP 目录已经存在；建议首次直接铺好，避免启动时树为空。

## 10. 启动后验证

### 10.1 server role

```bash
for p in $(pgrep -x glusterd) $(pgrep -x glusterfsd) $(pgrep -x glustershd); do
  echo "== $p $(cat /proc/$p/comm)"
  tr '\0' '\n' < /proc/$p/environ | grep UCOV_ROLE=server || echo MISSING
done
```

三个 brick 都应该是 `UCOV_ROLE=server`。`glustershd` 如果由 glusterd 启动，
也应该继承；如果 shd 是独立 unit，单独检查。

`setup_glusterfs.py` 在启动后会检查 glusterd、3 个 brick，以及运行中的
`glustershd`：

- shd 不存在：warning，不失败；
- shd 存在但没有 `UCOV_ROLE=server`：失败；
- shd 存在但没有映射 `libucov`：warning，shd 的 server 覆盖为空。

所以如果 shd 是独立 unit，必须给该 unit 也加同样的
`Environment=UCOV_ROLE=server`。

### 10.2 FUSE

先触发一次 FUSE 请求，再检查 client area：

```bash
for m in /mnt/gfsA /mnt/gfsB /mnt/gfsC; do
  /usr/bin/stat "$m" >/dev/null
  ls -la "$m" >/dev/null
done

for p in $(pgrep -x glusterfs); do
  echo "== $p"
  tr '\0' '\n' < /proc/$p/environ | grep -E \
    'UCOV_SPEC_FIFO|UCOV_SPEC_SHMS'
  tr '\0' '\n' < /proc/$p/environ | grep UCOV_ROLE=server && echo BAD
  grep -c SYSV /proc/$p/maps
done
```

期望：

```text
UCOV_SPEC_FIFO=/root/shmID-tid-A / B / C
UCOV_SPEC_SHMS=<pool client 16 ids>
没有 UCOV_ROLE=server
每个 FUSE 16 个 SYSV
```

刚 mount 完、还没访问时，0 个 SYSV 是正常的；先 `stat`/`ls` 触发
`fuse_dispatch`，libucov 才会 attach。

brick 侧检查（至少一个 brick 的 `SYSV > 0`；setup 会对部分覆盖给
warning）：

```bash
for p in $(pgrep -x glusterfsd); do
  echo "== $p"
  tr '\0' '\n' < /proc/$p/environ | grep UCOV_ROLE=server
  grep -c SYSV /proc/$p/maps
done
```

server 覆盖全为 0 通常说明 broker 没运行或 `/root/areas` 没有持有者：

```bash
cat /run/horcrux-ucov-broker.pid
tail -n 50 /var/log/horcrux-ucov-broker.log
```

### 10.3 ucov pool

```bash
ls -l /root/areas /root/areas-collect \
      /root/shmID-tid-A /root/shmID-tid-B /root/shmID-tid-C

cat /run/horcrux-ucov-broker.pid
python3 -m json.tool /root/horcrux-ucov-pool.json
ipcs -m | grep 262144 | wc -l      # 期望 226

python3 - <<'PY'
import fcntl, os, struct, termios
for p in ("/root/areas", "/root/areas-collect"):
    fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
    n = struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD,
                                       b"\0\0\0\0"))[0]
    os.close(fd)
    print(p, n)
PY
```

`/root/areas` 有数据说明 broker 还持有 pipe；如果 210 个 server area 都已
被 brick 线程领取，这里可以是 0，不单独作为失败。判断 server 覆盖要看
brick 的 `SYSV`；FIFO 和 SYSV 都为 0 才说明 broker 没生效。

### 10.4 mount

```bash
for m in /mnt/gfsA /mnt/gfsB /mnt/gfsC; do
  findmnt -T "$m" -no TARGET,FSTYPE,SOURCE,OPTIONS
done
```

期望三个都是 `fuse.glusterfs` 或 `glusterfs`，且是同一个 volume。

## 11. 启动 fuzzer

### 11.1 72h 分段 campaign（推荐，`run_glusterfs_campaign.py`）

72h 运行不要直接手动循环 `dfsFuzzer.py`；使用 campaign runner。它负责：

- 6 分钟分段，段间正常 `setup_glusterfs.py --remount`；
- 段内非阻塞健康检查（`UCOV_SPEC_FIFO` + `/proc/self/mountinfo`）和 510s hard deadline；
- 每段记录 `campaign/campaign.jsonl`、更新 `campaign/campaign_state.json`；
- 段末读取 summary / ASan 日志 / guidance，按 bug、real ASan、hard timeout、
  `unhealthy`/`oracle_errors`、remount failure、startup consistency 拒绝
  （`startup_allowed=false`）等触发 recovery；
- recovery 路径：写 `campaign/recovery_pending.json` -> `setup_glusterfs.py --rebootstrap`
  -> 恢复初始树 -> same run-dir `--resume-feedback`；
- known 600s fiber ASan 只记录并 normal remount，不作为停止依据；完整决策和 flags 见
  [`GLUSTERFS_CAMPAIGN.md`](GLUSTERFS_CAMPAIGN.md)。

前提：

- 第 3～7 节的手动准备已完成：volume/options、Horcrux `libucov`、glusterd
  `UCOV_ROLE=server` drop-in、baseline、seed source、`restore.conf`、mountpoints；
- 准备 fuzzer config JSON（模板见 `GLUSTERFS_CAMPAIGN.md`；仓库内示例是
  `restore/gfs_campaign1.fuzzer.json`，复制到 `/root/gfs_campaign1.fuzzer.json`），
  其中 restore 脚本和 `restore.conf` 必须存在，并包含 `--dfs-type glusterfs
  --initial-tree generated --collect-feedback` 等实际采集参数。示例使用
  `--feedback-keep summary`（需要 `--dag-bin`，长跑节省磁盘）；需要保留 raw round 时
  再改成 `raw`；
- 使用一个全新的 run-dir；下面的 `--initial-*` 只用于首次启动；
- 首次/ucov pool 状态不确定时在首次命令中加 `--initial-reset-ucov`；
- 在 `tmux`/`screen`/systemd 中运行，避免 SSH 断开时 SIGHUP 触发 campaign 正常停止。

首次启动（示例）：

```bash
sudo mkdir -p /root/horcrux-runs/gfs_campaign1

sudo python3 /home/HorcruxSourceCode/run_glusterfs_campaign.py \
  --run-dir /root/horcrux-runs/gfs_campaign1 \
  --feedback-dir /root/horcrux-runs/gfs_campaign1 \
  --mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC \
  --top-marker test_dfs_fuzzer \
  --fuzzer-config /root/gfs_campaign1.fuzzer.json \
  --setup-server "$BRICK_HOST" \
  --setup-volume horcrux-test-volume \
  --segment-sec 6m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 510 \
  --initial-rebootstrap \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

这条命令会自己执行 initial `setup_glusterfs.py --rebootstrap` + seed，然后开始分段；
不要再手动跑第 8 节 setup 或手动铺 TOP。`--initial-rebootstrap` 要求 run-dir/
feedback-dir 里还没有 feedback/guidance 状态；旧 run-dir 不能加。

运行中只看 campaign 日志/状态，不要同时启动第二个 fuzzer：

```bash
tail -f /root/horcrux-runs/gfs_campaign1/campaign/campaign.log
cat /root/horcrux-runs/gfs_campaign1/campaign/campaign_state.json
```

停止后恢复使用同一 run-dir/config/mounts，**去掉所有 `--initial-*`**：

```bash
sudo python3 /home/HorcruxSourceCode/run_glusterfs_campaign.py \
  --run-dir /root/horcrux-runs/gfs_campaign1 \
  --feedback-dir /root/horcrux-runs/gfs_campaign1 \
  --mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC \
  --top-marker test_dfs_fuzzer \
  --fuzzer-config /root/gfs_campaign1.fuzzer.json \
  --setup-server "$BRICK_HOST" \
  --setup-volume horcrux-test-volume \
  --segment-sec 6m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 510
```

恢复时 campaign 先处理 `campaign/recovery_pending.json`（若有），否则正常
`--remount`；VM 重启导致 broker/ucov 未起来时，remount 失败会自动进入 recovery
（`--rebootstrap` + tree restore）。fuzzer config 没有 `--restore-cmd`/`--restore-conf`
时，必须在恢复启动中加 `--recovery-seed-source /home/HorcruxSourceCode/shared`。
不要手动恢复 mount 后再单独跑 `dfsFuzzer.py`，否则会绕过 campaign 的 state/pending。

### 11.2 直接运行 `dfsFuzzer.py`（仅短跑/调试）

> 本节是 standalone 调试流程：不会自动分段、不会自动 remount、不会自动 recovery。
> 72h 运行请用 11.1。

#### Run dir 准备

run dir 放在 VM 根盘的大目录，推荐 `/root/horcrux-runs/<campaign>`。
不要放 `/mnt/gfsA/B/C`、`/root/horcrux-bricks` 或
`/home/baseline/glusterfs`。

空目录可以直接用，fuzzer 会自己创建；复用旧目录必须加
`--resume-feedback`，否则会被 guard 拒绝。每个 campaign 用一个新子目录。

45G 根盘（实际可用空间以 `df` 为准）同时放 OS、3 个 brick、baseline 和
run dir；长跑建议按第 12 节用 `--feedback-keep summary`，并定期 `df -h`。

fuzzer 的 `--mounts` 必须是 TOP：

```bash
sudo mkdir -p /root/horcrux-runs/gfs_campaign1

sudo python3 /home/HorcruxSourceCode/dfsFuzzer.py \
  --dfs-type glusterfs \
  --mounts /mnt/gfsA/test_dfs_fuzzer \
           /mnt/gfsB/test_dfs_fuzzer \
           /mnt/gfsC/test_dfs_fuzzer \
  --run-dir /root/horcrux-runs/gfs_campaign1 \
  --initial-tree generated \
  --duration 5m \
  --seed 1 \
  --restore-cmd 'bash /home/HorcruxSourceCode/restore/restore_glusterfs.sh' \
  --restore-conf /home/HorcruxSourceCode/restore/restore.conf
```

上面只传了 `--run-dir`；feedback root 默认就是它。要开 feedback 时，按第 12
节加 `--collect-feedback` 等参数。

不要用：

```text
--mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC
```

原因：

- fuzzer 的 cleanup guard 要求每个 mount 路径包含 `test_dfs_fuzzer`；
- `restore_glusterfs.sh` 默认把第一个 mount 当 TOP，传挂载根可能清空整个
  volume 根。

`--initial-tree generated` 会扫描实际 TOP，要求 TOP 非空。Horcrux Python
fuzzer 不读 `shared.file` 等 manifest。

### 11.3 直接运行 `dfsFuzzer.py` 的 resume（仅 standalone 调试）

> 72h campaign 的 resume 见 11.1，campaign 会自动处理 pending recovery、remount、
> rebootstrap 和恢复树，不需要按本节手动操作。

崩溃后先把 GlusterFS mount / TOP / ucov 恢复到和上次 run 一致的状态，再启动
fuzzer。standalone resume 只负责接统计，不负责 remount、bootstrap 或修 TOP；
如果 crash 后 mount/ucov 已经没了，先按第 4-8 节恢复环境。

#### 先分清两个目录

| 目录 | 里面有什么 | 作用 |
|---|---|---|
| `--run-dir` | `config.json`、`seed_tree.json`、`summary.json`、`driver.log`、`consistency.csv`、`diagnostics.csv`、`bugs/` | 审计、结果、bug 签名 |
| feedback root（`--feedback-dir`；未设置时就是 `--run-dir`） | `feedback_state.jsonl`、`coverage.csv`、`dag.csv`、`manager.log`、`feedback_diags.jsonl`、`collector_failures.jsonl`、`feedback/`、`feedback_tmp/` | 反馈统计和 resume 状态 |

- 只续 coverage/DAG/manager.log：至少 feedback root 要相同。
- 要完整接续 consistency/diagnostics/bug signature/summary：`--run-dir`
  也要相同。
- 只给 `--feedback-dir` 不给 `--run-dir`：run-dir 会新建，反馈统计连续，
  但 run-dir 产物不连续。
- 如果上次设了单独的 `--feedback-dir`，这次 `--run-dir` 和 `--feedback-dir`
  都要填回原值。
- 最省事：`--run-dir` 和 `--feedback-dir` 都指向上次同一个目录。
- 如果上次没单独设 `--feedback-dir`，这次只传原来的 `--run-dir` 就行，
  feedback root 默认就是它。

`feedback_state.jsonl` 是 resume 的状态来源。正常 `close()` 会从 journal
reconcile `coverage.csv`/`dag.csv`；崩溃后由 resume 自动补缺失行。feedback
root 已有 state、CSV、日志或 raw round 时，不带 `--resume-feedback` 会拒绝
启动；新 campaign 请换新目录。

#### 必须一致

```text
[ ] --dfs-type 相同
[ ] --mounts 相同，顺序和 TOP 字符串都一致（state 会校验）
[ ] 同一套 DFS / libucov / FUSE / horcrux-dag build
[ ] 同一个 GlusterFS volume
[ ] feedback_state.jsonl 存在且非空
[ ] mount / TOP / ucov 已恢复；TOP 与旧 run 的 seed_tree/起始状态一致
[ ] 输出目录仍在本地盘、不在 GlusterFS mount / brick / baseline 内
[ ] 已备份旧 config.json / seed_tree.json / summary.json
```

build/volume 代码不会自动校验，需要人工保证。coverage PC 是地址相关的，
重建后 resume 会把旧 PC 和新 PC 混在一起。

#### 命令模板

```bash
sudo python3 /home/HorcruxSourceCode/dfsFuzzer.py \
  --dfs-type glusterfs \
  --mounts /mnt/gfsA/test_dfs_fuzzer \
           /mnt/gfsB/test_dfs_fuzzer \
           /mnt/gfsC/test_dfs_fuzzer \
  --run-dir /root/horcrux-runs/gfs_campaign1 \
  --feedback-dir /root/horcrux-runs/gfs_campaign1 \
  --collect-feedback \
  --resume-feedback \
  --initial-tree generated \
  --seed <old-seed> \
  --restore-cmd 'bash /home/HorcruxSourceCode/restore/restore_glusterfs.sh' \
  --restore-conf /home/HorcruxSourceCode/restore/restore.conf \
  ...
```

`--seed`、`--restore-cmd`、`--restore-conf`、`--duration` 等非 feedback 参数
按上次的 run 补齐；`--trace-bin`、`--trace-bpf`、`--glusterfs-fuse-so` 等
feedback 采集参数也要按上次补齐，否则新轮次可能没有对应的 coverage/DAG。
不要只抄 `--resume-feedback` 这一行。不传 `--seed` 会按当前时间生成新 seed；
旧 seed 可以在旧 `summary.json` 的 `seed` 字段里找到（所以 resume 前先备份）。

上次用 `--feedback-keep summary` 的话，这次继续带：

```bash
--feedback-keep summary \
--dag-bin /home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag/horcrux-dag
```

#### CLI 前提

```text
--resume-feedback 必须同时有 --collect-feedback
--resume-feedback 必须显式给 --run-dir 或 --feedback-dir；不会自动猜上次目录
--feedback-keep summary 必须带 --dag-bin
```

`--dry-run` 只打印配置，不会加载 `feedback_state.jsonl` 或 replay CSV；真正验证
resume 要启动一次。

#### 会覆盖 / 会追加什么

同一个 run-dir resume 会覆盖：

```text
config.json
seed_tree.json
summary.json
```

会追加（run-dir）：

```text
driver.log
consistency.csv / diagnostics.csv（同 run-dir 且文件非空时追加）
```

会追加（feedback root）：

```text
manager.log
coverage.csv / dag.csv
feedback_state.jsonl
feedback_diags.jsonl（有诊断时追加）
```

resume 前先把旧 run 的 `config.json` / `seed_tree.json` / `summary.json` 复制
一份；即使 resume 在 startup consistency 阶段失败，也可能已经写入了新的
config/seed_tree/summary。

#### 恢复什么 / 不恢复什么

恢复：

```text
coverage/DAG 累计集合和计数
round 编号
manager.log 的 executed/bugs
summary 的 coverage/DAG/rounds/bugs 累计字段
```

不恢复：

```text
command map / RNG / corpus / 搜索轨迹
上一进程的 elapsed
不会重新执行已经 journal 的 round
```

`--seed` 可以不同；即使 seed 相同，resume 也不是原来的搜索轨迹
（command map/RNG/corpus 不恢复）。想保持原 seed 的起点，把 `--seed` 也带上。

#### `--max-iterations` / `--duration`

```text
--max-iterations 是累计 round 边界，不是本次额外轮数。
最后一个已 journal 的 round 之后、崩溃之前的纯 pre-execution skip 不会记录，
所以边界可能略有偏差。

--duration 是本次进程的时长，不累计。
```

#### 重启后检查

```text
[ ] feedback_state.jsonl 继续增长
[ ] coverage.csv / dag.csv 最后 iteration 继续
[ ] manager.log 的 executed/cliCover/srvCover/bugs 从旧值继续，不是从 0
[ ] summary.json 有 resumed=true / resume_from_round / prior_rounds_executed
[ ] feedback_diags.jsonl 里如果有 "resume CSV replay"，说明补了 CSV 行
[ ] 只有一个 fuzzer 在跑
```

#### 常见失败

| 现象 | 原因 | 处理 |
|---|---|---|
| `feedback state not found` | 目录不对 / state 被删 | 找回旧目录；没有就新 run |
| `feedback state is empty` | state 0 字节 | 用新目录 |
| `mounts do not match` | `--mounts` 顺序或 TOP 变了 | 用回原参数 |
| `feedback state already exists` | 旧目录没加 `--resume-feedback` | 加 `--resume-feedback` 或换新目录 |
| `leftover feedback artifacts without feedback_state.jsonl` | 旧目录有 CSV/日志/raw，但 state 丢了 | 找回 state，或换新目录 |
| `--resume-feedback requires --run-dir or --feedback-dir` | 没显式给目录 | 补目录参数 |
| `--feedback-keep summary requires --dag-bin` | summary 模式没带 dag-bin | 补 `--dag-bin` |
| state 停止增长 | 磁盘/权限/state append 失败 | 看 `driver.log` / `feedback_diags.jsonl` |

#### 已知限制

```text
- crash 正好发生在 state append 时，该轮 coverage/DAG 可能缺失；
  raw round 不会自动 re-ingest。
- 旧 journal（d5f4ea9/d46d0e3 格式）能恢复累计统计；
  d46d0e3 的 coverage 行可补，DAG 行不补；d5f4ea9 两类都不补。
- feedback_state.jsonl 是 append-only，会随轮数增长；不会自动 compact。
- 同一个 feedback root 没有锁文件，不要同时跑两个 fuzzer。
```

## 12. Feedback 模式

### 12.1 最小 ucov smoke

只看 `cliCover` / `srvCover` 和 `manager.log`：

```bash
--collect-feedback
# 不传 --dag-bin，也不传 --trace-bin/--trace-bpf
```

结果：

```text
coverage.csv
manager.log
feedback/round-* 原始数据（默认 --feedback-keep raw）
没有 dag.csv
```

### 12.2 summary 模式

只保留汇总 CSV/日志，成功轮次删除 raw round：

```bash
--collect-feedback \
--feedback-keep summary \
--dag-bin /home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag/horcrux-dag
```

`--feedback-keep summary` **要求 `--dag-bin`**；否则 fuzzer 启动时报错：

```text
--feedback-keep summary requires --dag-bin
```

summary 模式保留：

```text
coverage.csv
dag.csv
manager.log
feedback_diags.jsonl
```

成功轮次的 `feedback/round-*` 会在 raw、coverage、DAG 都成功后删除；失败轮次
保留 raw 供诊断。

### 12.3 编译 Go DAG helper

需要 Go 1.22 或更高版本（`dag_baseline/go.mod` 声明 `go 1.22`）。先确认：

```bash
go version
```

如果没有 Go 或版本低于 1.22，请先从 <https://go.dev/dl/> 安装。然后编译：

```bash
cd /home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag

CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -o horcrux-dag .
```

生成 `dag_baseline/cmd/horcrux-dag/horcrux-dag`。Go helper 可以跨平台编译，
产物是静态 Go 二进制，不受镜像 glibc 版本影响。

### 12.4 完整事件 DAG：再加 BPF tracer

summary 模式不强制 BPF tracer。如果不传 `--trace-bin`，DAG helper 会看到空
event stream，`dag.csv` 里主要是 call/fsMd 诊断，没有真正的事件 pair。

要采集 GlusterFS 事件级 DAG，需要在 VM/focal 里编译：

```bash
sudo apt-get update
sudo apt-get install -y clang libbpf-dev libelf-dev zlib1g-dev \
  build-essential

cd /home/HorcruxSourceCode/native
make bpf
make gfs
```

生成：

```text
native/bpf/glusterfs_nfs/glusterfs_trace.bpf.o
native/trace/horcrux-trace-gfs
```

然后 fuzzer 加：

```bash
--trace-bin /home/HorcruxSourceCode/native/trace/horcrux-trace-gfs
--trace-bpf /home/HorcruxSourceCode/native/bpf/glusterfs_nfs/glusterfs_trace.bpf.o
--glusterfs-fuse-so /usr/local/lib/glusterfs/11dev/xlator/mount/fuse.so
```

`fuse.so` 路径以镜像实际版本为准：

```bash
find /usr/local/lib/glusterfs -name fuse.so
```

`--server-cov-bin` 是 NFS server 的远程 KCOV collector，GlusterFS 不需要。

### 12.5 Feedback 模式对照

| 模式 | 必需组件 | 产物 |
|---|---|---|
| 最小 ucov | `libucov` + bootstrap | `coverage.csv`、`manager.log`、raw rounds |
| summary | + `horcrux-dag` | `coverage.csv`、`dag.csv`、`manager.log`、`feedback_diags.jsonl` |
| 完整事件 DAG | + `horcrux-trace-gfs` + BPF object + `fuse.so` | 上述产物 + 事件级 DAG |

## 13. EIFuzz 原版脚本的关系

`src/dfs-config/glusterfs/glusterfs-config.sh` 和
`glusterfs-node-up.sh` 是 EIFuzz 多 VM 3-3 方案：

```text
3 server VM + 3 client VM
peer probe
volume test-volume
/root/glusterfs-client
```

Horcrux 单机使用：

```text
1 glusterd + 3 本地 brick
3 FUSE mount
setup_glusterfs.py
restore_glusterfs.sh
```

原版脚本只作参考，不是单机启动路径：

- `glusterfs-config.sh` 会创建/启动 `test-volume`、probe 多个 server、挂载单个
  client；不处理单机 3 个 FUSE、`UCOV_SPEC_SHMS` 和 server broker。
- `glusterfs-node-up.sh` 会 remount `/root/glusterfs-client`；正常 restore
  不能 remount。
- `glusterfs-node-down.sh` 只在 failure/crash 场景使用，normal restore 不调用。

## 14. 常见错误

| 错误 | 原因 | 处理 |
|---|---|---|
| `libucov ... missing UCOV_ROLE/UCOV_SPEC_FIFO/UCOV_SPEC_SHMS` | 还是旧版/EIFuzz 原版库 | 在 focal 环境重编并替换 |
| `GLIBC_2.34 not found` | host 2.35 编的库放进 2.31 镜像 | 用 focal 容器/VM 重编 |
| `Connection failed. Please check if gluster daemon is operational.` | glusterd 没启动，或 `setup --rebootstrap` 停掉后失败 | `systemctl status glusterd`；`systemctl start glusterd`；`journalctl -u glusterd -n 100 --no-pager` |
| `required command not found in PATH: glusterfs` | PATH 缺少 `/usr/local/sbin` | `export PATH=/usr/local/sbin:$PATH` |
| `mountpoint is not empty and is not mounted` | `/mnt/gfsA` 里有文件或提前建了 `test_dfs_fuzzer` | 清空本地目录或删除；只保留空挂载根 |
| `seed source and baseline must be separate paths` | `--seed-source` 和 baseline 相同 | 用 `shared/` 或复制一份 seed |
| `--feedback-keep summary requires --dag-bin` | summary 模式没编/没传 DAG | 编译 `horcrux-dag`，传 `--dag-bin` |
| `initial tree is empty` | TOP 没铺 | setup `--seed-source` 或手动 rsync baseline |
| `cleanup refused ... test_dfs_fuzzer` | fuzzer `--mounts` 用了挂载根 | 改成三个 TOP |
| 刚 mount 后 FUSE `SYSV=0` | 还没有 FUSE 请求，libucov 是 lazy attach | 先 `stat`/`ls` mount；不要把它当最终状态 |
| `FUSE client ... has no process with 16 ucov client areas` | `UCOV_SPEC_SHMS` 没传、旧 `libucov`、mount 不在同一 volume | 确认 mount env 有 `UCOV_SPEC_SHMS`；重跑 rebootstrap；检查 `strings libucov.so` |
| FUSE 的 SYSV 不是 16 | 旧 mount/库不对/SHMS id 不对 | 重跑 rebootstrap，确认 `UCOV_SPEC_SHMS` 与 pool `client` 一致 |
| `server ucov areas are empty` | broker 没运行，或 `/root/areas` 没有持有者 | `cat /run/horcrux-ucov-broker.pid`；`tail /var/log/horcrux-ucov-broker.log`；重跑 rebootstrap |
| `ucov broker did not become ready` | 旧 broker/pidfile、FIFO 缺失、pool JSON 不对 | 停旧 broker，检查 `/run/horcrux-ucov-broker.pid` 和 broker 日志 |
| `multiple ucov brokers are running` | pidfile 丢失或手工启动了两个 broker | `pgrep -af broker.py`；全部停掉后重跑 `--rebootstrap` |
| brick 没有 `UCOV_ROLE=server` | drop-in 未生效或 brick 不是 glusterd 启动 | `daemon-reload`，重启 glusterd，检查 brick 单位 |
| `glusterfsd/brick/shd processes are still running` | volume 没先停，或 brick 没跟 glusterd 退出 | 新脚本会自动 `volume stop` + TERM/KILL；旧脚本手工 `systemctl start glusterd` -> `gluster volume stop <volume> force --mode=script` -> `systemctl stop glusterd` -> `pkill -TERM/-KILL -x glusterfsd/glustershd` |
| `TOP ... missing zero-timeout mount options` | `findmnt` 不显示 GlusterFS 用户态 timeout（旧版 setup 误报） | 更新 `setup_glusterfs.py`；不要用 findmnt 判断 |
| `option : performance.md-cache does not exist` | 11dev 没注册 md-cache 开关；EIFuzz 原配置遗留 | 可忽略（`stat-prefetch off` 已移除 md-cache）；需要显式控制时用 `performance.md-cache-timeout 0` |
| `--initial-rebootstrap requires a fresh run-dir/feedback-dir` | 旧 run-dir/feedback-dir 已有 feedback 或 guidance 状态 | 首次用全新目录；resume 去掉所有 `--initial-*` |
| `fuzzer config --top-marker ... does not match campaign` | fuzzer config 的 `--top-marker` 与 campaign 不同 | 去掉 config 中的 `--top-marker` 或改成与 campaign 一致 |
| `recovery requires --recovery-seed-source...` | 启动时没有 seed source/restore-cmd | 在 fuzzer config 加 `--restore-cmd`/`--restore-conf`，或加 `--recovery-seed-source /home/HorcruxSourceCode/shared` |
| campaign 卡在重复 recovery / 到 limits 退出 | state/pending、setup 日志、ucov/broker 或 D 状态 | 看 `campaign/campaign_state.json`、`campaign/recovery_pending.json`、`campaign/campaign.jsonl`、`campaign/setup-rebootstrap.log`；D 状态需人工/reboot 处理 |
| `failed to stop existing FUSE clients` / `force_stop_fuse_clients` 超时 | old FUSE client 可能不可杀或处于 D 状态 | 检查 `/proc/<pid>/stat` 状态；D 状态超时只能按 recovery failure 停止并保留现场，通常需要 VM reboot |
| campaign 第一段就 `unhealthy` 后直接 recovery | setup 完成后的 `_mounts_healthy` 失败（不是段内 soft-remount 分支） | 看 `campaign/segment-*.fuzzer.log` 和 setup 日志；确认 FUSE FIFO/SHMS、broker、mountinfo 正常 |
| known ASan 被记录但继续，real ASan 触发 recovery | known 600s fiber CHECK 是 infra；real ASan 是 finding | 看 `campaign/campaign.jsonl` 的 `asan`、`recovery/asan-*` 副本和 daemon log；不要仅凭 known 手动停 campaign |
| startup consistency 被拒绝后自动 recovery/重试 | `startup_allowed=false` 不再直接退出 5；首次写 `startup_inconsistent`，恢复后仍失败写 `recovery_startup` | 看 `campaign/recovery/startup-*`、`startup_diff.txt`、`campaign/campaign.jsonl`、`campaign/campaign_state.json`；达到恢复上限时保留 pending 和现场 |

如果同时看到：

```text
execvp hook
destr_fn: before unspec_area == NULL, shmid 0 ...
```

那是 `libucov` 的调试输出，不是 glusterd 连接失败的原因；先查
`glusterd` 状态和日志。

## 15. 启动前检查清单

> 走 11.1 campaign 首次启动时，下面的 setup/ucov/FUSE 项由 campaign 的
> `--initial-rebootstrap` 自动完成；如果刚重启 VM 尚未执行 setup，broker/FUSE
> 项此时不需要预先存在。已有环境或 standalone 启动前逐项检查。

```text
[ ] 创建 volume 前 glusterd 已运行
[ ] volume 存在、Replicate、1 x 3、3 brick Online
[ ] EIFuzz 对齐 volume 参数已设置
[ ] setup 后抽查 volume options 仍在
[ ] Horcrux libucov 已编译/替换，ldd 能看到
[ ] libucov 有 UCOV_SPEC_SHMS 标记（新 client hand-off）
[ ] glusterd unit 有 UCOV_ROLE=server
[ ] pkill 可用（rebootstrap 清理残留 brick/shd）
[ ] setup 已执行/standalone 时：ucov broker 在运行（/run/horcrux-ucov-broker.pid）
[ ] setup 已执行/standalone 时：至少一个 brick 的 SYSV > 0
[ ] setup 已执行/standalone 时：每个 FUSE 的 UCOV_SPEC_SHMS 与 pool client 一致、SYSV=16
[ ] baseline 没有 shared/ 这一层
[ ] /mnt/gfsA/B/C 是空目录或已正确挂载
[ ] 没有提前放 test_dfs_fuzzer
[ ] restore.conf 的 GLUSTER_BASELINE/GLUSTER_TOP_OVERRIDE 正确
[ ] 没有 dfsFuzzer.py 在跑
[ ] 如果开了 summary，horcrux-dag 已编译
[ ] 如果要事件 DAG，horcrux-trace-gfs 和 BPF object 已编译
[ ] fuzzer --mounts 使用 TOP，不是挂载根
[ ] 如果直接跑 dfsFuzzer（standalone，仅短跑/调试）：按 11.2/11.3 检查
[ ] 如果跑 72h campaign：已准备 fuzzer config JSON（restore-cmd/conf 存在）
[ ] 如果跑 72h campaign：使用全新 run-dir；首次加 --initial-rebootstrap + --initial-seed-source；resume 不加 --initial-*
[ ] 如果跑 campaign：在 tmux/screen/systemd 中运行；没有旧 dfsFuzzer.py/run_glusterfs_campaign.py
[ ] 如果跑 campaign：campaign/recovery_pending.json、campaign_state.json、campaign.log 路径已确认
[ ] 如果要 resume campaign：run-dir/feedback-dir 相同；fuzzer config 有 restore-cmd/conf 或提供 --recovery-seed-source
```
