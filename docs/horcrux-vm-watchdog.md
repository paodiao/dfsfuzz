# Horcrux host-side VM watchdog：通用引擎与 NFS / HMDFS / OrangeFS / GlusterFS 实现

> 状态：当前设计/操作规格（通用引擎 `HorcruxSourceCode/vm_watchdog_core.py`、
> NFS backend/CLI `HorcruxSourceCode/nfs_vm_watchdog.py` +
> `HorcruxSourceCode/nfs_vm_guest_recover.sh`、HMDFS backend/CLI
> `HorcruxSourceCode/hmdfs_vm_watchdog.py` +
> `HorcruxSourceCode/hmdfs_vm_guest_recover.sh`、OrangeFS backend/CLI
> `HorcruxSourceCode/orangefs_vm_watchdog.py` +
> `HorcruxSourceCode/orangefs_vm_guest_recover.sh`、GlusterFS backend/CLI
> `HorcruxSourceCode/glusterfs_vm_watchdog.py` +
> `HorcruxSourceCode/glusterfs_vm_guest_recover.sh`、示例配置及配套脚本已落地）。
> 最后核对：2026-12-27。
> 相关文档：[`../HorcruxSourceCode/restore/NFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/NFS_CAMPAIGN.md)、
> [`../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md)、
> [`../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md)、
> [`../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md)、
> [`../HorcruxSourceCode/restore/README.md`](../HorcruxSourceCode/restore/README.md)、
> [`README.md`](README.md)。
>
> 本文档是 host VM watchdog 实现和单元测试的文档契约；配置字段、运行边界、
> 探测/重启/恢复状态机、日志布局和 VM 内恢复步骤均以本文为准。

## 1. 目标与边界

本工具运行在 **Ubuntu host**，一台 VM 对应一份配置和一个 watchdog 进程。
它只负责 **VM 级崩溃看护**；本文档以单机 NFSv4.2 一导出、三客户端拓扑作为
参考实现（§5-§8），通用引擎边界和新 DFS 扩展方法见 §2。

它负责：

1. 只依据 QEMU PID/cmdline 和 SSH 探测，周期判断 VM 是否已经死了
   （kernel panic、内核死锁、QEMU 退出等）；
2. VM 死亡后只终止该 VM 已核验的 QEMU 进程，保留本轮 serial/QEMU 日志；
3. 用同一配置重新启动 VM；
4. 等 SSH 就绪后，在 VM 内执行一次恢复流程并续跑原有 campaign：
   - 启动 NFS 服务；
   - 有 `recovery_pending.json` 时让 campaign 自己 recovery；
   - 没有 pending 时执行 `restore_nfs.sh` + `setup_nfs.py --remount`；
   - 使用同一 run-dir/feedback-dir 启动 resume campaign（不带 `--initial-*`）；
5. 恢复成功后返回纯 VM 存活监控，不跟踪 campaign 进度。

它不负责：

- 不检查 Horcrux campaign 的正常运行状态：不检查 `run_nfs_campaign.py`
  进程、轮次、coverage/DAG/feedback、checkpoint 或是否完成；
- 不因为 campaign 达到 `total_fuzz_sec` 自动退出；
- 不在 VM 存活但 `run_nfs_campaign.py` 退出或卡住时重启 VM 或自动续跑；
  这类问题由 campaign 自身的 stall / hard-timeout / recovery 机制处理，
  或由人工查看日志处理；
- 不解析 serial 日志、不判断 panic 栈、不自动创建 `bugs/<id>` 记录；
  serial/QEMU 日志只保留供事后排障；
- 不在 VM 内运行 watchdog 主循环（VM 死了由 host 侧重启它）；
- 不使用全局 `pkill qemu`，不按模糊名字操作其他并行 VM；
- 收到停止信号时只停止 watchdog，不停止 QEMU/VM。

每台 VM 一份独立配置文件、一个独立 watchdog 进程；每台 VM 的检测、终止、
重启、恢复动作只作用于本配置声明的资源和路径。

## 2. 通用引擎与 DFS backend 边界（新 DFS 实现指南）

### 2.1 文件职责

```text
HorcruxSourceCode/vm_watchdog_core.py             # 通用 VM watchdog 引擎，不含 DFS 专用字段/命令
HorcruxSourceCode/nfs_vm_watchdog.py              # NFS backend + CLI（参考实现）
HorcruxSourceCode/nfs_vm_guest_recover.sh         # NFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/nfs_vm_watchdog.example.json    # NFS 示例配置
HorcruxSourceCode/hmdfs_vm_watchdog.py            # HMDFS local3 backend + CLI
HorcruxSourceCode/hmdfs_vm_guest_recover.sh       # HMDFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/hmdfs_vm_watchdog.example.json  # HMDFS 示例配置
HorcruxSourceCode/orangefs_vm_watchdog.py         # OrangeFS backend + CLI
HorcruxSourceCode/orangefs_vm_guest_recover.sh    # OrangeFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/orangefs_vm_watchdog.example.json # OrangeFS 示例配置
HorcruxSourceCode/glusterfs_vm_watchdog.py        # GlusterFS backend + CLI
HorcruxSourceCode/glusterfs_vm_guest_recover.sh   # GlusterFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/glusterfs_vm_watchdog.example.json # GlusterFS 示例配置
HorcruxSourceCode/config.py                       # 共用时长解析依赖（config.parse_duration）
```

| 层 | 负责内容 |
|---|---|
| 通用引擎 `vm_watchdog_core.py` | 通用配置字段（`name/host_log_dir/qemu/ssh/probe/recovery`）及校验 helper、文件锁、事件日志、原子写入、`current-boot.json`、`/proc` QEMU 匹配、QEMU 停止/启动/日志、SSH 探测/执行/超时、boot 等待、VM dead 判定、恢复尝试/退避/上限状态机、CLI 调度 |
| DFS backend（如 `nfs_vm_watchdog.py`） | 解析 DFS 专有配置段（NFS 为 `campaign`）、校验 DFS 字段、构造恢复脚本路径和位置参数（`RecoveryInvocation`）、实现 DFS CLI entrypoint |
| DFS guest 脚本（如 `nfs_vm_guest_recover.sh`） | 在 VM 内执行幂等/已完成保护、DFS 服务启动、pending 恢复分支、restore/remount、resume campaign 启动与存活校验 |

通用引擎不得出现 DFS 专用配置字段或命令（例如 `run_nfs_campaign.py`、
`start_nfs_server.sh`、`nfs_vm_guest_recover.sh`、`nfs_recovery_script_args`）；
这些只能存在于对应 DFS backend / guest 脚本 / 文档中。

### 2.2 通用引擎接口

```python
@dataclass(frozen=True)
class VmWatchdogConfig:
    name: str
    host_log_dir: str
    qemu: QemuConfig
    ssh: SshConfig
    probe: ProbeConfig
    recovery: RecoveryConfig

@dataclass(frozen=True)
class RecoveryInvocation:
    script_path: str
    args: Tuple[str, ...]

parse_common_config(payload, *,
                    required_extra_fields=(),
                    optional_extra_fields=()) -> (VmWatchdogConfig, dict[str, Any])
run_launch_vm_only(config) -> int
run_watchdog(config, recovery_invocation) -> int
run_cli(argv, *, description, load_config_fn, recovery_builder) -> int
```

- `parse_common_config` 只校验通用顶层字段；DFS 专有顶层字段通过
  `required_extra_fields` / `optional_extra_fields` 声明，原样返回给 backend 解析；
- 通用校验 helper（`require_object`、`require_exact_fields`、
  `plain_string`、`abs_path`、`number`、`integer`、
  `three_distinct_strings`、`path_within`）由所有 DFS backend 复用；
- `Watchdog` 的恢复调用只接受 `RecoveryInvocation`：
  - `script_path`：host 侧待推送的 guest 脚本；启动前由
    `validate_recovery_invocation` 校验必须为绝对路径、存在、可读且非空；
  - `args`：backend 按自己的顺序构造的位置参数元组；
- 不同 DFS 共享完全相同的 PID 匹配、SSH 探测、`SIGTERM`→`SIGKILL` 定向停止、
  QEMU 启动、boot 等待、恢复重试和日志/锁逻辑。

### 2.3 NFS 参考 backend

`nfs_vm_watchdog.py` 提供：

```text
NfsWatchdogConfig(VmWatchdogConfig) + campaign: NfsCampaignConfig
parse_nfs_config_payload(payload) -> NfsWatchdogConfig
load_nfs_config(path) -> NfsWatchdogConfig
nfs_recovery_script_args(config) -> list[str]       # 21 个参数，顺序与 NFS guest 脚本一致
build_nfs_recovery_invocation(config, script_dir=None) -> RecoveryInvocation
main(argv=None) -> int
```

- NFS 配置 JSON 字段名/结构与改造前兼容；校验规则以 §5.1 为准
  （规范化绝对路径、`top_marker` 与 `export_top` basename 一致、时长经
  `config.parse_duration` 校验并约束 `segment_sec < hard_mount_age_sec` 等）；
- `build_nfs_recovery_invocation` 默认从 `nfs_vm_watchdog.py` 同目录加载
  `nfs_vm_guest_recover.sh`；
- `main()` 通过 `core.run_cli` 复用 `--config` / `--launch-vm-only`、异常和
  退出码处理。

### 2.4 新 DFS watchdog 实现清单

以后实现 GlusterFS/HMDFS 等 DFS watchdog 时，按下面边界新增内容，不改
`vm_watchdog_core.py`：

1. **实现 `<dfs>_vm_watchdog.py`**
   - 定义 `<Dfs>CampaignConfig` 和 `<Dfs>WatchdogConfig(VmWatchdogConfig)`；
   - 调用 `parse_common_config(payload, required_extra_fields=("<dfs section>",))` 解析
     通用字段，再校验 DFS 专有段；
   - 定义 `build_<dfs>_recovery_invocation(config)`，返回
     `RecoveryInvocation(script_path=os.path.join(os.path.dirname(os.path.abspath(__file__)), "<dfs>_vm_guest_recover.sh"), args=...)`；
     `script_path` 必须是绝对路径（host 启动接管前会校验脚本存在、可读、非空）；
   - `main(argv=None)` 调用 `core.run_cli(...)`。

2. **实现 `<dfs>_vm_guest_recover.sh`**
   - 由 host 通过 SSH stdin 以 `bash -s -- <quoted args>` 推送；host 用 shell 安全
     转义传递 backend 定义的位置参数；VM 需要 `bash`，脚本必须兼容 Bash；
   - 必须保持与 NFS guest 脚本相同的总体顺序约束：
     1. 恢复入口幂等/已完成保护（如 DFS 有自己的 campaign 锁/状态文件）；
     2. DFS 服务启动（幂等、绝不无条件 restart 服务/内核）；
     3. 按 pending 状态决定是否手动 restore/remount；
     4. 后台启动 resume campaign，日志追加、关闭 stdin、校验进程存活；
   - 输出 `status=...`/`run_pid=...` 契约和退出码语义与 NFS 一致
     （`status=already_running`、`status=already_complete`、`status=started`）；
   - **不得照搬 NFS 专用动作**：例如 GlusterFS 恢复仍必须走
     `setup_glusterfs.py --rebootstrap`，以保证 ucov broker 先于 glusterd
     启动；不能调用 `start_nfs_server.sh` 或只调用 `init_glusterfs_volume.sh`
     代替完整恢复。

3. **新增配置示例、文档和测试**
   - 新增 `<dfs>_vm_watchdog.example.json`；
   - 为 DFS 的 campaign 配置字段、恢复参数顺序、guest 脚本路径、CLI 增加
     backend 测试；
   - guest 恢复脚本增加 Linux/POSIX Bash 行为测试（锁/pending/restart 失败分支）；
   - 通用引擎测试不需要因新增 DFS 修改；可用最小 `RecoveryInvocation`
     fake 验证通用引擎无 DFS 依赖。

4. **保持通用层边界**
   - 通用字段（`name/host_log_dir/qemu/ssh/probe/recovery`）和 CLI 参数不变；
   - 新 DFS 若需要额外顶层配置段，用 `required_extra_fields` 或
     `optional_extra_fields` 声明，不在 core 中硬编码字段名；
   - 新 DFS 的恢复逻辑差异只放在自己的 backend 和 guest 脚本中。

## 3. 前置条件

### 3.1 Host 侧

- Ubuntu host，root 权限运行（QEMU 需要 KVM/bridge/tap 权限）；
- Python 3（只用标准库和 Linux `/proc`、`fcntl.flock`）；
- host 端 `HorcruxSourceCode/config.py` 必须与 `nfs_vm_watchdog.py` 同目录：
  watchdog 在解析时长字段时延迟导入 `config.parse_duration`；缺失会报配置错误
  （`HorcruxSourceCode` 完整仓库路径直接运行 watchdog 即可满足）；
- 启动时检查所需工具：
  - 配置中 QEMU 可执行文件可解析并可执行；
  - `ssh` 可用；
  - `ssh.password` 非空时 `sshpass` 可用：
    ```bash
    which sshpass || sudo apt-get install -y sshpass
    ```
- `sshpass` 只用于密码登录；`ssh.password` 为空或省略时使用 SSH key/agent；
- 每台 VM 有各自独立的：
  - qcow2 镜像路径；
  - QEMU `-name`；
  - monitor socket 端口；
  - MAC 地址和 IP；
  - pid 文件、lock 文件；
  - serial/QEMU 日志目录和 host 日志目录。
- 配置文件建议 `chmod 600`；启动 watchdog 前用同一 SSH 配置手工验证
  `root@<VM_IP>` 可以登录（密码或 key），避免凭据错误在监控期间被误判为
  VM 不可达而触发重启。

### 3.2 VM 内固定路径与前提

以下路径为 VM 内约定固定路径，不在配置中覆盖：

```text
/home/HorcruxSourceCode/run_nfs_campaign.py
/home/HorcruxSourceCode/config.py                # runner / NFS backend 共用 parse_duration
/home/HorcruxSourceCode/dfsFuzzer.py              # 由 fuzzer config 引用
/home/HorcruxSourceCode/restore/start_nfs_server.sh  # 配套脚本，见下
/home/HorcruxSourceCode/restore/restore_nfs.sh
/home/HorcruxSourceCode/restore/setup_nfs.py
/home/HorcruxSourceCode/restore/restore.conf
```

要求：

- `/home/HorcruxSourceCode` 中上述 runner/restore/配置文件存在；guest
  preflight 会导入 `run_nfs_campaign.py` 及其依赖（`config.py`、
  `campaign_common.py`、`restore/setup_nfs.py`），因此 VM 内应是完整仓库，
  而不是只复制几个脚本；
- `restore/start_nfs_server.sh` 已实现并必须存在于 VM 的该路径；它必须
  幂等，绝不执行 `systemctl restart nfs-kernel-server`；
- `/root/nfs_campaign1.fuzzer.json`（或 watchdog 配置指定的 `fuzzer_config`）
  必须满足 `run_nfs_campaign.py` 的配置校验。特别是因为 resume 命令不带
  `--recovery-seed-source` / `--initial-seed-source`，fuzzer config 必须包含
  `--restore-cmd` 和 `--restore-conf`，例如：
  ```json
  {
    "fuzzer": "/home/HorcruxSourceCode/dfsFuzzer.py",
    "args": [
      "--dfs-type", "nfs",
      "--initial-tree", "generated",
      "--seed", "1",
      "--restore-cmd", "bash /home/HorcruxSourceCode/restore/restore_nfs.sh",
      "--restore-conf", "/home/HorcruxSourceCode/restore/restore.conf",
      "--collect-feedback",
      "--feedback-keep", "summary",
      "--dag-bin", "/home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag/horcrux-dag",
      "--trace-bin", "/home/HorcruxSourceCode/native/trace/horcrux-trace",
      "--server-cov-bin", "/home/HorcruxSourceCode/native/cov/horcrux-cov-server",
      "--operation-timeout-sec", "360"
    ]
  }
  ```
  缺少 `--restore-cmd` 时 `run_nfs_campaign.py` 会在启动检查阶段 exit 2；
- `/home/HorcruxSourceCode/restore/restore.conf` 必须存在，且以下值与
  watchdog 配置保持一致：

  ```bash
  NFS_SERVER="local"
  NFS_EXPORT_TOP="/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer"
  NFS_BASELINE="/home/baseline/nfs"
  TOP_GUARD_MARKER="test_dfs_fuzzer"
  ```

  即 `NFS_EXPORT_TOP` = `campaign.export_top`，`NFS_BASELINE` =
  `campaign.baseline`，`TOP_GUARD_MARKER` = `campaign.top_marker`；
  `campaign.export_top` 的父目录即 NFS 服务器导出根目录（恢复脚本按此传入
  `EXPORT_ROOT`）。四个键必须全部在 `restore.conf` 中**显式定义且非空**：
  guest watchdog 恢复会先清空继承的 `NFS_SERVER`/`NFS_EXPORT_TOP`/
  `NFS_BASELINE`/`TOP_GUARD_MARKER` 环境变量，再检查四个键均由文件定义；
  不依赖 `restore_nfs.sh` 的默认值，也不接受环境变量替代；
- NFS 首次环境已按 `NFS_CAMPAIGN.md` 准备；
- `sshd` 已运行，允许 root 登录；使用密码认证时允许 root 密码认证，
  使用 key 认证时 host 已有对应私钥/agent；
- `flock`（util-linux，需支持 `-E` 冲突退出码）、`python3`、`bash`、
  `realpath`、`rsync`、`unshare`、`mount`、`umount`、`findmnt`、`exportfs`
  等恢复/启动和 guest 恢复脚本依赖可用；
- 内核启动参数包含 `console=ttyS0`（当前 QEMU 命令已有），否则串口
  panic/deadlock 日志抓不到；
- host 上为 serial/QEMU 日志预留足够磁盘空间；watchdog 不自动轮转/清理日志。

## 4. QEMU 启动模板

使用 `-serial file:{serial_log}` 代替 `-serial stdio`，这样 watchdog 脱离
终端启动 VM 时也能把串口日志落到每个 VM 自己的日志目录：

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

- `launch_argv` 是 JSON 字符串数组，直接传给 `subprocess.Popen`，不经过
  shell；其中不写 `sudo`，由 root 运行 watchdog 直接启动 QEMU；
- 启动 QEMU 时工作目录设为 `qemu.workdir`，因此模板里的相对路径
  `-kernel bzImage` 相对该目录解析；
- `{image}` 替换为配置中的绝对 qcow2 路径；`{serial_log}` 每次启动替换为
  `qemu.serial_log_dir` 下新的带时间戳文件，例如：
  ```text
  /home/user/trixie/nfs_image/logs/nfs-vm2/serial-20261219-153000.log
  ```
- `launch_argv` 中 `{image}` 必须是独立的 argv 元素且恰好出现一次；
  `{serial_log}` 必须用于唯一的 `-serial file:{serial_log}` 参数（禁止额外
  `-serial`/`-serial=...`、`-serial stdio`、`mon:stdio`、stdio chardev（含
  `-chardev=stdio,...`）），
  并禁止 `-snapshot`；`launch_argv[0]` 为绝对路径或相对路径时相对
  `qemu.workdir` 解析（裸命令名经 `PATH` 解析），与启动时 `cwd=workdir` 一致；
- 启动新 QEMU 前再次扫描 `/proc`：若已有任何匹配 PID 则拒绝启动（多个直接
  fatal），防止重复实例；
- 每次启动生成的 serial log 不得覆盖已有文件；若时间戳同名，等待下一秒或
  追加 `-1`、`-2` 等后缀；
- QEMU stdout/stderr 同轮启动另写到
  `<host_log_dir>/qemu-YYYYmmdd-HHMMSS.log`，用于捕获 QEMU 自身错误；
- QEMU 以脱离终端方式启动：`start_new_session=True`、
  `stdin=subprocess.DEVNULL`、stdout/stderr 指向 QEMU 日志文件；
  watchdog 退出后 QEMU 继续运行；
- 不要使用 `-snapshot`，否则 VM 重启/退出会丢弃这次运行写在根盘上的
  campaign 结果；当前 NFS 运行使用正常持久化磁盘；
- 首次启动也使用这个模板（通过 `--launch-vm-only`），不要用旧的
  `-serial stdio`，否则第一次崩溃的 panic 日志只存在于终端滚屏里；
- monitor socket 端口、QEMU name、netdev id、MAC、IP、image 路径每台 VM
  必须唯一。

## 5. NFS 单 VM 配置示例与字段约束

以下为 NFS 参考 backend 的配置字段；通用字段由 §2.2 的
`parse_common_config` 校验，`campaign` 由 `nfs_vm_watchdog.py` 校验。

配置 JSON 文件建议 `chmod 600`。密码通过 `SSHPASS` 环境变量传给
`sshpass -e`，不写入 watchdog 日志。除 `ssh.password`、`ssh.options`
可选外，示例中的字段均为必填；实现应拒绝缺失必填字段或未知字段。

```json
{
  "name": "nfs-vm2",
  "host_log_dir": "/home/user/horcrux-vm-watchdog/nfs-vm2",
  "qemu": {
    "workdir": "/home/user/trixie/nfs_image",
    "image": "/home/user/trixie/nfs_image/vm2/stretch_horcrux.qcow2",
    "pid_file": "/run/horcrux-nfs-vm2.pid",
    "lock_file": "/run/horcrux-nfs-vm2.lock",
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
    "options": []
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
  },
  "recovery": {
    "command_timeout_sec": 900,
    "max_attempts": 3,
    "retry_delay_sec": 30
  }
}
```

示例中的 `<VM_ROOT_PASSWORD>` 必须替换为实际 root 密码；使用 SSH key/agent
认证时将其设为 `""`（或省略 `password` 字段）。部署时把示例复制为例如
`/etc/horcrux-vm-watchdog/nfs-vm2.json`，修改本机路径/IP/密码后
`chmod 600`。

### 5.1 字段校验规则

- 所有路径字段必须是**规范化绝对路径**：不含 NUL/换行、不以 `//` 开头、
  不含 `.`/`..` 分量、无尾随 `/`；目录类字段（`host_log_dir`、
  `serial_log_dir`）和父目录在执行前自动创建为 root 可写；
- `name`：非空字符串，匹配 `^[A-Za-z0-9][A-Za-z0-9._-]*$`，仅用于日志标识；
- `qemu.workdir`：规范化绝对路径且必须是已存在目录；
- `qemu.image`：规范化绝对路径且必须是已存在普通文件；每台 VM 唯一；
- `qemu.pid_file`、`qemu.lock_file`：规范化绝对路径且必须互不相同；所在父目录自动创建；
- `qemu.launch_argv`：非空字符串数组；第一个元素是可解析的 QEMU 可执行
  文件；必须满足 §4 的占位符/唯一 `-serial file:`/禁止 `-snapshot`/stdio 规则
  （stdio 规则覆盖 `-chardev stdio,...` 与 `-chardev=stdio,...`）；
- `ssh.host`：非空字符串；`ssh.port`：1..65535 的整数；`ssh.user`
  必须为 `"root"`；
- `ssh.password`：可选字符串；非空时启用 `sshpass -e`，缺失、`null` 或
  空字符串时使用 SSH key/agent（不调用 `sshpass`）；
- `ssh.options`：可选字符串数组，作为额外 SSH 参数追加；watchdog 始终
  内置安全选项见 §9；
- `campaign.run_dir`、`campaign.feedback_dir`、`campaign.fuzzer_config`：
  规范化绝对路径；`feedback_dir` 可以与 `run_dir` 相同；
- `campaign.mounts`：各规范化绝对路径，恰好 3 个且互不重复；
  `server_ips`、`hostnames`：各恰好 3 个非空字符串，且各自 3 个值互不重复；
- `campaign.export_top`、`campaign.baseline`：规范化绝对路径、不能是 `/`、
  不得互相包含；`campaign.top_marker` 是单个路径分量（不含 `/`，不是
  `.`/`..`）且必须等于 `campaign.export_top` 的 basename（即 export_top 是
  服务器导出根目录的直接子目录）；
- `campaign.mount_opts`：非空单行字符串（不含 CR/LF/NUL），且不得以 `-` 开头；
- `campaign.segment_sec`、`campaign.total_fuzz_sec`：非空时长字符串，由与
  runner 相同的 `config.parse_duration` 校验：`segment_sec > 0`、
  `total_fuzz_sec >= 0`（`0` 表示不限制）；`hard_mount_age_sec > 0` 时要求
  `segment_sec < hard_mount_age_sec`；
- `campaign.hard_mount_age_sec`、`stall_timeout_sec`、
  `fuzz_checkpoint_interval_sec`：有限数字且 `>= 0`（拒绝布尔值、超大整数
  溢出和 NaN/Inf）；
- `probe.interval_sec > 0`，`probe.timeout_sec > 0`，
  `probe.boot_timeout_sec > 0`，`probe.failure_threshold` 为 `>= 1` 的整数；
- `recovery.command_timeout_sec > 0`，`recovery.max_attempts` 为 `>= 1`
  的整数，`recovery.retry_delay_sec >= 0`；默认示例值 `900/3/30` 已覆盖
  `start_nfs_server.sh` + restore + remount 的最坏正常耗时，可按环境调大；
- 所有数字字段拒绝布尔值；所有字符串字段拒绝 NUL。

### 5.2 多台 VM

复制配置时至少修改：

```text
name
host_log_dir
qemu.workdir（不同时）
qemu.image
qemu.pid_file
qemu.lock_file
qemu.serial_log_dir
qemu.launch_argv 中的 monitor port / -name / netdev id / mac / IP
qemu.launch_argv 中的 kernel 路径（如需）
ssh.host / ssh.port / ssh.user / ssh.password
campaign.run_dir / feedback_dir / fuzzer_config
```

每台 VM 使用独立 qcow2 路径是强制的，不能两台 VM 共用同一个镜像文件。
`campaign` 字段只用于 VM 崩溃重启后的恢复与 resume 启动，不用于正常监控
期间的 Horcrux 状态检查。跨 VM 的端口/MAC/IP/name 唯一性由操作者保证；
单进程只验证本配置，不扫描或修改其他 VM 配置。

## 6. 使用流程（NFS 参考实现）

### 6.1 首次启动 VM 并启动初始 campaign

用统一模板启动 VM（`--launch-vm-only`），确保 serial log、QEMU 日志、pid
文件和当前启动状态落到配置路径：

```bash
sudo python3 /path/to/HorcruxSourceCode/nfs_vm_watchdog.py \
  --config /etc/horcrux-vm-watchdog/nfs-vm2.json \
  --launch-vm-only
```

`--launch-vm-only` 行为：

1. 完整校验配置、工具和路径；拿 `qemu.lock_file`（拿不到则报错退出）；
2. 检查当前是否已有匹配配置 image 的 QEMU；若有则报错退出，不启动第二个；
3. 用配置模板启动 QEMU（脱离终端）；等待约 1s 确认进程没有立即退出；
   若立即退出则打印 QEMU 日志尾部并返回非零；
4. 原子写 `qemu.pid_file` 和 `<host_log_dir>/current-boot.json`；
5. 打印并退出 0（QEMU 保持运行）：
   ```text
   pid=<qemu pid>
   serial_log=<新的 serial log 路径>
   qemu_log=<QEMU stdout/stderr 路径>
   ```

随后手动通过 SSH 登录 VM，**先启动 NFS 服务**：

```bash
sudo bash /home/HorcruxSourceCode/restore/start_nfs_server.sh
```

再按 `NFS_CAMPAIGN.md` 首次启动 campaign：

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
  --setup-mount-opts vers=4.2,timeo=1,retrans=1,soft \
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 420 \
  --fuzz-checkpoint-interval-sec 10 \
  --initial-setup \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

确认初始 campaign 已启动（`<run_dir>/campaign/campaign_state.json` 已产生）
后，再接入 watchdog。首次使用 `--launch-vm-only` 也是后续各轮重启所用的
同一模板，因此第一轮启动的 panic 日志同样会保存。

### 6.2 启动 host watchdog（正常监控）

在 host 的 tmux/systemd 中运行：

```bash
sudo python3 /path/to/HorcruxSourceCode/nfs_vm_watchdog.py \
  --config /etc/horcrux-vm-watchdog/nfs-vm2.json
```

启动/接管顺序：

1. 完整校验配置、工具和路径（含恢复脚本必须存在、可读、非空且为绝对路径）；
   失败立即非零退出，不做任何 kill/launch；
2. 以 `LOCK_EX | LOCK_NB` 获取 `qemu.lock_file`；拿不到锁（已有 watchdog
   或 `--launch-vm-only` 占用）立即非零退出；
3. 扫描 `/proc`，要求 **恰好 1 个**匹配配置 image 的 QEMU 进程：
   - 0 个：视为配置/流程错误，非零退出，**不自动启动 VM**；
   - 多个：视为配置/隔离错误，非零退出，不杀任何进程；
4. 读取 `current-boot.json`；若其中的 `qemu_pid` 与第 3 步发现的 PID 一致，
   记录本轮 `serial_log`/`qemu_log` 路径；不一致或文件缺失时记录
   `serial_log=unknown`、`qemu_log=unknown`（不猜测、不覆盖旧日志），
   后续重启会写入新状态；
5. 立即执行首轮探测，之后按 §7.1 循环监控，直到收到 `SIGINT`/`SIGTERM`、
   致命配置/隔离错误，或一次崩溃恢复超过 `recovery.max_attempts`。

### 6.3 正常完成与停止

watchdog 不检测 campaign 是否完成，也不会因 campaign 达到
`total_fuzz_sec` 自动退出。只要 VM 存活（QEMU PID 匹配且 SSH 探测成功），
watchdog 就继续按探测间隔检查，不干预 VM 内的 Horcrux 运行。

campaign 正常结束后，由人工按 `NFS_CAMPAIGN.md` 核对结果并停止
watchdog（`SIGINT`/`SIGTERM`）。停止 watchdog 只释放锁并退出，不向 QEMU
或 VM 发送信号；正在运行的 VM/campaign 保持不变。

## 7. 检测、停止、重启与恢复尝试

### 7.1 正常监控循环

每 `probe.interval_sec`（默认 60s，不必做到秒级）；首轮在接管后立即执行：

1. **发现并核验 QEMU PID**
   - 解析 `/proc/<pid>/cmdline` 的 NUL 分隔 argv 列表；将配置
     `qemu.launch_argv[0]` 解析为实际可执行路径（经 `PATH`/绝对路径），
     比较 `/proc/<pid>/exe` 解析结果一致，且 argv 中存在与 `qemu.image`
     绝对路径精确相等的独立元素；
   - 若 `/proc/<pid>/stat` 状态为 `Z`（zombie）则不算存活；
   - 匹配多个 PID：致命错误，记录并退出非零，不发送任何信号；
   - 匹配 0 个（接管成功后运行期间）：判定 VM dead；
   - 匹配 1 个且核验通过：继续 SSH 探测。

2. **SSH 探测**
   ```text
   sshpass -e ssh -p <port> [安全选项] root@<host> 'cat /proc/uptime'
   ```
   - `ssh.password` 非空时用 `sshpass -e` + 子进程环境 `SSHPASS`；为空时不用
     `sshpass`，直接 `ssh`（内置 `BatchMode=yes`，见 §9）；
   - host 侧 `subprocess` 总超时 `probe.timeout_sec`；超时必须杀掉该子进程
     及其进程组，不能遗留 ssh/sshpass；
   - 非零退出、超时或启动失败都算一次探测失败；连续失败计数加 1；
   - 探测成功：失败计数清零；
   - 连续失败达到 `probe.failure_threshold`（默认 3）→ 判定 VM dead。

3. **存活时**
   - 记录本轮探测成功/失败状态（至少记录状态变化和失败计数）；
   - 只等待下一次 `probe.interval_sec` 再循环；不读取也不判断任何 Horcrux
     campaign 文件/进程/进度。

判定矩阵：

| QEMU PID 匹配 | SSH 探测 | 判定与动作 |
|---|---|---|
| 恰好 1 个且 cmdline 核验通过 | 成功 | VM 存活，无动作；不检查 campaign 进程或状态 |
| 0 个 | 任意 | VM dead，进入 §7.4 恢复流程 |
| 多个 | 任意 | 致命隔离错误，非零退出，不发信号 |
| 恰好 1 个且核验通过 | 连续失败达到阈值 | VM dead，进入 §7.4 恢复流程 |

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

### 7.2 定向停止 VM

当需要终止一个仍存在的匹配 QEMU 时：

1. 先把当前 serial/QEMU 日志路径写入 `watchdog.log`；
2. 重新扫描 `/proc` 并对目标 PID 再次核验 cmdline/image（防止 PID 复用）；
   - 匹配多个：致命错误退出，不杀任何进程；
   - 0 个匹配：视为已退出；
   - 1 个匹配：继续；
3. 向该 PID 发送 `SIGTERM`，每 0.2s 检查一次是否退出，最多等待 10s；
4. 仍存在时，再次重新扫描 `/proc`、再次核验 cmdline 后发送 `SIGKILL`，
   每 0.2s 检查一次，最多等待 5s；
5. 只有确认该 PID 已消失（zombie 状态视为已退出，watchdog 自己启动的子进程
   需 `wait/poll` 回收）后才允许启动新 QEMU；
6. 若无法确认旧 PID 退出（例如 D 状态），记录失败并**不得启动新 QEMU**；
   本次恢复尝试按失败处理，下次重试仍先检查旧 PID 是否存在。

绝不使用 `pkill`、按进程名模糊匹配或向非本配置核验过的 PID 发信号。

### 7.3 启动新 QEMU 并等待 SSH

1. 启动前重新扫描 `/proc`：存在多个匹配 PID → fatal 退出；存在任一匹配
   PID → 拒绝启动并记录；仅为 0 个时继续；
2. 按 §4 生成新的 serial/QEMU 日志路径，替换 `{image}`、`{serial_log}`；
3. 直接 `Popen(argv, cwd=qemu.workdir, stdin=DEVNULL, stdout=qemu_log_fd,
   stderr=STDOUT, start_new_session=True)`，不经过 shell；
4. 写入 `qemu.pid_file` 和 `current-boot.json`（原子写；即使 QEMU 稍后
   立即退出，也保留路径供排障）；
5. 等待 SSH 就绪，总超时 `probe.boot_timeout_sec`（默认 120s），每 2s
   执行一次与 §7.1 相同的 SSH 探测（连接失败立即继续，不计入监控循环的
   连续失败计数）：
   - 若新 QEMU 进程提前退出：立即判本次启动失败，记录 QEMU 日志尾部；
   - 到总超时仍未 SSH 就绪：判本次启动失败，并按 §7.2 终止这个新 QEMU
     并确认退出；
   - SSH 成功：进入 §8 的 VM 内恢复调用。

### 7.4 恢复尝试状态机

检测到 VM dead 后，对该次崩溃事件执行最多 `recovery.max_attempts` 次
恢复尝试（默认 3），每次尝试之间等待 `recovery.retry_delay_sec`（默认
30s）；成功一次后计数清零并回到 §7.1 监控。第 `max_attempts` 次仍失败时，
记录错误非零退出，保留全部日志交给人工处理。

每次尝试的流程：

1. 尝试计数加 1，然后**确认本次要恢复的 VM 状态**：
   - 扫描匹配 PID：多个 → 致命错误退出，不发信号；
   - 0 个 → 走 §7.3 启动新 VM 并等待 SSH；
   - 1 个 → 做一次 SSH 探测：
     - 成功 → VM 当前健康，直接跳到步骤 3（不重启 VM）；
     - 失败 → 按 §7.2 定向终止并确认退出，再走 §7.3 启动新 VM 并等待 SSH；
2. 步骤 1 成功后进入步骤 3；若步骤 1 的停止、启动或等待 SSH 失败，
   记录失败原因并跳到步骤 4；
3. **调用 VM 内恢复脚本**（见 §8）：
   - 通过 SSH 执行，总超时 `recovery.command_timeout_sec`（默认 900s），
     超时杀掉 ssh/sshpass 进程组；
   - 退出码 0 **且 stdout 含合法 `status=` 行** → 恢复调用成功；尝试计数和
     SSH 连续失败计数一并清零，记录日志并返回 §7.1 监控；
   - 退出码非 0、超时或缺少/非法 `status=` 行 → 本次尝试失败，记录捕获到的
     输出尾部；**不要杀掉已健康的 VM**；进入下一步；
4. 本次尝试失败：
   - 若尝试计数已达到 `recovery.max_attempts`：记录
     `VM recovery exhausted` / `recovery attempts exhausted` 并退出非零
     （同时写入 `watchdog.log`）；
   - 否则等待 `recovery.retry_delay_sec` 后回到步骤 1。下一次尝试会重新
     检查 QEMU PID/SSH：VM 仍健康则只重试 VM 内恢复脚本；VM 已死则先
     停止残留 QEMU（如有）再重新启动。

## 8. VM 内恢复脚本（NFS 参考实现）

NFS guest 恢复脚本文件为 `HorcruxSourceCode/nfs_vm_guest_recover.sh`，由 host 通过 SSH stdin
推送执行，不依赖 VM 上仓库中的恢复编排脚本是最新版本：

```text
sshpass -e ssh -p <port> [安全选项] root@<host> \
  'bash -s -- <shell-quoted arguments>' < HorcruxSourceCode/nfs_vm_guest_recover.sh
```

- 参数由 host 用等价于 `shlex.quote` 的方式逐个转义后放在远程命令中，或
  通过 stdin/环境之外的等价安全方式传递；不得把未转义配置值拼进远程 shell
  命令，也不得把 SSH 密码放进命令行；
- 只有 §7.4 判定 VM dead 并重启/确认健康后才执行；VM 正常存活期间不执行；
- host 捕获脚本 stdout/stderr（可能包含 `start_nfs_server.sh`、
  `restore_nfs.sh`、`setup_nfs.py` 输出）并写入 `watchdog.log`；成功、失败
  和超时都记录输出尾部；
- `recovery.command_timeout_sec` 是整条 SSH 恢复命令的总超时；
- host 启动接管前会校验恢复脚本存在、可读、非空且为绝对路径；脚本运行后
  host 也拒绝空脚本和无合法 `status=` 行的 stdout；
- 下文命令块中的 `$run_dir`、`$mount_a` 等小写变量是恢复脚本从 host 传入
  的位置参数解析出的值；脚本必须校验必填参数非空，并始终以独立 argv
  元素调用命令（不得 `eval` 拼接 shell）。

恢复脚本按以下顺序执行（当前 NFS 实现还会先 `cd` 到 repo 根目录）：

1. 校验 21 个位置参数非空、固定 repo 内必需脚本存在，并
   `mkdir -p "$run_dir/campaign"`；所有校验都在破坏性操作前完成；
2. **入口锁与有效完成保护**：
   - 用 `flock -n -E 75 <run_dir>/campaign.lock true` 检查 runner 锁：
     返回 0 继续；返回 75 表示锁被 runner 持有，输出
     `status=already_running` 并退出 0；其他非零返回视为锁检查错误，
     直接失败（**不能**把任意 flock 错误误判为 already_running）；
   - 解析 `campaign_state.json` 的 `total_fuzz_sec`（文件不存在按 0；JSON
     非法或数值非法则失败）；**有效 target 使用 watchdog 传入的
     `total_fuzz_sec`**（与 runner 启动时 `--total-fuzz-sec` 覆盖后的目标
     一致，经 `config.parse_duration` 解析）；
   - **先检查 `<run_dir>/campaign/recovery_pending.json`**：存在 pending 时
     即使 `total_fuzz_sec >= target` 也**不返回 `already_complete`**，必须
     启动 runner 让 pending recovery 先执行（与 runner 的处理顺序一致）；
   - 仅当无 pending、有效 target > 0 且 `total_fuzz_sec >= target` 时输出
     `status=already_complete` 并退出 0；
   - 获取独立恢复锁 `<run_dir>/campaign/watchdog-recovery.lock`（bash fd 9 +
     `flock -n -E 75`）并在整个恢复阶段持有；被占用或错误均失败退出，
     防止超时重试与仍在运行的远端恢复并发执行；所有子进程和后台 runner
     都关闭 fd 9（`9>&-`），避免继承恢复锁；
3. **恢复前 preflight（在启动 NFS、restore、remount 之前）**：
   - 用 runner 相同的 `run_nfs_campaign._parse_args` /
     `_load_fuzzer_config` 校验最终参数和 fuzzer config；fuzzer config 必须
     含非空 `--restore-cmd`；
   - 从 fuzzer config 解析 `--restore-conf`（缺省
     `<repo>/restore/restore.conf`）；清空继承的 `NFS_SERVER`/
     `NFS_EXPORT_TOP`/`NFS_BASELINE`/`TOP_GUARD_MARKER` 后，要求四个键均由
     `restore.conf` 显式定义（缺失或空值即失败，不依赖 `restore_nfs.sh`
     默认值），再校验：`NFS_SERVER=local`、`NFS_EXPORT_TOP` 与 `export_top`
     指向同一目录、`NFS_BASELINE` 与 `baseline` 指向同一目录、
     `TOP_GUARD_MARKER` 等于 `top_marker`；不一致则在任何破坏性操作前失败；
   - 直接 restore 使用与 runner 相同的 `HORCRUX_RESTORE_CONF`（来自
     fuzzer config 的 `--restore-conf`）；
4. 调用幂等 NFS 启动脚本（`start_nfs_server.sh` 必须存在于 VM 的该路径）：
   ```bash
   EXPORT_ROOT="$(dirname "$export_top")" \
     bash /home/HorcruxSourceCode/restore/start_nfs_server.sh
   ```
   脚本内部完成：确保 `rpc.statd`（按 fallback 逐项尝试直到实际运行）、
   仅在 inactive 时启动 `nfs-kernel-server`、`/proc/fs/nfsd/threads` 为 0
   时 `rpc.nfsd 8`、`exportfs -ra`；校验 canonical export root 在
   `exportfs -v` 中带 `fsid=0`、threads > 0、2049 在通配地址
   （`0.0.0.0` / `[::]` / `*`）监听；**绝不执行
   `systemctl restart nfs-kernel-server`**；失败则本次恢复失败；
5. 检查 `<run_dir>/campaign/recovery_pending.json` 是否存在：
   - **存在**：跳过手动 restore/remount，直接进入步骤 6；由 resume campaign
     自己执行 pending recovery；
   - **不存在**：按顺序执行，任何一步失败都退出非零：
     ```bash
     HORCRUX_RESTORE_CONF="$restore_conf" \
       bash /home/HorcruxSourceCode/restore/restore_nfs.sh
     python3 /home/HorcruxSourceCode/restore/setup_nfs.py \
       --mounts "$mount_a" "$mount_b" "$mount_c" \
       --server-ips "$ip_a" "$ip_b" "$ip_c" \
       --hostnames "$host_a" "$host_b" "$host_c" \
       --mount-opts "$mount_opts" \
       --export-top "$export_top" \
       --baseline "$baseline" \
       --top-name "$top_marker" \
       --remount --check
     ```
     默认不传 `--allow-lazy-umount`；
6. 后台启动 resume campaign（**不带** `--initial-setup`、
   `--initial-seed-source`、`--recovery-seed-source`，并关闭恢复锁 fd）：
   ```bash
   nohup python3 /home/HorcruxSourceCode/run_nfs_campaign.py \
     --run-dir "$run_dir" \
     --feedback-dir "$feedback_dir" \
     --mounts "$mount_a" "$mount_b" "$mount_c" \
     --top-marker "$top_marker" \
     --fuzzer-config "$fuzzer_config" \
     --setup-server-ips "$ip_a" "$ip_b" "$ip_c" \
     --setup-hostnames "$host_a" "$host_b" "$host_c" \
     --setup-export-top "$export_top" \
     --setup-baseline "$baseline" \
     --setup-mount-opts "$mount_opts" \
     --segment-sec "$segment_sec" \
     --total-fuzz-sec "$total_fuzz_sec" \
     --hard-mount-age-sec "$hard_mount_age_sec" \
     --stall-timeout-sec "$stall_timeout_sec" \
     --fuzz-checkpoint-interval-sec "$fuzz_checkpoint_interval_sec" \
     9>&- >> "$run_dir/campaign/watchdog-resume.log" 2>&1 \
     < /dev/null &
   run_pid=$!
   ```
   日志使用追加（`>>`），每次启动前可写入带时间戳的分隔行，避免覆盖历史
   恢复日志；后台进程必须关闭 stdin、重定向 stdout/stderr 并关闭恢复锁 fd；
7. 等待 3s 后验证 `run_pid`：
   - 仍存活且 `/proc/$run_pid/stat` 状态非 `Z`/`X`：向 stdout 输出
     `status=started` 和 `run_pid=<pid>`，退出 0；
   - 3s 内已退出：`wait` 获取退出码；退出码 0 → 输出
     `status=already_complete` 并退出 0（例如 pending recovery 完成时目标
     已达到）；非 0 → 向 stderr 输出错误和 `watchdog-resume.log` 最后至少
     50 行并退出非零，让 host 按 §7.4 重试。

恢复脚本的 stdout 状态契约：

```text
status=already_running   # 已有 runner 持有 campaign.lock
status=already_complete  # 无 pending 且有效 target 已达到，或 3s 内 runner 以 0 退出
status=started           # 新拉起 runner，随后输出 run_pid=<pid>
```

退出码 0 仅表示上述三种成功状态之一；其他情况非零。

`status=started` 只确认 runner 在 3 秒启动窗口内保持存活；窗口之后 runner
或 campaign 自身的退出/异常属于 Horcrux campaign 运行范围，不由 host
watchdog 监控或重试（见 §11）。

恢复调用成功后，host watchdog 回到 §7.1 的 VM 存活监控，不跟踪这次
resume campaign 的进度或完成状态。Campaign 内部由 runner 传入
`--resume-feedback` 恢复累计 coverage/DAG/guidance；
`campaign_state.json` 中已 checkpoint 的 `total_fuzz_sec` 保留，未 checkpoint
的部分最多损失最后一个 `fuzz_checkpoint_interval_sec`（默认 10s）。

## 9. 多 VM 隔离与安全规则

每台 VM 独立配置、独立 watchdog 进程、独立 host 日志目录，并满足：

| 项 | 隔离要求 |
|---|---|
| QEMU image | 每 VM 独立 qcow2 路径 |
| PID 匹配 | 只匹配本配置 image 且可执行文件一致的 QEMU；匹配多个直接报错退出，不杀任何进程 |
| 终止进程 | 每次发信号前重新核验 cmdline；只向本配置核验后的 PID 发信号，绝不全局 `pkill` |
| 锁 | 每 VM 独立 `lock_file`（`flock` 非阻塞排他），防两个 watchdog/launch 同时接管 |
| SSH | 每 VM 独立 IP 和/或 port |
| monitor socket 端口 | 每 VM 唯一，不能共用 |
| MAC / IP / QEMU name | 每 VM 唯一 |
| 日志 | `watchdog.log`、`current-boot.json`、`qemu-*.log` 在 `host_log_dir`；serial log 在 `serial_log_dir`；resume log 在 VM 内 run-dir |
| campaign | 每 VM 独立 run-dir/feedback-dir；恢复脚本只碰本 VM 内配置路径 |

SSH 认证与安全：

- `ssh.user` 必须为 `root`；
- `ssh.password` 非空：使用 `sshpass -e` + 仅传给子进程的环境变量
  `SSHPASS`；密码不得出现在命令行参数、日志、异常输出或配置 dump 中；
- `ssh.password` 为空/省略：使用 SSH key/agent，不调用 `sshpass`；
- watchdog 内置并始终传入以下 SSH 选项，避免交互卡死：
  ```text
  -o StrictHostKeyChecking=no
  -o UserKnownHostsFile=/dev/null
  -o ConnectTimeout=5
  -o ServerAliveInterval=2
  -o ServerAliveCountMax=2
  ```
  无密码模式再追加 `-o BatchMode=yes`；`ssh.options` 中的额外参数追加在后；
- 配置文件建议 `chmod 600`；host 侧所有 SSH/恢复子进程超时必须杀掉整个
  子进程组；
- 认证失败/主机密钥问题在探测中会表现为 SSH 失败，达到阈值后会触发 VM
  重启；启动 watchdog 前先按 §3.1 手工验证 SSH，凭据问题应在接入前发现。

## 10. 日志与排障

Host 日志布局：

```text
<host_log_dir>/
  watchdog.log                         # 事件、探测状态、重启/恢复尝试、SSH 输出摘要
  current-boot.json                    # 当前/最近一次 boot 的 pid 与日志路径
  qemu-YYYYmmdd-HHMMSS.log             # 每轮启动的 QEMU stdout/stderr
<qemu.serial_log_dir>/
  serial-YYYYmmdd-HHMMSS.log           # 每轮启动的串口 console（含 panic 栈）
```

`current-boot.json` 至少包含：

```json
{
  "qemu_pid": 12345,
  "started_at": 1766129400.0,
  "serial_log": "/home/user/trixie/nfs_image/logs/nfs-vm2/serial-20261219-153000.log",
  "qemu_log": "/home/user/horcrux-vm-watchdog/nfs-vm2/qemu-20261219-153000.log"
}
```

语义：

- `qemu.pid_file` 只保存最近一次启动/托管的 QEMU PID，供外部工具查看；
  匹配、存活判断和终止始终以 `/proc` 核验为准，不信任 `pid_file`；
- `current-boot.json` 在每次 `--launch-vm-only` 或 watchdog 启动 QEMU 后
  原子写入；文件名中的 `YYYYmmdd-HHMMSS` 使用同一轮时间戳，已存在时
  等待下一秒或追加 `-N` 后缀，绝不覆盖已有日志；
- `watchdog.log` 追加记录：接管/校验结果、每次探测结果或状态变化、失败
  计数、判死原因、旧/新日志路径、终止 PID/信号/等待结果、QEMU 启动 argv
  与结果、每次恢复尝试及捕获的 SSH 输出、最终退出原因；不记录密码。

VM 内日志：

```text
<run_dir>/campaign/watchdog-resume.log  # 每次自动恢复启动的 runner stdout/stderr，追加
<run_dir>/campaign/campaign.log
<run_dir>/campaign/campaign_state.json
<run_dir>/campaign/recovery_pending.json
<feedback_dir>/manager.log             # feedback_dir 未设置/同 run_dir 时即 <run_dir>/manager.log
```

常见问题：

- **`sshpass` 不存在**：`ssh.password` 非空时 host 启动校验直接报配置错误；
  安装 `sshpass` 或改用 key 认证。
- **接管时 QEMU 匹配到 0 个**：确认已用 `--launch-vm-only` 启动 VM、配置
  `qemu.image` 是绝对路径且进程仍在；正常模式不会自动启动 VM。
- **QEMU 匹配到多个进程**：确认 image 绝对路径唯一、没有两台 VM 共用同一个
  qcow2；不要用宽泛的 `pgrep qemu`，watchdog 会拒绝选择或终止任何一个。
- **VM 存活但 Horcrux 异常/退出**：watchdog 不会重启 VM 或续跑；按
  `NFS_CAMPAIGN.md` 查看 `<run_dir>/campaign/campaign.log`、
  `campaign_state.json` 和 `<feedback_dir>/manager.log`，人工处理。
- **campaign 已完成但 watchdog 仍在运行**：正常；watchdog 不检测完成，
  人工确认结果后停止 watchdog。
- **SSH 无法连接但 QEMU 仍在跑**：检查 VM IP/端口、bridge、sshd、root
  登录和密码/key 配置；watchdog 达到连续失败阈值后会判死并重启。
- **重启后没有 serial 日志**：检查 `launch_argv` 是否有
  `-serial file:{serial_log}`、`serial_log_dir` 是否可写，以及 kernel
  `-append` 是否有 `console=ttyS0`；旧的 `-serial stdio` 启动没有 host 端
  serial 文件，此时 `current-boot.json` 可能缺失或 `serial_log=unknown`。
- **恢复脚本失败**：看 host `watchdog.log` 中记录的恢复输出尾部；如果
  runner 已启动，再看 VM 内 `<run_dir>/campaign/watchdog-resume.log`；优先
  检查 `start_nfs_server.sh` 是否存在并成功、nfsd threads、export
  `/mnt/tbdisk/horcrux-nfs`、`/home/baseline/nfs`、`restore.conf` 与
  watchdog 配置路径是否一致。
- **resume 立即退出**：检查 `watchdog-resume.log`；常见原因是 fuzzer config
  缺少 `--restore-cmd`、restore 源不可用、NFS 挂载未就绪或旧 run-dir 被
  误传 `--initial-*`。
- **误传 `--initial-setup`**：resume 命令不能带 `--initial-setup` /
  `--initial-seed-source`，否则旧 run-dir 会被拒绝。
- **锁冲突**：同一 VM 已有 watchdog 或 `--launch-vm-only` 持有
  `qemu.lock_file` 时，第二个实例拒绝启动。
- **恢复尝试耗尽**：watchdog 非零退出并保留日志；修复原因后重新按 §6.2
  启动接管（或必要时 `--launch-vm-only`）。

## 11. 已知边界

- SSH 探测无法区分 kernel panic/deadlock 与单纯网络故障；靠连续失败阈值
  （默认 3 次）降低误判，极端网络故障仍可能触发重启。
- SSH 凭据/配置错误也会表现为探测失败；请在接入前验证 SSH。
- 只有当 VM 完全不响应 SSH（或 QEMU 退出）时才判 VM dead；campaign
  进程自身卡死由 campaign 的 stall/hard-timeout/recovery 机制处理。
- VM 存活期间 watchdog 不检查 Horcrux campaign 的进程、进度、coverage/DAG
  或完成状态；只要 QEMU PID 和 SSH 正常，VM 内 Horcrux 异常不会触发 host
  watchdog 干预。
- watchdog 不因 campaign 达到 target 自动退出，需人工停止；停止 watchdog
  不会停止 VM。
- 正常模式接管要求 VM 已在运行；宕机 VM 不自动冷启动，首次启动使用
  `--launch-vm-only` 或人工启动后再接管。
- 崩溃恢复只在 VM dead 或恢复确认阶段发现 VM 不可用时执行；恢复入口的
  已完成/已运行检查仅用于防重复启动，不是周期性监控。
- 恢复脚本输出 `status=started` 只确认 runner 在 3 秒启动窗口内保持存活；
  窗口之后 runner/campaign 自身的失败/退出由 Horcrux campaign 处理，host
  watchdog 不会继续监控或重试。
- 一次崩溃事件最多尝试 `recovery.max_attempts` 次恢复；耗尽后 watchdog
  非零退出，不再无限重启。
- 若 QEMU 整个 VM 冻结，NFS/HMDFS/OrangeFS 最后一次 campaign_state checkpoint
  之后最多 10 秒的 fuzz 时间会丢失（`--fuzz-checkpoint-interval-sec 10`）；
  GlusterFS 的 `run_glusterfs_campaign.py` 按 segment 记账（无周期 checkpoint），
  硬崩溃最多未计入当前正在运行的 1 个 segment（默认 6 分钟）。
- watchdog 只保存 serial/QEMU 日志，不解析 panic、不自动生成 bug 记录。
- 日志不做轮转/清理；每轮启动新增 serial/QEMU 日志，长时间运行需监控
  host 磁盘空间。
- 首次用旧 `-serial stdio` 启动的 VM 没有 host 端 serial 文件；后续统一
  使用本文模板。
- CLI 只有：
  - `nfs_vm_watchdog.py --config <path>`：正常监控；
  - `nfs_vm_watchdog.py --config <path> --launch-vm-only`：首次启动 VM。
  不要求其他子命令或参数。

## 12. 实现文件与测试

实现文件：

```text
HorcruxSourceCode/vm_watchdog_core.py             # 通用引擎（不包含 DFS 专用字段/命令）
HorcruxSourceCode/nfs_vm_watchdog.py              # NFS backend/CLI
HorcruxSourceCode/nfs_vm_guest_recover.sh         # NFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/nfs_vm_watchdog.example.json    # NFS 示例配置
HorcruxSourceCode/hmdfs_vm_watchdog.py            # HMDFS local3 backend/CLI
HorcruxSourceCode/hmdfs_vm_guest_recover.sh       # HMDFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/hmdfs_vm_watchdog.example.json  # HMDFS 示例配置
HorcruxSourceCode/orangefs_vm_watchdog.py         # OrangeFS backend/CLI
HorcruxSourceCode/orangefs_vm_guest_recover.sh    # OrangeFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/orangefs_vm_watchdog.example.json # OrangeFS 示例配置
HorcruxSourceCode/glusterfs_vm_watchdog.py        # GlusterFS backend/CLI
HorcruxSourceCode/glusterfs_vm_guest_recover.sh   # GlusterFS guest 恢复脚本（SSH stdin 推送）
HorcruxSourceCode/glusterfs_vm_watchdog.example.json # GlusterFS 示例配置
HorcruxSourceCode/run_hmdfs_campaign.py           # HMDFS 分段 campaign runner
HorcruxSourceCode/restore/setup_hmdfs.py          # HMDFS local3 挂载/agent/peer 检查与重建助手
HorcruxSourceCode/restore/hmdfs_campaign1.fuzzer.json
HorcruxSourceCode/config.py                       # host/VM 共用 parse_duration 依赖
HorcruxSourceCode/restore/start_nfs_server.sh
HorcruxSourceCode/restore/init_glusterfs_volume.sh
```

配套测试：

```text
HorcruxSourceCode/test_vm_watchdog_core.py        # 通用引擎 + 最小 fake invocation 测试
HorcruxSourceCode/test_nfs_vm_watchdog.py         # NFS 配置/参数/CLI 测试
HorcruxSourceCode/test_hmdfs_vm_watchdog.py       # HMDFS 配置/参数/CLI 测试
HorcruxSourceCode/test_orangefs_vm_watchdog.py    # OrangeFS 配置/参数/CLI 测试
HorcruxSourceCode/test_glusterfs_vm_watchdog.py   # GlusterFS 配置/参数/CLI 测试
HorcruxSourceCode/test_hmdfs_campaign.py          # HMDFS 分段 campaign 测试
HorcruxSourceCode/test_setup_hmdfs.py             # HMDFS setup/health/remount 测试
HorcruxSourceCode/test_restore_helpers.py
  # 启动脚本与 NFS/HMDFS/OrangeFS/GlusterFS guest recovery 脚本测试（需 Linux/POSIX bash、/proc、flock、realpath；其他主机跳过）
```

`init_glusterfs_volume.sh` 只负责 GlusterFS volume 首次初始化，不在各
watchdog 的恢复路径中；GlusterFS VM 恢复仍走 `setup_glusterfs.py --rebootstrap`
（见 §15）。

## 13. HMDFS backend 与运行流程（单机 3-source / 3-`hmdfs_agent_local3`）

`hmdfs_vm_watchdog.py` 复用 `vm_watchdog_core.py` 的全部 VM 探测、定向终止、
QEMU 启动、SSH 等待、重试与日志/锁逻辑；差异仅在 `campaign` 配置段与
`hmdfs_vm_guest_recover.sh`（29 个位置参数）。

### 13.1 VM 内固定路径与前提

```text
/home/HorcruxSourceCode/run_hmdfs_campaign.py
/home/HorcruxSourceCode/config.py
/home/HorcruxSourceCode/dfsFuzzer.py
/home/HorcruxSourceCode/hmdfs_agent_local3          # 或配置中指定的绝对路径（basename 含 local3）
/home/HorcruxSourceCode/restore/restore_hmdfs.sh
/home/HorcruxSourceCode/restore/setup_hmdfs.py
/home/HorcruxSourceCode/restore/restore.conf
```

- HMDFS 已编进 VM 内核，无需独立的服务端启动脚本；
- `fuzzer_config`（见 `restore/hmdfs_campaign1.fuzzer.json`）必须包含
  `--dfs-type hmdfs`、`--collect-feedback`、`--trace-bin`、`--restore-cmd`
  （`--feedback-keep summary` 时同时要求 `--dag-bin`）；
- `restore.conf` 必须显式定义全部 12 个 HMDFS local3 键
  （`HMDFS_NODE_NUM=3`、`HMDFS_AGENT_SAME_IP=1`、`HMDFS_INIT_IP`、
  `HMDFS_AGENT_BASE_PORT`、`HMDFS_AGENT_BIN`、`HMDFS_AGENT_PATTERN`、
  `HMDFS_CIDS`、`HMDFS_AGENT_MOUNTS[0..2]`、`HMDFS_SOURCES[0..2]`、
  `HMDFS_CACHES[0..2]`、`HMDFS_BASELINES[0..2]`、`HMDFS_AGENT_LOGS[0..2]`），
  并与 watchdog 配置一致。

### 13.2 配置示例与关键校验

完整示例见 `HorcruxSourceCode/hmdfs_vm_watchdog.example.json`。`campaign`
共 19 个必填字段：

- `run_dir`、`feedback_dir`、`fuzzer_config`：规范化绝对路径，不得与
  `mounts`/`sources`/`caches`/`baselines` 重叠；
- `mounts`、`sources`、`caches`、`baselines`、`agent_logs`：各为 3 个互不重复的
  规范化非根绝对路径；`mounts`/`sources`/`caches`/`baselines` 两两互不包含，
  `agent_logs` 不得与这四组目录重叠；
- `agent_bin`：规范化绝对路径且 basename 含 `local3`；`agent_pattern`：无空白且含 `local3`；
- `cids`：3 个互不重复的非空 CID（每条不超过 64 字节，不含 `;`、`/`、空白或占位符）；
- `init_ip`：合法 IPv4（如 `"127.0.0.1"`）；`base_port`：`1..65533` 整数（确保 `base_port+2 <= 65535`）；
- `top_marker`：单个路径分量（默认 `"merge_view"`）；
- `segment_sec`（如 `"10m"`）、`total_fuzz_sec`（如 `"72h"`）、
  `hard_mount_age_sec`（如 `720`）、`stall_timeout_sec`（默认 `480`，高于
  `360s` 单轮超时 + `70s` HMDFS oracle）、`fuzz_checkpoint_interval_sec`（`10`）。

### 13.3 首次启动与接管

1. Host 首次启动 VM：
   ```bash
   sudo python3 /path/to/HorcruxSourceCode/hmdfs_vm_watchdog.py \
     --config /etc/horcrux-vm-watchdog/hmdfs-vm1.json \
     --launch-vm-only
   ```
2. SSH 登录 VM，按 [`../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/HMDFS_CAMPAIGN.md)
   用 `--initial-setup --initial-seed-sources ...` 启动首次 HMDFS campaign，
   确认 `<run_dir>/campaign/campaign_state.json` 已生成；
3. Host 启动 HMDFS watchdog：
   ```bash
   sudo python3 /path/to/HorcruxSourceCode/hmdfs_vm_watchdog.py \
     --config /etc/horcrux-vm-watchdog/hmdfs-vm1.json
   ```

### 13.4 VM 重启后的 guest 恢复顺序（`hmdfs_vm_guest_recover.sh`）

与 NFS 相同，先完成 29 参数与文件存在检查、`campaign.lock` 已运行保护、
`recovery_pending.json` 优先的完成保护、获取 `watchdog-recovery.lock`（fd 9，
所有子命令均关闭 fd 9 并重定向 `< /dev/null`）、`run_hmdfs_campaign` 参数与
`fuzzer_config` preflight、以及清除环境后的 `restore.conf` 全量一致性核验：

- **存在 `recovery_pending.json`**：跳过手动 restore，直接后台启动
  `run_hmdfs_campaign.py`（不带 `--initial-*`），由 runner 执行 pending recovery；
- **不存在 `recovery_pending.json`**：
  1. 以 `HORCRUX_MOUNTS`（3 条 `<mount>/<top_marker>`）、`HORCRUX_DFS_TYPE=hmdfs`、
     `HORCRUX_TOP_MARKER`、`HORCRUX_RESTORE_CONF` 执行 `restore/restore_hmdfs.sh`
     （停残留 agent、卸载、rsync 3 baselines -> 3 sources、drop caches、挂载 3 个 HMDFS、
     启动 3 个 `hmdfs_agent_local3`）；
  2. 执行 `restore/setup_hmdfs.py ... --check --wait --settle`，轮询等待 3 个监听端口、
     `merge_view` 及全部 `device_view/<remote_cid>` 上线并完成 3s post-online settle；
  3. 后台启动 resume `run_hmdfs_campaign.py`（日志追加到
     `<run_dir>/campaign/watchdog-resume.log`），3 秒存活确认后按相同契约输出
     `status=started` / `run_pid=<pid>`（或 `status=already_complete`）。

## 14. OrangeFS 后端说明（单机 3-server / 3-`pvfs2fuse`）

OrangeFS 后端复用未修改的 `vm_watchdog_core.py`，新增：

- 宿主机入口：`HorcruxSourceCode/orangefs_vm_watchdog.py`
- Guest 恢复脚本：`HorcruxSourceCode/orangefs_vm_guest_recover.sh`（24 参数）
- 配置模板：`HorcruxSourceCode/orangefs_vm_watchdog.example.json`
- Campaign 运行与配置见 [`../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/ORANGEFS_CAMPAIGN.md)

### 14.1 关键约束与恢复顺序

- `campaign` 共 18 个必填字段：`run_dir`、`feedback_dir`、`fuzzer_config`、
  `mounts[0..2]`、`fifos[0..2]`、`servers[0..2]`（3 个不同 IPv4，默认
  `127.0.0.2/3/4`）、`port`（`1..65535`，默认 `3334`）、`fs_name`、
  `server_root`、`server_bin`、`fuse_bin`、`top_marker`、`segment_sec`、
  `total_fuzz_sec`、`hard_mount_age_sec`、`stall_timeout_sec`、
  `fuzz_checkpoint_interval_sec`、`recover_reset_ucov`（`on-ucov-failure|always`，
  禁止 `never`，因 VM 重启后原 SysV ucov shmid 必然失效）；
- `mounts`、`server_root`、`fifos` 之间两两互不重叠；`run_dir` 与 `feedback_dir`
  可相同（与示例配置一致），但二者以及 `fuzzer_config` 均不得与 `mounts`、
  `server_root`、`fifos` 或保留 ucov 路径（`/root/horcrux-ucov-pool.json`、
  `/root/areas`、`/root/areas-collect`）重叠，且 `mounts` / `server_root` /
  `fifos` 也不得与保留 ucov 路径重叠；
- Guest 恢复脚本（`orangefs_vm_guest_recover.sh`）先补齐非交互 SSH 的标准 `PATH`，
  获取 `watchdog-recovery.lock`（`exec 9>>`）并持锁后复检 `campaign.lock` 与完成守卫；
  preflight 校验 `--orangefs-fuse-bin`（省略时按默认 `/opt/orangefs/bin/pvfs2fuse`
  比对 `--fuse-bin`）和 `--orangefs-trace-root`，并在隔离环境下校验 `restore.conf`
  中的 `ORANGEFS_BASELINE`（绝对路径、无 `..`、非 `/`、不与 `mounts`/`server_root`
  重叠；仅规范化 FUSE 挂点父目录避免死挂点阻塞）、`TOP_GUARD_MARKER`（禁止显式置空
  `""`）与 `ORANGEFS_TOP_OVERRIDE`；
- Guest 重启后若不存在 `recovery_pending.json`，由于重启前 SysV shm 池已清空，
  `orangefs_vm_guest_recover.sh` 先执行 `setup_orangefs.py --rebootstrap --reset-ucov`
  （日志写入 `<run_dir>/campaign/watchdog-setup.log`，重建 ucov 池、启动 broker、
  格式化并启动 3 个 `pvfs2-server`、挂载 3 个 `pvfs2fuse` 并校验 `SYSV` 映射），
  推进 `coverage_epoch`，再以 `HORCRUX_RESTORE_DRY_RUN=0` 执行 `restore_orangefs.sh`
  恢复 baseline，最后后台脱离拉起 `run_orangefs_campaign.py`。

## 15. GlusterFS 后端说明（单机 1-`glusterd` / 3-brick / 3-FUSE）

GlusterFS 后端同样复用未修改的 `vm_watchdog_core.py`，新增：

- 宿主机入口：`HorcruxSourceCode/glusterfs_vm_watchdog.py`
- Guest 恢复脚本：`HorcruxSourceCode/glusterfs_vm_guest_recover.sh`（17 参数）
- 配置模板：`HorcruxSourceCode/glusterfs_vm_watchdog.example.json`
- Campaign 运行与配置见 [`../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md)

### 15.1 关键约束与恢复顺序

- `campaign` 共 13 个必填字段：`run_dir`、`feedback_dir`、`fuzzer_config`、
  `mounts[0..2]`、`fifos[0..2]`、`setup_server`（合法主机名或 IPv4，单机客户端
  挂载允许 `127.0.0.1`）、`setup_volume`、`top_marker`、`segment_sec`、
  `total_fuzz_sec`、`hard_mount_age_sec`、`health_interval_sec`、
  `recover_reset_ucov`（`on-ucov-failure|always`，禁止 `never`，因 VM 重启后
  原 SysV ucov shmid 必然失效）；
- 必须满足 `0 < segment_sec < hard_mount_age_sec < 600`（与
  `run_glusterfs_campaign.py` 一致，避免触碰 GlusterFS ASan build 的 600s
  synctask idle-worker CHECK），且 `health_interval_sec > 0`；
- `mounts`、`fifos` 两两互不重叠；`run_dir` 与 `feedback_dir` 可相同（与示例配置
  一致），但二者以及 `fuzzer_config` 均不得与 `mounts`、`fifos` 或保留 ucov 路径
  （`/root/horcrux-ucov-pool.json`、`/root/areas`、`/root/areas-collect`）重叠，
  且 `mounts` / `fifos` 也不得与保留 ucov 路径重叠；
- 前提条件：VM 内已按 `GLUSTERFS_MANUAL_SETUP.md` 部署插桩版 GlusterFS
  （`/usr/local/sbin`）、Horcrux `libucov.so` 及 `glusterd` 的 `UCOV_ROLE=server`
  systemd drop-in，且 1x3 volume 已初始化；`fuzzer_config` 路径须与实际编辑的
  配置一致（示例指向 `/home/HorcruxSourceCode/restore/gfs_campaign1.fuzzer.json`）；
- 启动与接管：首次用 `glusterfs_vm_watchdog.py --config <cfg> --launch-vm-only`
  冷启动 VM，SSH 登录后按 `GLUSTERFS_CAMPAIGN.md` 启动首次 campaign，待
  `campaign_state.json` 生成后在 host 运行 `glusterfs_vm_watchdog.py --config <cfg>`；
- Guest 重启后的恢复顺序（`glusterfs_vm_guest_recover.sh`）：
  1. 补齐非交互 SSH 的 `PATH`（确保 `/usr/local/sbin` 位于 `/usr/sbin` 之前并
     `export PATH`，使 `setup_glusterfs.py` 与后台 runner 都能命中插桩版二进制）；
  2. 校验 17 参数非空与脚本存在、`campaign.lock` 已运行保护、
     `recovery_pending.json` 优先的完成保护、获取 `watchdog-recovery.lock`
     （`exec 9>>` 追加打开，所有子进程和后台 runner 均关闭 `9>&-`）并在持锁后
     复检 `campaign.lock` 与完成守卫；
  3. 以 `run_glusterfs_campaign._parse_args` / `_load_fuzzer_config` preflight
     校验全部参数、`--top-marker`（及启用 `--trace-bin` 时的
     `--glusterfs-trace-root`）一致、以及 `--restore-cmd` 调用
     `restore_glusterfs.sh`；在隔离环境下校验 `restore.conf` 中的
     `GLUSTER_BASELINE`（绝对路径、无 `..`、存在、非 `/`、不与 `mounts` 重叠；
     校验时只规范化挂点父目录，不穿透可能卡死的 FUSE 挂点）、已定义时的
     `TOP_GUARD_MARKER`（禁止显式置空 `""` 关闭守卫）及 `GLUSTER_TOP_OVERRIDE`；
  4. **存在 `recovery_pending.json`**：跳过手动 rebootstrap/restore，直接后台拉起
     `run_glusterfs_campaign.py`（由 runner 执行 pending recovery；因禁止了
     `recover_reset_ucov=never`，stale ucov pool 会自动回退 `--reset-ucov`）；
  5. **不存在 `recovery_pending.json`**：执行 `setup_glusterfs.py --rebootstrap --reset-ucov`
     （日志追加到 `<run_dir>/campaign/watchdog-setup.log`，避免后台子进程继承
     SSH stderr；失败时回显尾部 50 行），若 `campaign_state.json` 已存在则原子
     递增 `coverage_epoch`，确保 `<mount_0>/<top_marker>` 存在后带
     `HORCRUX_RESTORE_DRY_RUN=0` 执行 `restore_glusterfs.sh` 恢复 baseline，
     最后脱离后台启动 `run_glusterfs_campaign.py` 并经 3s 存活确认返回
     `status=started` / `run_pid=<pid>`。
