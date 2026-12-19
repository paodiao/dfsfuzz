# Horcrux NFS host-side VM watchdog

> 状态：设计/操作约定（docs-first；`scripts/horcrux_vm_watchdog.py` 实现尚未落地）。
> 最后核对：2026-12-19。
> 相关文档：[`../HorcruxSourceCode/restore/NFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/NFS_CAMPAIGN.md)、
> [`../HorcruxSourceCode/restore/README.md`](../HorcruxSourceCode/restore/README.md)、
> [`README.md`](README.md)。

## 1. 目标与边界

本工具运行在 **Ubuntu host**，监控一台运行 NFS Horcrux campaign 的 QEMU
虚拟机，只负责 VM 级崩溃看护：

1. 周期判断 VM 是否已经死了（kernel panic、内核死锁、QEMU 退出等），
   只依据 QEMU PID 和 SSH 探测；
2. VM 死亡后只终止该 VM 的 QEMU 进程，保留本轮 serial 日志；
3. 用同一配置重新启动 VM；
4. 等 SSH 就绪后，在 VM 内执行崩溃恢复流程并续跑原有 campaign：
   - 启动 NFS 服务；
   - 有 `recovery_pending.json` 时让 campaign 自己 recovery；
   - 没有 pending 时执行 `restore_nfs.sh` + `setup_nfs.py --remount`；
   - 使用同一 run-dir/feedback-dir 启动 resume campaign（不带 `--initial-*`）；
5. 恢复启动完成后返回纯 VM 存活监控，不跟踪 campaign 进度。

边界：

- 每台 VM 一份独立配置文件、一个独立 watchdog 进程；
- 不全局 `pkill qemu`，不按模糊名字操作其他并行 VM；
- 不在 VM 内运行 watchdog 主循环（VM 死了还能由 host 重启它）；
- 正常监控期间只检查 QEMU PID 与 SSH 存活，不检查 Horcrux campaign
  的进程、轮次、coverage/DAG/feedback、checkpoint 或是否完成；
- 只有当 VM 判死时才干预；VM 存活时由 campaign 自己负责运行、stall /
  hard-timeout / pending recovery 和正常完成；
- VM 存活但 `run_nfs_campaign.py` 退出或卡住时，watchdog 不重启 VM、
  不自动续跑 campaign，由 campaign 自身机制或人工排查；
- 不替代 campaign 自己的 recovery 逻辑；host 只在 VM 崩溃重启后调用
  恢复脚本拉起 resume。

## 2. 前置条件

### Host 侧

- Ubuntu host，root 权限运行（QEMU 需要 KVM/bridge/tap 权限）；
- Python 3；
- `sshpass`（VM 使用 root 密码 SSH 时）：
  ```bash
  which sshpass || sudo apt-get install -y sshpass
  ```
- 每台 VM 有各自独立的：
  - qcow2 镜像路径；
  - QEMU `-name`；
  - monitor socket 端口；
  - MAC 地址和 IP；
  - pid 文件和 lock 文件；
  - serial/QEMU 日志目录。

### VM 内

- `/home/HorcruxSourceCode` 中已有 runner/restore 脚本；
- `/root/nfs_campaign1.fuzzer.json`（或 watchdog 配置指定的路径）；
- `/home/HorcruxSourceCode/restore/restore.conf` 已配置：
  ```bash
  NFS_SERVER="local"
  NFS_EXPORT_TOP="/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer"
  NFS_BASELINE="/home/baseline/nfs"
  TOP_GUARD_MARKER="test_dfs_fuzzer"
  ```
- NFS 首次环境已按 `NFS_CAMPAIGN.md` 准备；
- 内核启动参数包含 `console=ttyS0`（当前 QEMU 命令已有），否则串口
  panic/deadlock 日志抓不到。

## 3. QEMU 启动模板

使用 `serial file` 代替 `-serial stdio`，这样 watchdog 脱离终端启动
VM 时也能把串口日志落到每个 VM 自己的日志目录：

```text
qemu-system-x86_64
  -m 8192 -smp 8
  -chardev socket,id=SOCKSYZ,server=on,wait=off,host=localhost,port=<UNIQUE_PORT>
  -mon chardev=SOCKSYZ,mode=control
  -display none
  -serial file:{serial_log}
  -name <UNIQUE_QEMU_NAME>
  -device virtio-rng-pci
  -enable-kvm -cpu host,migratable=off
  -netdev bridge,id=<UNIQUE_NETDEV_ID>
  -device virtio-net,netdev=<UNIQUE_NETDEV_ID>,mac=<UNIQUE_MAC>
  -hda {image}
  -kernel bzImage
  -append "root=/dev/sda console=ttyS0 net.ifnames=0 ip=<VM_IP>:::::eth0:off nokaslr"
```

说明：

- `launch_argv` 中不写 `sudo`；由 root 运行 watchdog，直接启动 QEMU；
- `{image}` 替换为该 VM 的绝对 qcow2 路径；
- `{serial_log}` 每次启动替换为新的带时间戳文件，例如：
  ```text
  /home/user/trixie/nfs_image/logs/nfs-vm2/serial-20261219-153000.log
  ```
- QEMU stdout/stderr 另写到 `qemu-20261219-153000.log`，用于捕获 QEMU
  自身错误；
- 不要使用 `-snapshot`，否则 VM 重启/退出会丢弃这次运行写在根盘上的
  campaign 结果；当前 NFS 运行使用正常持久化磁盘；
- 首次启动也使用这个模板，不要用旧的 `-serial stdio`，否则第一次崩溃的
  panic 日志只存在于终端滚屏里；
- monitor socket 端口、QEMU name、MAC/IP、image 路径每台 VM 必须唯一。

## 4. 单 VM 配置示例

配置 JSON 文件建议 `chmod 600`。密码通过 `SSHPASS` 环境变量传给
`sshpass -e`，不写入 watchdog 日志。

```json
{
  "name": "nfs-vm2",
  "host_log_dir": "/home/user/horcrux-vm-watchdog/nfs-vm2",
  "qemu": {
    "workdir": "/home/user/trixie/nfs_image",
    "image": "/home/user/trixie/nfs_image/vm2/stretch_horcrux.qcow2",
    "pid_file": "/run/horcrux-nfs-vm2.pid",
    "serial_log_dir": "/home/user/trixie/nfs_image/logs/nfs-vm2",
    "launch_argv": [
      "qemu-system-x86_64",
      "-m", "8192",
      "-smp", "8",
      "-chardev", "socket,id=SOCKSYZ,server=on,wait=off,host=localhost,port=26499",
      "-mon", "chardev=SOCKSYZ,mode=control",
      "-display", "none",
      "-serial", "file:{serial_log}",
      "-name", "VM-2",
      "-device", "virtio-rng-pci",
      "-enable-kvm",
      "-cpu", "host,migratable=off",
      "-netdev", "bridge,id=hn60",
      "-device", "virtio-net,netdev=hn60,mac=e6:c8:ff:09:76:3c",
      "-hda", "{image}",
      "-kernel", "bzImage",
      "-append", "root=/dev/sda console=ttyS0 net.ifnames=0 ip=192.168.0.60:::::eth0:off nokaslr"
    ]
  },
  "ssh": {
    "host": "192.168.0.60",
    "port": 22,
    "user": "root",
    "password": "<VM_ROOT_PASSWORD>",
    "options": [
      "-o", "StrictHostKeyChecking=no",
      "-o", "UserKnownHostsFile=/dev/null",
      "-o", "ConnectTimeout=5",
      "-o", "ServerAliveInterval=2",
      "-o", "ServerAliveCountMax=2"
    ]
  },
  "campaign": {
    "run_dir": "/mnt/tbdisk/horcrux-runs/nfs_campaign1",
    "feedback_dir": "/mnt/tbdisk/horcrux-runs/nfs_campaign1",
    "fuzzer_config": "/root/nfs_campaign1.fuzzer.json",
    "mounts": ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"],
    "server_ips": ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
    "hostnames": ["nfsA", "nfsB", "nfsC"],
    "export_top": "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer",
    "baseline": "/home/baseline/nfs",
    "top_marker": "test_dfs_fuzzer",
    "mount_opts": "vers=4.2,timeo=1,retrans=1,soft",
    "segment_sec": "10m",
    "total_fuzz_sec": "72h",
    "hard_mount_age_sec": 720,
    "stall_timeout_sec": 420,
    "fuzz_checkpoint_interval_sec": 10
  },
  "probe": {
    "interval_sec": 60,
    "timeout_sec": 8,
    "failure_threshold": 3,
    "boot_timeout_sec": 120
  }
}
```

多台 VM 时复制配置，至少改：

```text
name
qemu.image
qemu.pid_file
qemu.serial_log_dir
qemu.launch_argv 中的 monitor port / -name / netdev id / mac / IP
ssh.host
host_log_dir
campaign.run_dir / feedback_dir（如每台不同）
```

每台 VM 使用独立 qcow2 路径是强制的，不能两台 VM 共用同一个镜像文件。

`campaign` 字段只用于 VM 崩溃重启后的恢复与 resume 启动，不用于正常监控
期间的 Horcrux 状态检查。

## 5. 使用流程

### 5.1 首次启动 VM

用统一启动模板（或实现后提供的 `--launch-vm-only`）启动 VM，确保
serial log 和 pid 文件落到配置路径：

```bash
sudo python3 /path/to/scripts/horcrux_vm_watchdog.py \
  --config /etc/horcrux-vm-watchdog/nfs-vm2.json \
  --launch-vm-only
```

该命令只启动 QEMU 并打印：

```text
pid=<qemu pid>
serial_log=<新的 serial log 路径>
qemu_log=<QEMU stdout/stderr 路径>
```

随后手动通过 SSH 登录 VM，按 `NFS_CAMPAIGN.md` 首次启动 campaign：

```bash
sudo python3 /home/HorcruxSourceCode/run_nfs_campaign.py \
  --run-dir /mnt/tbdisk/horcrux-runs/nfs_campaign1 \
  --feedback-dir /mnt/tbdisk/horcrux-runs/nfs_campaign1 \
  --mounts /mnt/nfsA /mnt/nfsB /mnt/nfsC \
  --top-marker test_dfs_fuzzer \
  --fuzzer-config /root/nfs_campaign1.fuzzer.json \
  --setup-server-ips 127.0.0.2 127.0.0.3 127.0.0.4 \
  --setup-hostnames nfsA nfsB nfsC \
  --setup-export-top /mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer \
  --setup-baseline /home/baseline/nfs \
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 420 \
  --fuzz-checkpoint-interval-sec 10 \
  --initial-setup \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

### 5.2 启动 host watchdog

在 host 的 tmux/systemd 中运行：

```bash
sudo python3 /path/to/scripts/horcrux_vm_watchdog.py \
  --config /etc/horcrux-vm-watchdog/nfs-vm2.json
```

watchdog 接管监控；首次手动启动的 VM 通过 image 路径和 QEMU 命令行匹配
PID。

### 5.3 正常完成与停止

watchdog 不检测 campaign 是否完成，也不会因 campaign 达到
`total_fuzz_sec` 自动退出。只要 VM 存活（QEMU PID 匹配且 SSH 探测成功），
watchdog 就继续按探测间隔检查，不干预 VM 内的 Horcrux 运行。

campaign 正常结束后，由人工按 `NFS_CAMPAIGN.md` 核对结果并停止
watchdog（`SIGINT`/`SIGTERM`）。watchdog 自身在收到停止信号、致命配置/
隔离错误，或重启/恢复连续失败达到约定上限时退出。

## 6. 检测与重启逻辑

每 `probe.interval_sec`（默认 60s，不必做到秒级）：

1. 读取/验证 QEMU PID：
   - PID 存在且 `/proc/<pid>/cmdline` 匹配配置的 `image`；
   - 如果 PIDs 不存在或 cmdline 不匹配 -> VM dead；
2. SSH 探测：
   ```text
   timeout 8s sshpass -e ssh -i/-p ... root@<vm_ip> 'cat /proc/uptime'
   ```
   - 密码通过 `SSHPASS` 环境变量传入；
   - host 侧 `subprocess` 超时 `probe.timeout_sec`；
   - 连续 `probe.failure_threshold`（默认 3）次失败 -> VM dead；
   - 一旦成功，失败计数清零；
3. VM dead 时：
   - 记录当前 serial log / QEMU log 路径到 host log；
   - 仅向已验证 cmdline 的 PID 发送 `SIGTERM`，等待；
   - 仍存活则 `SIGKILL`，并确认进程退出；
   - 使用 `launch_argv` 启动新 QEMU，生成新的时间戳 serial log；
   - 等待 SSH 就绪，最长 `probe.boot_timeout_sec`（默认 120s）；
   - 执行 VM 内恢复脚本（见第 7 节）。

正常监控的判定矩阵：

| QEMU PID | SSH 探测 | 判定与动作 |
|---|---|---|
| 存在且 cmdline 匹配 | 成功 | VM 存活，无动作；不检查 campaign 进程或状态 |
| 不存在或不匹配 | 任意 | VM dead，进入重启与恢复 |
| 存在且匹配 | 连续失败达到阈值 | VM dead，进入重启与恢复 |

VM 存活期间 Horcrux 的异常（例如 `run_nfs_campaign.py` 退出、用户态卡死、
轮次无进展）不属于 host watchdog 职责；即使 campaign 进程缺失或卡住，
只要 QEMU PID 和 SSH 正常，仍判 VM 存活，watchdog 不干预。这类问题由
campaign 自身的 stall / hard-timeout / recovery 机制处理，或由人工查看
日志处理。

按默认配置的发现延迟：

- QEMU 进程直接退出：约 1 分钟内发现；
- SSH 快速拒绝或超时：连续 3 次失败约 2～3 分钟判定 VM dead；
- 探测间隔只影响 VM 死亡发现与恢复延迟，不影响 VM 内 fuzz 时间累计；
  campaign 自身健康检查仍为 5s，fuzz checkpoint 仍为 10s。

重启/恢复失败处理（约定）：

- QEMU 启动后 SSH 超时：记录错误，终止该 QEMU，按 backoff 重试；
- 恢复脚本失败：不杀健康 VM，等待后重试恢复；
- 超过配置上限连续失败：非零退出并保留日志，交给人工处理。

## 7. VM 内恢复脚本

`sshpass -e ssh ... root@<ip> 'bash -s -- ...' < horcrux_vm_guest_recover.sh`
（脚本经 SSH stdin 推送，不依赖 VM 上 repo 是否是最新版本）。

以下步骤只在 watchdog 判定 VM dead、重启并等到 SSH 就绪后执行一次；
VM 存活期间不执行：

1. 调用幂等 NFS 启动脚本（`start_nfs_server.sh` 是计划中的配套脚本）：
   ```bash
   bash /home/HorcruxSourceCode/restore/start_nfs_server.sh
   ```
   脚本内部完成：确保 `rpc.statd`、仅在 inactive 时启动
   `nfs-kernel-server`、`/proc/fs/nfsd/threads` 为 0 时 `rpc.nfsd 8`、
   `exportfs -ra`，并检查 threads > 0、2049 监听、export
   `/mnt/tbdisk/horcrux-nfs` 可见。绝不 `systemctl restart`。
2. 恢复入口只做一次防重复/已完成保护（不是周期监控）：
   - 若 `run_nfs_campaign.py` 进程已存在：不重复启动，恢复调用返回成功；
   - 若 `campaign_state.json` 已达到 `target_fuzz_sec`：不重新拉起
     campaign，恢复调用返回成功（watchdog 继续 VM 存活监控，不自动退出）；
   - 否则继续下面的恢复和 resume。
3. 检查 `campaign/recovery_pending.json`：
   - **存在**：跳过手动 restore/remount，由 resume campaign 自己执行 pending
     recovery；
   - **不存在**：
     ```bash
     bash /home/HorcruxSourceCode/restore/restore_nfs.sh
     python3 /home/HorcruxSourceCode/restore/setup_nfs.py \
       --mounts /mnt/nfsA /mnt/nfsB /mnt/nfsC \
       --server-ips 127.0.0.2 127.0.0.3 127.0.0.4 \
       --hostnames nfsA nfsB nfsC \
       --mount-opts vers=4.2,timeo=1,retrans=1,soft \
       --export-top /mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer \
       --baseline /home/baseline/nfs \
       --remount --check
     ```
     默认不传 `--allow-lazy-umount`。
4. 后台启动 resume campaign（**不带** `--initial-setup` /
   `--initial-seed-source`）：
   ```bash
   nohup python3 /home/HorcruxSourceCode/run_nfs_campaign.py \
     --run-dir /mnt/tbdisk/horcrux-runs/nfs_campaign1 \
     --feedback-dir /mnt/tbdisk/horcrux-runs/nfs_campaign1 \
     --mounts /mnt/nfsA /mnt/nfsB /mnt/nfsC \
     --top-marker test_dfs_fuzzer \
     --fuzzer-config /root/nfs_campaign1.fuzzer.json \
     --setup-server-ips 127.0.0.2 127.0.0.3 127.0.0.4 \
     --setup-hostnames nfsA nfsB nfsC \
     --setup-export-top /mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer \
     --setup-baseline /home/baseline/nfs \
     --segment-sec 10m \
     --total-fuzz-sec 72h \
     --hard-mount-age-sec 720 \
     --stall-timeout-sec 420 \
     --fuzz-checkpoint-interval-sec 10 \
     > /mnt/tbdisk/horcrux-runs/nfs_campaign1/campaign/watchdog-resume.log 2>&1 \
     < /dev/null &
   ```
   验证进程已启动，输出 run pid。
5. Campaign 内部使用 `--resume-feedback` 恢复累计 coverage/DAG/guidance；
   `campaign_state.json` 中的 `total_fuzz_sec` 从最后一次 10 秒 checkpoint
   继续，最多损失最后一个 checkpoint 间隔。

恢复调用成功后，host watchdog 回到第 6 节的 VM 存活监控，不跟踪这次
resume campaign 的进度或完成状态。

## 8. 多 VM 隔离与安全规则

每台 VM 独立配置、独立 watchdog 进程、独立 host 日志目录，并满足：

| 项 | 隔离要求 |
|---|---|
| QEMU image | 每 VM 独立 qcow2 路径 |
| PID 匹配 | 只根据本配置 `image`/QEMU cmdline；匹配多个直接报错退出 |
| 终止进程 | 只向本配置核验后的 PID 发信号，绝不全局 `pkill` |
| SSH | 每 VM 独立 IP 和/或 port |
| monitor socket 端口 | 每 VM 唯一，不能共用 |
| MAC / IP / QEMU name | 每 VM 唯一 |
| lock | 每 VM 独立 lock，防两个 watchdog 同时接管 |
| 日志 | host log、serial log、QEMU log、resume log 按 VM 分目录 |
| campaign | 每 VM 独立 run-dir/feedback-dir；恢复脚本只碰本 VM 内配置路径 |

SSH 密码/选项：

- 使用 `sshpass -e` + 环境变量 `SSHPASS`，不要把密码写进命令行或 host log；
- 配置文件权限 `chmod 600`；
- SSH 选项至少包含 `StrictHostKeyChecking=no`、`UserKnownHostsFile=/dev/null`、
  `ConnectTimeout=5`、`ServerAliveInterval=2`、`ServerAliveCountMax=2`。

## 9. 日志与排障

计划中的 host 日志布局：

```text
<host_log_dir>/
  watchdog.log                         # host watchdog 事件、探测、重启、恢复记录
  serial-YYYYmmdd-HHMMSS.log           # 每次 VM 启动的串口 console（含 panic 栈）
  qemu-YYYYmmdd-HHMMSS.log             # QEMU stdout/stderr
```

VM 内：

```text
<run_dir>/campaign/watchdog-resume.log # 自动恢复后 resume campaign 的 stdout/stderr
<run_dir>/campaign/campaign.log
<run_dir>/campaign/campaign_state.json
<run_dir>/manager.log
```

常见问题：

- **`sshpass` 不存在**：host 侧直接报配置错误；安装 `sshpass`。
- **QEMU 匹配到 0 个或多个进程**：确认 image 绝对路径唯一、没有两台 VM
  共用同一个 qcow2；不要用宽泛的 `pgrep qemu`。
- **VM 存活但 Horcrux 异常/退出**：watchdog 不会重启 VM 或续跑；按
  `NFS_CAMPAIGN.md` 查看 `<run_dir>/campaign/campaign.log`、
  `campaign_state.json` 和 `manager.log`，人工处理。
- **campaign 已完成但 watchdog 仍在运行**：正常；watchdog 不检测完成，
  人工确认结果后停止 watchdog。
- **SSH 无法连接但 QEMU 仍在跑**：检查 VM IP/端口、bridge、sshd；
  watchdog 达到连续失败阈值才会判死并重启。
- **重启后没有 serial 日志**：检查 `launch_argv` 是否有
  `-serial file:{serial_log}`，以及 kernel `-append` 是否有
  `console=ttyS0`。
- **恢复脚本失败**：看 host `watchdog.log` 和 VM 内
  `campaign/watchdog-resume.log`；优先检查 nfsd threads、export
  `/mnt/tbdisk/horcrux-nfs`、`/home/baseline/nfs` 和 `restore.conf`。
- **误传 `--initial-setup`**：resume 命令不能带 `--initial-setup` /
  `--initial-seed-source`，否则旧 run-dir 会被拒绝。
- **锁冲突**：同一 VM 已有 watchdog 运行时，第二个实例应拒绝启动。

## 10. 已知边界

- SSH 探测无法区分 kernel panic/deadlock 与单纯网络故障；靠连续失败阈值
  （默认 3 次）降低误判，极端网络故障仍可能触发重启。
- 只有当 VM 完全不响应 SSH（或 QEMU 退出）时才判 VM dead；campaign
  进程自身卡死由 campaign 的 stall/hard-timeout/recovery 机制处理。
- VM 存活期间 watchdog 不检查 Horcrux campaign 的进程、进度、coverage/DAG
  或完成状态；只要 QEMU PID 和 SSH 正常，VM 内 Horcrux 异常不会触发 host
  watchdog 干预。
- watchdog 不因 campaign 达到 target 自动退出，需人工停止。
- 崩溃恢复只在 VM dead 重启后执行一次；恢复入口的已完成/已运行检查仅用于
  防重复启动，不是周期性监控。
- 若 QEMU 整个 VM 冻结，最后一次 campaign_state checkpoint 之后最多 10 秒
  的 fuzz 时间会丢失（`--fuzz-checkpoint-interval-sec 10`）。
- 首次用旧 `-serial stdio` 启动的 VM 没有 host 端 serial 文件；后续统一
  使用本文模板。
- host 脚本实现后可增加 `--launch-vm-only`、`--dry-run` 等辅助参数；
  具体 CLI 以落地后的 `scripts/horcrux_vm_watchdog.py` 为准。
