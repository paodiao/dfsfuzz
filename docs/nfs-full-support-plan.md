# NFS 1 server + 3 clients 全功能支持实施计划

> **历史文档（2026-11）**：多 VM NFS 全功能实施计划，不是当前单机 runbook。
> 当前 NFS 单机 3-mount 运行见
> [`HorcruxSourceCode/RUN_NFS_48H.md`](../HorcruxSourceCode/RUN_NFS_48H.md)；
> restore 脚本见
> [`HorcruxSourceCode/restore/README.md`](../HorcruxSourceCode/restore/README.md)；
> 文档索引见 [`README.md`](README.md)。

> 状态：已实现；tracer 正常路径字段矩阵已在目标 VM 验证通过，待 D2 4-VM
> 日期：2026-11-26（2026-11-27 更新验证结果）
> 范围：NFSv4.2，1 server + 3 clients（4 VMs），GlusterFS v1 同级的 22-call 功能集（FuncID 0–20 槽位，NFS 不发 15、实际 20 个），CSAN on、C2SAN off、server/client feedback on，normal（non-fault）模式。
> 依据：`docs/glusterfs-adaptation-plan.md`、`docs/glusterfs-tracer-implementation-spec.md`、`docs/glusterfs-config-and-scripts.md`、`docs/executor-file-tree-restore.md`、`docs/glusterfs-nfs-adaptation-plan.md`，以及 2026-11-25/26 的 5.15 VM 实测结果。
>
> 单机 3-client 变体（1 nfsd + 3 个 loopback server address + 每 mount
> 独立 UTS hostname）见 `docs/single-host-multi-client.md`；本文仍是
> 1 server + 3 client VM。

标记约定：

- **[已确认]**：已有源码依据或 VM 实测证据。
- **[待决策]**：计划中必须明确选择，否则实现会分叉。
- **[待验证]**：设计合理，但尚未在目标 VM 或 1-3 环境验证。
- **[风险]**：可能影响正确性、稳定性或工作量的已知问题。

---

## 0. 结论摘要

1. **[已确认]** NFS 5.15 的 static 函数可以被 kprobe：`nfs_readdir`、`nfs_opendir`、`nfs_closedir`、`nfs_fsync_dir`、`nfs4_file_open`、`nfs4_file_flush`、`nfs_get_link`、`nfs4_proc_readlink` 等全部注册成功；不需要 `CONFIG_FUNCTION_TRACER` / fentry。
2. **[已确认]** 主路径 probe 已逐个命中：`nfs_atomic_open`、`nfs4_file_open`、`nfs_file_read/write/fsync/release`、`nfs_lookup`、`nfs_mkdir/rmdir/unlink/rename/link/symlink`、`nfs_get_link`、`nfs_opendir/readdir/closedir`、`nfs_getattr`、`nfs_setattr`。
3. **[已确认]** NFSv4.2 xattr 端到端可用：`nfs4_xattr_get_nfs4_user` / `nfs4_xattr_set_nfs4_user` 均命中；`getxattr` 返回正确值；server export 必须 `rw` + `no_root_squash`，底层文件系统必须支持 `user.*`。
4. **[已确认]** O_CREAT 的 negative-dentry 路径不走 `nfs4_file_open`，而走 `nfs_atomic_open -> nfs_finish_open -> do_open`；`nfs4_file_open` 的源码注释明确只处理 cached positive dentry。create/open 需要按路径分别依赖 `nfs_atomic_open`（新文件/race）和 `nfs4_file_open`（positive dentry）。
5. **[已确认]** `nfs4_file_flush` 不是 release，且一次 close 可能多次命中；不纳入 DAG，RELEASE 用 `nfs_file_release`（目录用 `nfs_closedir`）。
6. **[已确认]** `nfs_readdir`、`nfs_file_read`、`nfs_file_fsync` 都会一次用户操作命中多次；v1 不做按 syscall 去重，保持与 GlusterFS “每个底层请求一个事件”一致，只保留诊断计数。
7. **[已确认]** NFS 事件可以复用 HMDFS 的 108-byte wire inode 事件（C/ring 结构 112 bytes）和 `parseHmdfsTraceEvents`；不需要 GlusterFS 1228-byte path 事件，也不需要在 BPF 里做 dentry 路径遍历。路径由 DAG 从调用参数 / fd provenance / inode→fsMd 反查得到。
8. **[已决]** `nfs_atomic_open`/`nfs4_file_open` 的 CREATE/FILE_OPEN 映射：按 `FMODE_CREATED` + `O_TRUNC` 区分 create / truncate / pure open，`FuncCreate` 表示“创建或截断型 open”；`creat` existing O_TRUNC 也映射 CREATE。**v1 不修改 `callFuncClass` / `callFuncClasses`，不碰 seed/mutation**；GlusterFS 已有的 flags-ambiguous open 门控（`cellInModel`/`shapeDrainedLocked`/`TestCoverageFoundTemporalGate`）直接复用。
9. **[风险]** 现有 Go 代码有大量 `Profile.Name == "glusterfs"` 硬编码，覆盖 planner、coverage、DCT、generation、mutation、seed、checker、CSAN。NFS 不能简单再加 `|| nfs`；必须先加 profile 能力位，否则会散落分支、行为不一致。
10. **[已修] 现有 NFS 镜像构建脚本不足以支撑可复现的 1-3 全功能**：`nfs-create-image.sh` 默认 minimal，未安装 `rsync`、`sshpass`、`attr`；未创建 `/root/nfs-server`、`/root/nfs-client`、`/etc/exports`。v1/D2 使用已手工准备、验证过的默认 `stretch.qcow2`，不重建；`nfs-config.sh` / `nfs-node-up.sh` 已改为幂等 start、失败退出、`ensure_statd`，并新增 `nfs-remount.sh` 承担每轮 client remount。**运行脚本不需要烘进镜像**：syz-manager 每次启动 VM 会自动把 `src/dfs-config/nfs/*.sh` scp 到 `/root`。

### 0.1 写计划时发现的关键错误/遗漏

1. **[已修正] 5.15 namespace probe 参数偏移**：`nfs_mkdir`、`nfs_symlink`、`nfs_rename` 的第一个参数是 `struct user_namespace *mnt_userns`，`dir`/`old_dir` 在 PARM2，dentry 在 PARM3。最初按 HMDFS 习惯假设 dir 是 PARM1，会导致 BPF 读到 `mnt_userns`，事件 inode/mode/entry 全部错。已按内核源码修正 §4.3.3。
2. **[已修正] `nfs4_xattr` 两个 handler 签名不对称**：get 的 inode 是 PARM3，set 的 inode 是 PARM4（set 多了 `mnt_userns`）；不能用一个宏共用 arg 位置。
3. **[已确认] `nfs4_file_open` 不创建文件**：源码在本地 `openflags` 清 `O_CREAT|O_EXCL`，negative-dentry O_CREAT 走 `nfs_atomic_open`；positive dentry 的 O_CREAT（含 O_TRUNC）仍走 `nfs4_file_open`。create/open 必须双入口。
4. **[已确认] `nfs4_file_flush` 不是 release**：一次 close 可能多次命中；RELEASE 必须用 `nfs_file_release` / `nfs_closedir`。
5. **[已知近似，不纳入 v1] `callFuncClass` 没有 flags**：`open(O_CREAT)` 的 CREATE 事件可能超出 `callFuncClass("open")=FILE_OPEN` 的预测。GlusterFS 已在 coverage 层用 flags-ambiguous open 门控处理（`cellInModel`/`shapeDrainedLocked`/`TestCoverageFoundTemporalGate`），NFS 复用同一门控；不在 v1 改 `callFuncClass`，避免动 seed/mutation。
6. **[实现缺口] `glusterfs` 硬编码**：`BuildVertices`、coverage、directed、DCT、generation、mutation、seed、checker 都有 `Name=="glusterfs"`；NFS 需要能力位，不能逐处加 `|| nfs`。
7. **[已修] NFS 镜像/脚本**：构建脚本 minimal 缺 rsync/sshpass/attr/exports/目录/密码；v1 默认镜像依赖手工补齐，D2 前必须检查；运行时脚本已改为幂等 start、失败退出、`ensure_statd`；每轮 client remount 由新增的 `nfs-remount.sh` 负责。运行时 `.sh` 由 manager 每次启动 VM 自动 scp，不需要预先放进镜像。
8. **[简化] NFS 不需要新 parser**：`parseTraceEvents` 的 default 就是 HMDFS/NFS 的 108-byte wire parser；NFS 事件格式复用即可。
9. **[已决] 返回值语义**：`int`/`ssize_t` 的 0/正数=成功、负数=失败；指针用有效指针/NULL=成功、`ERR_PTR`=失败；`-EOPENSTALE`/`-ECHILD` 是重试信号，tracer 丢弃；`-ESTALE` v1 保留为 `RetFailure`（与 GlusterFS 一致），D2 观察重复；不改 `bucketizeRet`。详见 §4.5.1。

### 0.2 v1 运行参数冻结

| 项 | 值 | 状态 |
|---|---|---|
| topology | 1 server + 3 clients，4 VMs | **冻结** |
| client mount | `vers=4.2,timeo=1,retrans=1,soft` | **冻结**（不传额外 mount opts；`timeo/retrans` 仅在 D2 实测到假 EIO 时再调大） |
| `dfs_setup_params` | `"3 ''"` | **冻结**（`3` 是 client 数；`''` 是空 mount_opts 占位，不是挂载选项） |
| server export | 默认镜像 `/etc/exports` 原样（通常 `async,rw,fsid=0,no_root_squash`）；`sync/no_subtree_check/insecure` 可选 | **不重建；v1/D2 先不改** |
| client `sync` | 不写（默认 `async`） | **冻结** |
| `nocto` | 不用（保留默认 cto） | **冻结** |
| `actimeo` | 不写（默认 file 3/60s、dir 30/60s） | **冻结** |
| failure injection | 关闭（`net_failure=false`、`node_crash=false`） | **冻结** |
| `MetadataDelayMs` | `10000` | **冻结**（用户选择；原版是 0s，10s 只是多等、不会更容易不一致） |

> **重要更正**：原版 `Monarch-master-bak` **没有** `MetadataDelayMs`/`metadata_delay_ms`；`reply_execute()` 里 `clt_finish()` 之后直接 `write_metadata()`，`write_metadata()` 只等所有 client `executionsFinish`，然后立刻遍历，没有 `usleep`。当前 repo 的 `defaultMetadataDelayMs`（glusterfs 10s、else 30s）是后来为 HMDFS/GlusterFS 加的补丁，不是原版 Monarch。原版 NFS 是 0s；用户当前选择 10s，功能上只会更稳、不会更差，代价是每轮多等。

> **server export 不用强改**：默认镜像里的 `/etc/exports` 原版已验证可用（通常 `async,rw,fsid=0,no_root_squash`）。`sync` 影响的是 durability/commit，不是 GETATTR 的可见性；对 CSAN 的 mtime/nlink 比较不是必需。`no_subtree_check`/`insecure` 也是可选加固/兼容项。v1/D2 先沿用默认镜像；只有 D2 实测到 server 端提交/可见性问题，再在 `nfs-config.sh` 里临时改 `sync`，不重建镜像。

> v1 不传 `noac`：client mount 就是默认 `vers=4.2,timeo=1,retrans=1,soft`，保留默认 attribute cache + cto。原版 `all-config/nfs/1-2` 就是默认 mount + `enable_csan=true`；我们额外加 10s settle。只有 D2 出现非 `.nfs` 的 stale-attr mtime/nlink 差异时，才把 `noac` 作为 fallback，不改 v1 默认。

---

## 1. 目标与非目标

### 1.1 目标

- NFS topology：1 server + 3 clients，共 4 个 fuzzing VM；`server_num=1`、`fuzzing_vms=4`、`vm.count=4`。
- NFS 版本：NFSv4.2；client mount `vers=4.2,timeo=1,retrans=1,soft`（不传额外 mount opts）。
- 功能集：与 GlusterFS v1 同级。
  - FuncID 0–14 全部覆盖。
  - FuncID 16 LINK、17 SYMLINK、18 READLINK、19 GETXATTR、20 SETXATTR 全部覆盖。
  - 22 个 call：`open, read, write, close, stat, pread64, pwrite64, fsync, fdatasync, truncate, getdents64, rename, mkdir, rmdir, creat, unlink, chmod, link, symlink, readlink, getxattr, setxattr`。
- CSAN：`enable_csan=true`，client-client 一致性检查；`enable_c2san=false`。
- Feedback：`enable_server_feedback=true`、`enable_client_feedback=true`；DAG feedback 对 NFS 启用。
- normal mode：`net_failure=false`、`node_crash=false`。
- 文件树恢复：server-side logical restore；server 本地 `rm -rf + rsync` 到 export root，clients 只等 barrier，restore 后 remount 清缓存；固定测试根 `/root/nfs-client/eifuzz_root`。
- 目标机器：`stretch.qcow2` + `kernel-5.15-nfs-bzImage`；单 VM 手工验证与 4-VM 集成均使用同一套 tracer/事件格式。

### 1.2 非目标

- NFSv3、pNFS、NFS over RDMA。
- server-side CSAN / server fsMd 对等比较；本计划只做 client 一致性 + server coverage feedback。
- fault / crash 模式（`syz_failure_*`）、C2SAN、网络分区、节点 crash。
- 在 BPF 中解析完整 dentry 路径。
- 修改内核源码或内核 `.config`；当前 `nfsbugs/.config` 已满足 kprobe/BTF/NFSv4.2/xattr 需求。
- 论文修改；论文工作另行处理。

---

## 2. 已验证事实（5.15 VM）

### 2.1 内核与 probe

- 当前 VM：Linux 5.15（`uname` 为用户切换后的 5.15 NFS kernel）。
- `nfsbugs/.config` 关键项：
  - `CONFIG_NFS_FS=y`、`CONFIG_NFS_V4=y`、`CONFIG_NFS_V4_2=y`、`CONFIG_NFS_V4_SECURITY_LABEL=y`
  - `CONFIG_NFSD=y`、`CONFIG_NFSD_V4=y`、`CONFIG_NFSD_V4_2_INTER_SSC=y`
  - `CONFIG_KALLSYMS_ALL=y`、`CONFIG_KPROBES=y`、`CONFIG_KPROBE_EVENTS=y`、`CONFIG_BPF_EVENTS=y`、`CONFIG_PERF_EVENTS=y`
  - `CONFIG_DEBUG_INFO_BTF=y`、`CONFIG_DEBUG_INFO_BTF_MODULES=y`
  - `CONFIG_TRACING=y`、`CONFIG_FTRACE=y`
  - `CONFIG_FUNCTION_TRACER` 未设置；不影响 kprobe。
  - `CONFIG_EXT4_FS=y`、`CONFIG_TMPFS_XATTR=y`。

已注册成功的 static probe（`/sys/kernel/tracing/kprobe_events`）：

```text
nfs_readdir
nfs_opendir
nfs_closedir
nfs_fsync_dir
nfs4_file_open
nfs4_file_flush
nfs_get_link
nfs4_proc_readlink
```

后续整轮测试还注册并命中了：

```text
nfs_atomic_open
nfs4_file_open
nfs_file_release
nfs_file_read
nfs_file_write
nfs_file_fsync
nfs_lookup
nfs_unlink
nfs_mkdir
nfs_rmdir
nfs_symlink
nfs_link
nfs_rename
nfs_get_link
nfs_getattr
nfs_setattr
nfs4_xattr_get_nfs4_user
nfs4_xattr_set_nfs4_user
```

### 2.2 命中与语义

| 操作 | 命中 | 结论 |
|---|---|---|
| `ls` | `nfs_opendir` → `nfs_readdir` ×2 → `nfs_closedir` | 目录三段成立；readdir 可能多次（getdents 取条目 + EOF） |
| `cat existing` | `nfs4_file_open` → `nfs_file_read` → `nfs4_file_flush` → `nfs_file_release` | 普通 open 走 `nfs4_file_open`；release 一次 |
| `touch new` | `nfs_atomic_open` → `nfs4_file_flush` ×2 → `nfs_file_release` | O_CREAT 走 atomic_open；flush 不进 DAG |
| `dd of=new conv=fsync` | `nfs_atomic_open` → `nfs_file_write` → `nfs_file_fsync` ×2 → `nfs_file_release` | atomic_open + write + fsync；fsync 可能多次 |
| `ln -sf` / `readlink` | `nfs_lookup` + `nfs_symlink`；`readlink` → `nfs_get_link` | symlink/readlink 成立 |
| `ln` hardlink | `nfs_lookup` + `nfs_link` | hardlink 成立 |
| `mv` | `nfs_lookup` + `nfs_rename` | rename 成立 |
| `rm` / `mkdir` / `rmdir` | `nfs_unlink` / `nfs_lookup` + `nfs_mkdir` / `nfs_rmdir` | 元数据成立 |
| `truncate` | `nfs_setattr` | truncate 走 setattr |
| `stat` | `nfs_getattr` | stat 成立 |
| xattr set/get | `nfs4_xattr_set_nfs4_user` / `nfs4_xattr_get_nfs4_user` | user.* 专用入口命中；无 nfsd/vfs 噪声 |

补充实测：

- 函数入口命中的记录只证明 probe 能挂上；参数偏移读对需要用 `stat` inode 对照。2026-11-27 已用 `nfs-trace-test --all` 验证 `nfs_mkdir`/`nfs_symlink`/`nfs_rename` 的 `Ino`/`EntryIno`/`i_mode`，见 §13.2.1。
- `nfs4_file_flush` 在 `touch` / `dd` 中多次命中，但 `nfs_file_release` 只一次；flush 不能映射成 RELEASE。
- `nfs_readdir` 在一次 `ls` 中 2 次；`nfs_file_read` 在一次 `cat` 中可能 2 次（读数据 + 读 EOF）；`nfs_file_fsync` 在 `dd conv=fsync` 中 2 次。v1 接受这些重复，不做按 syscall 去重。
- `nfs_get_link` 命中，`nfs4_proc_readlink` 未命中（读 RPC 层，不是 VFS readlink 入口）；READLINK 用 `nfs_get_link`。
- `nfs_fsync_dir` **已实测触发（2026-11-27）**：目录 fd + `fsync` 命中 `nfs_fsync_dir`；普通文件 `fsync` 命中 `nfs_file_fsync`。它是 5.15 `fs/nfs/dir.c:1209-1220` 的 dummy fsync：只有目录 fd + `fsync` 才进入，函数直接 `return 0`、不发 RPC。普通文件 `fsync/fdatasync` 仍由 `nfs_file_fsync` 覆盖，所以它缺失只影响“目录 fsync”这一条事件，不影响 22-call 的 FSYNC 主路径。
- `nfs4_file_open` 的源码注释：

```text
If no cached dentry exists or if it's negative, NFSv4 handled the
opens in ->lookup() or ->create().
We only get this far for a cached positive dentry.
```

- `nfs_atomic_open` 的 O_CREAT 路径：

```text
nfs_atomic_open()
  -> nfs_finish_open()
       -> finish_open(file, dentry, do_open)
            -> do_open()   // 只做 nfs_fscache_open_file
```

`do_open()` 不是 `nfs4_file_open()`，所以 touch/dd 不会命中 `nfs4_file_open`。

### 2.3 xattr

- NFSv4.2 client-server xattr 端到端成功：`setxattr(user.test)=0`，`getxattr=1`。
- `nfs4_xattr_get_nfs4_user` / `nfs4_xattr_set_nfs4_user` 均命中；handler probe 只覆盖 `user.*`，天然避开 `security.selinux` 和 server 端 ext4 查询。
- `nfs42_proc_setxattr` / `nfs42_proc_getxattr` 也命中；但 `nfs42_proc_getxattr` 可能被 client xattr cache 跳过，不能作为唯一 syscall 级事件。
- 手工用 `noac` 时，实测连续 `getxattr` 仍走 RPC：`nfs_refresh_inode` 在 `NFS_CAP_XATTR` 时会设置 `NFS_INO_INVALID_XATTR`，导致 xattr cache 被 invalidate。v1 **不再用 `noac`**；默认 mount 下连续 `getxattr` 仍可能命中 client xattr cache 而不走 RPC，必要时通过 setxattr/stat 制造 invalidate。默认 mount 下的 `setxattr`/`getxattr` 事件已于 2026-11-27 实测命中，见 §13.2.1。
- `vfs_getxattr` 会命中：`stat` 的 SELinux `security.selinux`、server 端 `nfsd` 对 ext4 的查询都会出现；只适合作为诊断/兜底，需要 NFS magic + `user.` 前缀过滤。
- `listxattr` / `llistxattr` **已实测（2026-11-27）**：`setxattr(user.eifuzz3)` 成功，`listxattr`/`llistxattr` 返回 `system.nfs4_acl user.eifuzz3`，`getxattr` 值正确。metadata 收集（`getmetadata.h:87/99` 的 `listxattr`/`llistxattr`）可用；`system.nfs4_acl` 已在 `getmetadata.h` 过滤（见 §10.1），否则 CSAN 会拿 NFS ACL 做客户端比较。关键不是“能不能调用”，而是 NFSv4.2 在 server 未宣称 `FATTR4_WORD2_XATTR_SUPPORT` 时 `nfs4_listxattr_nfs4_user()` **返回 0**（`fs/nfs/nfs4proc.c:7854-7855`），`file_xattr` 会静默得到空 xattr 集，CSAN 的 xattr 比较变成空集对空集。

### 2.4 mount / server

- 单 VM loopback 已验证：

```bash
mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.1:/ /tmp/nfs-mnt.XXXXXX
```

- server export 形态：

```text
/root/nfs-server *(async,rw,fsid=0,no_root_squash)   # 原版镜像形态；v1/D2 沿用，不强制 sync，见 §8.1
```

`fsid=0` 是 NFSv4 pseudo-root；客户端挂 `server:/` 才会映射到 `/root/nfs-server`。`/srv/nfs-test` 在 pseudo-root 之外，NFSv4 挂载会 `ENOENT`。
- `nfsd` 启动日志：`NFSD: starting 90-second grace period`；`/proc/fs/nfsd/threads=8`。
- 5.15 `net/sunrpc/svc.c:572` 仍有：

```c
BUG_ON(!list_empty(&serv->sv_permsocks));
```

如果 `svc_destroy` 在 TCP 2049 bind 失败/旧 nfsd 未清干净时触发，会 panic。**normal restore 和 node-up 不应无条件 restart nfsd。**
- 之前 6.6 的 panic 是同类错误路径；5.15 也有同样 `BUG_ON`，不能假设 5.15 自动安全。

### 2.5 镜像

- `src/dfs-config/nfs/nfs-create-image.sh`：
  - `RELEASE=stretch`（Debian 9，不是 Ubuntu focal）。
  - 默认 `FEATURE=minimal`，`ADD_PACKAGE`（含 git/tcpdump 等）不会安装。
  - `PREINSTALL_PKGS` 不含 `rsync`、`sshpass`、`attr`。
  - 只 `apt-get install nfs-kernel-server`，没有创建 `/root/nfs-server`、`/root/nfs-client`、`/etc/exports`，也没有 disable `nfs-kernel-server`。
- 当前 VM 能跑是因为镜像被手工改过（存在 `/root/nfs-server` export、perl、nfs-kernel-server 等）。这不满足可复现构建。
- stretch 已 EOL；重建镜像需要 `archive.debian.org` 或预构建镜像，不能在 stretch 里塞 focal 包。

---

## 3. 总体架构

```text
server VM (index 0)
  executor: empty program, no NFS client mount
  nfsd: export /root/nfs-server (fsid=0, rw, no_root_squash)
  nfs_trace: 不 attach，只写 count=0 trace header
  feedback: server coverage (KCOV) via empty server program
  restore: 本地 rm -rf + rsync /home/baseline/nfs/ -> /root/nfs-server/eifuzz_root
           （server 是唯一 restorer；clients 只等 barrier）

client VMs (index 1..3)
  executor: syz-executor cwd /root/nfs-client/eifuzz_root
  mount: server:/ -> /root/nfs-client (vers=4.2,timeo=1,retrans=1,soft)
  nfs_trace: kprobe/kretprobe on NFS client VFS functions
  output: [program][trace 108B wire events][fsMd]
  restore: barrier only；restore 完成后 remount 清 dentry/attr cache
  feedback: client coverage + DAG pairs

manager / fuzzer (host)
  config 1-3, profile nfs
  IPC parseHmdfsTraceEvents (108B wire)
  BuildVertices -> ExtractPairsFor -> coverage/DAG feedback
  ConcFSCheck client-client (CSAN)
```

路径约定：

```text
client mount root       /root/nfs-client
client test root        /root/nfs-client/eifuzz_root
client metadata root    /root/nfs-client/eifuzz_root
server export root      /root/nfs-server
server test root        /root/nfs-server/eifuzz_root
server metadata root    /root/nfs-server/eifuzz_root（本版 lfs_based=false，实际不收集）
restorer                server executor_index == 0（本地 rsync）
clients                executor_index 1..3（barrier + post_restore remount）
```

---

## 4. NFS tracer 设计

### 4.1 事件格式：复用 HMDFS 事件（112-byte C struct / 108-byte wire）

**[已确认] 推荐方案：NFS 使用与 HMDFS 相同的 wire 事件布局（108 bytes；内存中的 C 结构是 112 bytes），不新建 1228-byte path 事件。**

> 108 bytes 是 **wire format**；C 结构因为 `i_mode` 后的 4-byte 对齐 padding 是 112 bytes，但序列化时不写 padding。NFS 的 BPF/CC 必须单独实现自己的 probe 集合、entry_state、5.15 参数位置和过滤规则；不能直接编译/复用 `hmdfs_trace.bpf.c`。共用的只有事件结构布局、`nfs_trace.cc` 的收集/排序/头部写法和 `parseHmdfsTraceEvents`。

```c
struct nfs_trace_event / merge_trace_event {
    u64 timestamp;   // kretprobe 时间
    u32 func_id;     // 0..14, 16..20
    s32 ret;         // 原始返回/归一化返回
    u64 ino;         // target inode；MKDIR/LOOKUP 为 parent，RENAME 为 old parent；
                     // CREATE 的 Ino 取决于路径（见 §4.3.1）
    u64 args[6];     // 保留，0
    u64 off;         // read/write 位置；truncate 新大小；其他 0
    u64 size;        // entry 时 i_size
    u64 entry_ino;   // mkdir/create/rename/lookup 的 entry inode
    u32 i_mode;      // entry/target i_mode
    u64 entry_ts;    // entry kprobe 时间
};
```

实现时在 `nfs_trace.bpf.c`/`nfs_trace.h` 加 `_Static_assert(sizeof(struct nfs_trace_event) == 112, ...)`，在 `nfs_trace.cc` 加 `static_assert(sizeof(nfs_event) == 112, ...)`；这是内存/ringbuf 结构的大小。wire 序列化按字段写出，不写 4-byte padding，因此记录是 108 bytes；任何字段增删/对齐变化都必须同时检查 parser 和 112-byte static assert。

理由：

- NFS 没有 FUSE 那样的用户态 path 结构；在 BPF 里走 `dentry->d_parent` 路径遍历会引入竞争、截断和 verifier 复杂度。
- Go 侧已经有 “调用参数优先、fd provenance 兜底、inode→fsMd 反查” 的 DAG 路径机制；NFS 正好复用。
- `pkg/ipc/parseHmdfsTraceEvents` 已经按 108-byte wire 解析；NFS 不需要新增 wire parser，只需要让 executor 输出同样的 108-byte 记录。
- **注意**：Go 侧 `HmdfsTraceEvent` 结构里的 `Path/Path2/NodeID/XattrName/Truncated` 是 GlusterFS 1228-byte parser 用的扩展字段；**108-byte HMDFS wire event 没有这些字段**。NFS 走 `parseHmdfsTraceEvents`，这些字段保持空/0，不序列化。
- 因此 108 bytes wire 足够，但前提是路径/xattr name/symlink target 都从 **syscall call 参数**或 **fsMd** 取，不在事件里：

| 需求 | 108-byte wire 字段 | 来源 |
|---|---|---|
| 路径 | 无 | call 参数 / fd provenance / inode→fsMd |
| symlink target | 无 | `symlink`/`readlink` call 参数 |
| xattr name | 无 | `getxattr`/`setxattr` call 参数 |
| xattr value | 无 | fsMd `file_xattr` |
| 新建/子 inode | `entry_ino` | 返回时通过 entry 存下的 dentry 读 |
| mode | `i_mode` | 目标/entry inode，不取 syscall mode |
| size/offset | `size`/`off` | entry 时 `i_size`/`ki_pos`/`ia_size` |

**不采用**：

- GlusterFS 1228-byte path 事件：需要 `send_fuse_iov`/FUSE 边界，NFS 没有。
- 新 256/512-byte NFS path 事件：第一版收益不足，且要新增 parser/DAG 分支。
- 在 BPF 中 `bpf_d_path`：路径根、mount、dentry 生命周期和 verifier 限制都更复杂；第一版不做。

### 4.2 FuncID 映射

| FuncID | 操作 | NFS probe | 备注 |
|---:|---|---|---|
| 0 | MKDIR | `nfs_mkdir` | Ino=parent, EntryIno=new |
| 1 | CREATE | `nfs_atomic_open`（`FMODE_CREATED` 或 O_TRUNC）；`nfs4_file_open`（O_TRUNC） | 见 §4.4 |
| 2 | RMDIR | `nfs_rmdir` | Ino=target |
| 3 | UNLINK | `nfs_unlink` | Ino=target |
| 4 | RENAME | `nfs_rename` | Ino=old parent, EntryIno=source |
| 5 | WRITE | `nfs_file_write` | Off=ki_pos/O_APPEND, Size=entry i_size |
| 6 | READ | `nfs_file_read` | 同上 |
| 7 | FILE_OPEN | `nfs4_file_open`（无 O_TRUNC）；`nfs_atomic_open`（非 created 且无 O_TRUNC） | 见 §4.4 |
| 8 | DIR_OPEN | `nfs_opendir` | Mode=dir |
| 9 | GETATTR | `nfs_getattr` | `stat` |
| 10 | SETATTR | `nfs_setattr` | `chmod` / `truncate`；ATTR_SIZE 决定 Off |
| 11 | FSYNC | `nfs_file_fsync` + `nfs_fsync_dir` | 文件/目录 |
| 12 | RELEASE | `nfs_file_release` + `nfs_closedir` | 文件/目录；不用 flush |
| 13 | LOOKUP | `nfs_lookup` | Ino=parent, EntryIno=child/0 |
| 14 | ITERATE | `nfs_readdir` | 可能多次 |
| 15 | WRITEPAGE_CB | 不适用 | HMDFS-only；NFS 不发出 |
| 16 | LINK | `nfs_link` | Ino=source；路径来自 call |
| 17 | SYMLINK | `nfs_symlink` | Ino=parent，EntryIno=new symlink；Mode=S_IFLNK；路径来自 call |
| 18 | READLINK | `nfs_get_link` | 路径来自 call |
| 19 | GETXATTR | `nfs4_xattr_get_nfs4_user` | 只 user.* |
| 20 | SETXATTR | `nfs4_xattr_set_nfs4_user` | 只 user.*；buf==NULL 的 remove 不做 |

### 4.3 Probe 表与 5.15 参数位置

所有 probe 都加 `NFS_SUPER_MAGIC=0x6969` 过滤；所有 entry 都记录 `entry_ts=bpf_ktime_get_ns()`；所有 kretprobe 都从 entry_state map 取状态，不从 `pt_regs` 读入口参数（`nfs_fsync_dir` 是 entry-only 特例，没有 kretprobe）。

#### 4.3.0 参数位置审计（NFS 5.15，逐函数）

> 这里只锁 **PARM 序号 + 解引用链**；结构体偏移由 CO-RE/BTF 处理，不手写 offset。所有 entry 参数必须在 kprobe 读，kretprobe 只用 entry_state + 返回值。

| probe | 5.15 签名（只列参数顺序） | 使用的 PARM | 解引用/用途 |
|---|---|---|---|
| `nfs_atomic_open` | `dir, dentry, file, open_flags, mode` | 1,2,3,4 | dir->i_ino；dentry->d_inode；file->f_mode；open_flags & O_TRUNC |
| `nfs4_file_open` | `inode, filp` | 1,2 | inode->i_ino/i_mode；filp->f_flags（entry 存） |
| `nfs_file_read` | `iocb, to` | 1 | iocb->ki_filp->f_inode/i_ino/i_mode；iocb->ki_pos；f_inode->i_size |
| `nfs_file_write` | `iocb, from` | 1 | 同上；O_APPEND 时 off=entry i_size |
| `nfs_file_fsync` | `file, start, end, datasync` | 1 | file->f_inode |
| `nfs_file_release` | `inode, filp` | 1 | inode->i_ino/i_mode |
| `nfs_lookup` | `dir, dentry, flags` | 1,2,3 | dir->i_ino；flags 含 EXCL/RENAME_TARGET 时 entry 跳过；child inode 从 ret alias 或 entry dentry 读（return 后） |
| `nfs_mkdir` | `mnt_userns, dir, dentry, mode` | **2,3,4** | dir->i_ino；dentry->d_inode；mode 仅诊断，事件 Mode 用 inode |
| `nfs_rmdir` | `dir, dentry` | 1,2 | dir 仅诊断；dentry->d_inode/i_mode（entry 读） |
| `nfs_unlink` | `dir, dentry` | 1,2 | 同上 |
| `nfs_rename` | `mnt_userns, old_dir, old_dentry, new_dir, new_dentry, flags` | **2,3** | old_dir->i_ino；old_dentry->d_inode/i_mode（entry 读） |
| `nfs_link` | `old_dentry, dir, dentry` | 1,2,3 | old_dentry->d_inode（source）；dir/dentry 仅诊断 |
| `nfs_symlink` | `mnt_userns, dir, dentry, symname` | **2,3,4** | dir->i_ino；dentry->d_inode（return 后）；symname 不入事件 |
| `nfs_get_link` | `dentry, inode, done` | 2 | inode->i_ino/i_mode；返回 `const char *`，ERR_PTR 归一化 |
| `nfs_getattr` | `mnt_userns, path, stat, request_mask, query_flags` | **2** | path->dentry->d_inode |
| `nfs_setattr` | `mnt_userns, dentry, attr` | **2,3** | dentry->d_inode；attr->ia_valid/ia_size；`ATTR_OPEN` 过滤 |
| `nfs_opendir` | `inode, filp` | 1 | inode->i_ino/i_mode |
| `nfs_readdir` | `file, ctx` | 1 | file->f_inode |
| `nfs_closedir` | `inode, filp` | 1 | inode->i_ino/i_mode |
| `nfs_fsync_dir` | `file, start, end, datasync` | 1 | file->f_inode |
| `nfs4_xattr_get_nfs4_user` | `handler, unused, inode, key, buf, buflen` | **3** | inode->i_ino/i_mode；key 是 **去掉 `user.` 前缀后的后缀**（handler prefix 已剥离） |
| `nfs4_xattr_set_nfs4_user` | `handler, mnt_userns, unused, inode, key, buf, buflen, flags` | **4** | inode->i_ino/i_mode；key 同样是后缀；buf 仅诊断 |

审计结论：

- 5.15 里 **只有 `nfs_mkdir`/`nfs_symlink`/`nfs_rename`/`nfs_getattr`/`nfs_setattr` 第一个参数是 `mnt_userns`**；其中 mkdir/symlink/rename 的 dir 在 PARM2；getattr/setattr 的 path/dentry 在 PARM2。
- `nfs_rmdir`/`nfs_unlink`/`nfs_link`/`nfs_lookup` **没有** `mnt_userns`，dir 在 PARM1。
- xattr handler 不对称：get 的 inode 是 PARM3，set 的 inode 是 PARM4（set 有 `mnt_userns`）。
- `nfs_get_link` 的 inode 是 PARM2，不要从 PARM1 的 dentry 读（dentry 可能为 NULL）。
- 这些是“位置”审计；`ATTR_SIZE`/`ATTR_OPEN`/`FMODE_*`/`O_*` 常量单独在 §4.5/§15 和字段测试中锁。

#### 4.3.0.1 entry vs return 采集时机

原则和 HMDFS 一样：

- **entry kprobe**：只能在这里读 `PT_REGS_PARMx`；把参数、指针、开始时刻的状态存进 `entry_state`。
- **kretprobe**：只用 entry_state + 返回值；需要“调用后才出现/才稳定”的状态，用 entry 保存的指针在 return 时读。
- 绝不能在 kretprobe 读 `PT_REGS_PARMx`：x86_64 的 return trampoline 不保证入口寄存器还在。

| probe/group | entry 保存 | return 读取 |
|---|---|---|
| `nfs_atomic_open` | dir, dentry, file, open_flags | ret；`file->f_mode`（CREATED/OPENED）；`file->f_inode`/`dentry->d_inode` |
| `nfs4_file_open` | inode, **`filp->f_flags`** | ret；Mode 用 entry inode |
| `nfs_file_read/write` | `iocb->ki_filp`/inode/mode；`ki_pos`；`i_size`；`f_flags & O_APPEND` | ret（bytes） |
| `nfs_file_fsync` / `nfs_file_release` | file/inode | ret |
| `nfs_lookup` | dir ino, dentry ptr, **flags** | ret 只用于 ERR_PTR 判断；alias 读 `ret->d_inode`，否则读 entry `dentry->d_inode`；EntryIno=inode/0 |
| `nfs_mkdir` / `nfs_symlink` | PARM2 dir, PARM3 dentry, mode/symname | ret；`dentry->d_inode/i_mode`（new inode 在调用中才 d_add） |
| `nfs_rmdir` / `nfs_unlink` | **target dentry->d_inode/i_ino/i_mode（必须 entry）** | ret；调用后 dentry 可能变 negative/sillyrenamed，不再读 |
| `nfs_rename` | **old_dir, old_dentry source inode/mode（必须 entry）** | ret；不要在 return 读 new_dentry，d_move 后含义变了 |
| `nfs_link` | old_dentry source inode/mode | ret |
| `nfs_get_link` | PARM2 inode | ret：`const char *`，ERR_PTR→errno，否则 0 |
| `nfs_getattr` | PARM2 path->dentry->d_inode/i_ino/i_mode | ret；不要读 `kstat` 输出 |
| `nfs_setattr` | PARM2 dentry inode；`ia_valid/ia_size`；`ATTR_OPEN` 过滤 | ret；调用中 `ia_valid` 可能被清，不能 return 再读 |
| `nfs_opendir` / `nfs_closedir` | inode | ret |
| `nfs_fsync_dir` | file->f_inode | **entry-only**：直接发事件、`Ret=0`；无 kretprobe |
| `nfs_readdir` | file->f_inode | ret |
| xattr get | PARM3 inode；key（**已是 user.* 的后缀**） | ret（长度/errno） |
| xattr set | PARM4 inode；key；buf/buflen | ret |

特别注意：

- `nfs_mkdir`/`nfs_symlink`/`nfs_lookup` 的新 inode 是 return 时才通过 `dentry->d_inode` 可见，entry 读会是 0。
- `nfs_rmdir`/`nfs_unlink`/`nfs_rename` 的 target/source inode 必须 entry 读；成功返回后 dentry 可能已被删除、d_move 或 sillyrename。
- `nfs_setattr` 的 `ATTR_SIZE` 可能在函数体内被清掉（`ia_size == i_size` 时），所以 `Off=ia_size` 必须在 entry 读。
- `nfs_file_read/write` 的 `ki_pos`/`i_size` 是“开始时刻”的语义；return 读会看到函数执行后的值。
- `nfs4_file_open` 的 `f_flags` 在 `->open` 返回后被 `do_dentry_open` 清 `O_TRUNC`；必须 entry 存。
- `nfs_atomic_open` 的 `FMODE_CREATED/OPENED` 是 return 时才可靠；entry 的 `open_flags` 只用于 O_TRUNC 判断。

**返回时字段的源码依据**：

- `nfs_atomic_open`：`fs/nfs/dir.c:1945-1946` 在 `nfs_finish_open` 前设置 `FMODE_CREATED`；`fs/open.c:830` 的 `do_dentry_open` 设置 `FMODE_OPENED` 和 `file->f_inode`；`finish_no_open` 不走该路径，所以必须 gate。
- `nfs_lookup`：`fs/nfs/dir.c:1813-1827` 的 `d_splice_alias` 之后才确定 child inode；alias 时返回另一个 dentry，`res=NULL` 也可能是 positive；不能在 entry 读 child。
- `nfs_mkdir`/`nfs_symlink`：`nfs4_do_create` 成功后 `nfs_instantiate`（`fs/nfs/nfs4proc.c:4992`）把新 inode 装到 dentry；`nfs_symlink` 在成功路径自己就用 `d_inode(dentry)`（`fs/nfs/dir.c:2374`），证明 return 时已可读。
- `nfs4_file_open`：`fs/nfs/nfs4file.c:34` 的 `openflags = filp->f_flags` 是 entry 值；`fs/open.c:839` 在 `->open` 返回后清掉 `O_CREAT|O_EXCL|O_NOCTTY|O_TRUNC`，kretprobe 再读就晚了。
- `nfs_file_read/write`：`nfs_file_write` 在 `fs/nfs/file.c:642` 执行 `iocb->ki_pos += written`；read 的 `generic_file_read_iter` 也会推进 `ki_pos`；`i_size` 可能变化。Off/Size/APPEND 必须 entry。
- `nfs_setattr`：`fs/nfs/inode.c:639-650` 会在函数内清 `ATTR_MODE`/`ATTR_SIZE`；`ia_valid/ia_size` 必须 entry。
- `nfs_rmdir`：成功后 `clear_nlink(d_inode(dentry))`（`fs/nfs/dir.c:2229`）；`nfs_unlink` 走 `nfs_safe_remove`（`2305`）可能 `d_delete`/rehash；`nfs_rename` 最后 `d_move(old_dentry, new_dentry)`（`2530`）。target/source inode 必须 entry。
- `nfs_getattr`：`kstat` 输出确实在 return 时才填好，但事件用的是 entry inode 的 `i_ino/i_mode`；`kstat` 只可用于字段诊断，不作为事件来源。

**已实测（2026-11-26，tracefs）**：

- `nfs_mkdir`：`mnt`/`dir`/`dentry`/`mode` 位置正确；`mode=0x1ff`。
- `nfs_symlink`：`mnt`/`dir`/`dentry`/`name` 位置正确。
- `nfs_rename`：`mnt`/`old_dir`/`old_dentry`/`new_dir`/`new_dentry`/`flags` 正确；`flags=0`。
- `nfs_getattr`：`mnt`/`path`/`stat`/`mask`/`qflags` 正确；`mask=0x7ff`、`qflags=0`。
- `nfs_setattr`：`mnt`/`dentry`/`attr` 正确。
- `nfs_get_link`：`dentry`/`inode`/`done` 正确；成功 ret 是内核指针，需要 BPF 归一化。
- xattr get/set：inode 位置正确（get PARM3 / set PARM4）；`buflen=0x80`；**key 是 `"eifuzz3"`，`user.` 前缀已被 VFS 剥离**。
- `nfs_atomic_open`：`dir/dentry/file/flags/mode` 位置正确；新建文件时 `flags=0x8941`（O_WRONLY|O_CREAT|O_NOCTTY|O_NONBLOCK|O_LARGEFILE），`mode=0x81b6`（S_IFREG|0666）；**mode 参数不是纯权限位，不能直接作为事件 Mode**。
- `nfs4_file_open`：positive dentry 下 `inode/filp` 位置正确；ret=0。
- `nfs_lookup`：`dir/dentry/flags` 位置正确；negative lookup ret=0，实测 `flags=0x0`（`rm` 的 target）和 `0x1`（`LOOKUP_FOLLOW`，`mv` 的 lookup）。**ret=0 也可能是 positive（无 alias）**，不能据此判断 negative；positive 已由 `--all` 实测，alias/ERR_PTR 的 `d_inode` 仍待 BPF 字段测试。
- 已测（2026-11-27）：`nfs4_file_open` 的 `O_TRUNC`/`FMODE_CREATED`、`nfs_atomic_open` 的 `FMODE_OPENED` gate、`nfs_lookup` positive/negative/early-return 过滤。仍待构造：`-EOPENSTALE`、`nfs_atomic_open` 的非 O_CREAT negative open、`nfs_lookup` alias/ERR_PTR、`nfs_mkdir` 目录 alias、`nfs_get_link` 的 `-ECHILD`。

#### 4.3.1 open / create

| probe | 5.15 签名（参数） | entry 捕获 | kretprobe |
|---|---|---|---|
| `nfs_atomic_open` | `(struct inode *dir, struct dentry *dentry, struct file *file, unsigned open_flags, umode_t mode)` | arg1 dir ino, arg2 dentry, arg3 file, arg4 flags | 成功且 `file->f_mode & FMODE_OPENED` 才发事件：`created \|\| (open_flags & O_TRUNC)` → FuncCreate，否则 FuncFileOpen；`FMODE_OPENED` 为 0（`finish_no_open`/O_DIRECTORY）不发。失败：O_CREAT → FuncCreate；非 O_CREAT 的显式错误（如 ENOENT/ELOOP）→ FuncFileOpen 失败；`-EOPENSTALE` 丢弃。**open_flags/mode 只用于判断，不作为事件 Mode**：实测 `mode=0x81b6` 含 `S_IFREG`，事件 Mode 必须用 `file->f_inode->i_mode`。 |
| `nfs4_file_open` | `(struct inode *inode, struct file *filp)` | arg1 inode, arg2 filp；**entry 存 `filp->f_flags`** | 成功且 entry 的 `flags & O_TRUNC` → FuncCreate；否则 FuncFileOpen；`ret == -EOPENSTALE(-518)` 丢弃；其他错误保留 |

**必须做的过滤**：

- `nfs_atomic_open` **不能只处理 O_CREAT**：VFS 对 negative dentry（包括 `-EOPENSTALE` 重试后重新变 negative 的 dentry）会调用 `atomic_open`，即使 `open_flags` 没有 O_CREAT。只按 O_CREAT 过滤会漏掉 stale retry 后的普通 `open` FILE_OPEN。
- `nfs_atomic_open` 的 success 必须用 `file->f_mode & FMODE_OPENED` 判定：`finish_no_open`（`O_DIRECTORY`、`EISDIR`/`ENOTDIR` 的 no_open 分支）返回 0 但没有真正 open，不能发 FILE_OPEN；目录 open 由 `nfs_opendir` 产生 DIR_OPEN。
- `nfs4_file_open` 只按 `O_TRUNC` 判 CREATE；positive dentry 的 `O_CREAT`（无 O_TRUNC）是普通已有文件 open，按 FILE_OPEN。新文件 O_CREAT 不会走到 `nfs4_file_open`（`nfs_atomic_open` 的本地 `do_open` 只做 fscache）。
- `nfs_atomic_open` 的 `file->f_inode` 在 kretprobe 可能为 NULL（失败）；回退 `dentry->d_inode`，再回退 0。
- `nfs4_file_open` 的 `-EOPENSTALE` 表示 VFS 会用 `LOOKUP_REVAL` 重试，第一次失败不能记 OPEN；否则一次 open 会出现两个顶点。重试后可能走 `nfs4_file_open` 也可能走 `nfs_atomic_open`，只保留最终成功/显式失败的那一条。

`nfs_atomic_open` 的字段策略：

| 返回 | FuncID | Ino | EntryIno | Mode |
|---|---|---|---|---|
| `FMODE_OPENED`=0（finish_no_open / O_DIRECTORY） | 不发事件 | - | - | - |
| created=1 success | CREATE | dir ino | file inode | file i_mode |
| created=0 + O_TRUNC success | CREATE | file inode | file inode | file i_mode |
| created=0 且无 O_TRUNC success | FILE_OPEN | file inode | 0 | file i_mode |
| error, O_CREAT | CREATE | dir ino | `dentry->d_inode` 或 0 | dentry inode mode 或 0 |
| error, non-O_CREAT（显式 errno） | FILE_OPEN 失败 | dir ino | 0 | 0 |

`nfs4_file_open`：Ino=inode，Mode=inode mode；**entry 捕获 `filp->f_flags`**，`flags & O_TRUNC` 成功 → CREATE 且 `EntryIno=inode`，否则 FILE_OPEN 且 EntryIno=0。不能在 kretprobe 读 `filp->f_flags`：`do_dentry_open` 在 `->open` 返回后会清 `O_CREAT|O_EXCL|O_TRUNC`。`EntryIno=Ino` 是为了让 `isEntryInoFunc(Create)`/`vertexIno` 拿到真实文件 inode，不触发 `InoByFunc[CREATE][1]` 的 capture-failure 诊断。

#### 4.3.2 data

| probe | 签名 | entry | kretprobe |
|---|---|---|---|
| `nfs_file_read` | `(struct kiocb *iocb, struct iov_iter *to)` | `iocb->ki_filp->f_inode`；`ki_pos`；`i_size`；O_APPEND 处理 | ret = bytes read |
| `nfs_file_write` | `(struct kiocb *iocb, struct iov_iter *from)` | 同上 | ret = bytes written |
| `nfs_file_fsync` | `(struct file *file, loff_t start, loff_t end, int datasync)` | `file->f_inode` | ret |

- O_APPEND：若 `file->f_flags & O_APPEND`，`off = entry i_size`；否则 `off = iocb->ki_pos`。
- `Size = entry i_size`；不要用 post-exec fsMd 大小。**注意分工**：这是 tracer event 的 `Size`；Go `BuildVertices` 在 offset call 上会用 FileTree baseline 覆盖 `v.Size`（`SizeFromTracer=false`），保证 `offsetBucketOf` 与 planner 的 `directedNodeSize` 一致。event.Size 只用于字段诊断。
- `nfs_file_read/write` 的正返回值是成功；`bucketizeRet` 已把 `ret > 0` 当 Success。

#### 4.3.3 namespace / metadata

| probe | 签名 | entry | kretprobe |
|---|---|---|---|
| `nfs_lookup` | `(struct inode *dir, struct dentry *dentry, unsigned flags)` | PARM1 dir ino, PARM2 dentry, PARM3 flags | entry 的 `flags & (LOOKUP_EXCL\|LOOKUP_RENAME_TARGET)` 直接跳过；ret 只用于 ERR_PTR；alias 读 `ret->d_inode`，否则读 entry `dentry->d_inode`；EntryIno=child inode/0；Mode=child mode/0；ERR_PTR → EntryIno=0 |
| `nfs_mkdir` | `(struct user_namespace *mnt_userns, struct inode *dir, struct dentry *dentry, umode_t mode)` | **PARM2** dir ino, **PARM3** dentry, **PARM4** mode | ret；EntryIno=dentry->d_inode；Mode |
| `nfs_rmdir` | `(struct inode *dir, struct dentry *dentry)` | PARM1 dir ino（仅诊断/Args）, PARM2 target dentry inode/mode | ret；**Ino=target**，EntryIno=0 |
| `nfs_unlink` | `(struct inode *dir, struct dentry *dentry)` | 同上 | ret；**Ino=target**，EntryIno=0 |
| `nfs_rename` | `(struct user_namespace *mnt_userns, struct inode *old_dir, struct dentry *old_dentry, struct inode *new_dir, struct dentry *new_dentry, unsigned flags)` | **PARM2** old_dir ino, **PARM3** old_dentry source inode/mode | ret；Ino=old parent, EntryIno=source |
| `nfs_link` | `(struct dentry *old_dentry, struct inode *dir, struct dentry *dentry)` | PARM1 source inode/mode, PARM2 new dir, PARM3 new dentry | ret；Ino=source；路径来自 call |
| `nfs_symlink` | `(struct user_namespace *mnt_userns, struct inode *dir, struct dentry *dentry, const char *symname)` | **PARM2** dir ino, **PARM3** dentry, **PARM4** symname | ret；**Ino=parent**，EntryIno=dentry->d_inode；Mode=dentry->d_inode->i_mode（S_IFLNK，回退 `S_IFLNK`）；路径来自 call |
| `nfs_get_link` | `(struct dentry *dentry, struct inode *inode, struct delayed_call *done)` | PARM2 inode | 返回 `const char *`；`-ECHILD` 丢弃（RCU 重试）；其他 ERR_PTR→errno，成功→0 |
| `nfs_getattr` | `(struct user_namespace *mnt_userns, const struct path *path, struct kstat *stat, u32 request_mask, unsigned int query_flags)` | **PARM2** `path->dentry->d_inode` | ret |
| `nfs_setattr` | `(struct user_namespace *mnt_userns, struct dentry *dentry, struct iattr *attr)` | **PARM2** dentry inode; **PARM3** `ia_valid/ia_size`；**`ia_valid & ATTR_OPEN` 时跳过** | ret；`ATTR_SIZE` 时 Off=ia_size，否则 0；Size=entry i_size |

- **重要修正（写计划时发现）**：5.15 的 `nfs_mkdir`、`nfs_symlink`、`nfs_rename` 第一个参数是 `struct user_namespace *mnt_userns`，`dir`/`old_dir` 在 PARM2，dentry 在 PARM3。早期按“dir 是 PARM1”的假设是错的；BPF 必须按上表偏移读取，否则会读到 `mnt_userns` 并把事件 inode/路径全部破坏。
- `nfs_create`、`nfs_mknod` 也有 `mnt_userns`，但不在 22-call / 本 tracer 范围内；不要顺手加 probe。
- `nfs_rmdir`、`nfs_unlink`、`nfs_link`、`nfs_lookup` 没有 `mnt_userns`（5.15），按上表 PARM1 读取。
- `nfs_lookup` 的 `ret == NULL` **不能**解释为 negative：negative 成功、positive 且 `d_splice_alias` 未返回 alias、以及 entry 的 early-return 都返回 NULL。必须用 kretprobe 读 `dentry->d_inode` 判断 positive/negative；ret 只用于区分 `ERR_PTR` 与“不是错误”。
- `nfs_lookup` entry 的 `flags` 含 `LOOKUP_EXCL (0x0400)` 或 `LOOKUP_RENAME_TARGET (0x0800)` 时，函数在 `fs/nfs/dir.c:1783` 直接 `return NULL`，**没有发 RPC、没有 lookup**。tracer 必须在 entry 跳过这两类事件；否则会伪造 negative lookup，污染 `lookupPath` 的 rename source/destination 判定（rename 目的端的 lookup 恰好总是被这个 early-return 优化掉）。entry 直接 return 0；对应 kretprobe 找不到 `entry_state` 时必须静默返回，不能补发 0 字段事件。
- `nfs_lookup` entry 还会用 `nfs_lookup_is_silly()` 跳过 `.nfs` 前缀：`nfs_sillyrename()` 内部 `lookup_one_len(".nfs...")` 不是用户路径解析；不跳过会在 unlink-open/rename-open 场景多出 fake LOOKUP，污染 DAG 路径/关系。`.nfs` 是 NFS 保留前缀，用户自己创建的 `.nfs*` 也按内部 lookup 处理，接受这个边界。
- `d_splice_alias` 可能返回一个已存在的 alias dentry（非 NULL、非 ERR_PTR）；此时 child inode 在 `ret->d_inode`，entry 的 dentry 已被 consume，不能读。ret 为 NULL 时才读 entry `dentry->d_inode`。`ret` 为 ERR_PTR 时按失败事件处理，EntryIno=0。
- `nfs_get_link` 返回的是内核指针；不要把它直接当 `ret` 写入事件，否则 `bucketizeRet` 会把它当 Failure。另：`-ECHILD` 是 RCU 重试信号，必须丢弃第一次调用，不能记成失败。
- `nfs_rename` 的 `new_dentry` 在成功时可能被 VFS 后处理；event 只需要入口 source/parent，路径由 call 提供，不要在 kretprobe 读 new_dentry。
- `nfs_setattr` 的 `mnt_userns` 是 5.15 签名；如果后续内核版本改变，参数位置要重新核对。
- **`ATTR_OPEN` 过滤**：`open(O_TRUNC)`/existing `creat` 的 VFS `handle_truncate()` 会在 `nfs4_file_open` 处理 O_TRUNC 之后再调用 `do_truncate` -> `nfs_setattr`，`ia_valid` 带 `ATTR_OPEN`。这是一次 open 内部产生的 SETATTR，不是用户 `truncate`/`chmod`；tracer 在 entry 看到 `ATTR_OPEN` 时直接跳过，避免多出一个 SETATTR 顶点/与 nearby `truncate` 误归因。真正 `truncate`/`ftruncate` 的 `nfs_setattr` 不带 `ATTR_OPEN`，仍保留。

#### 4.3.4 directory

| probe | 签名 | entry | kretprobe |
|---|---|---|---|
| `nfs_opendir` | `(struct inode *inode, struct file *file)` | inode | ret；Ino=dir, Mode=dir |
| `nfs_readdir` | `(struct file *file, struct dir_context *ctx)` | `file->f_inode` | ret；Ino=dir, Mode=dir |
| `nfs_closedir` | `(struct inode *inode, struct file *file)` | inode | ret；FuncRelease |
| `nfs_fsync_dir` | `(struct file *file, loff_t start, loff_t end, int datasync)` | `file->f_inode` | **entry-only**：直接发 FuncFsync、`Ret=0`、`EntryTs=Timestamp`；不使用 entry_state/kretprobe |

- `nfs_readdir` 一次 `getdents64` 只进入一次；一次 `ls` 会多次 `getdents64`，因此有多个事件。v1 不合并。
- `nfs_closedir` 映射 FuncRelease（目录）；不要过滤目录 close，否则 `open(O_DIRECTORY) + close` 的 RELEASE 顶点缺失。
- `nfs_fsync_dir` 需要目录 fd + `fsync` 触发；它是 dummy（`return 0`，无 RPC），只补目录 fsync 事件，不是 FSYNC 主路径的必需项。
- **`nfs_fsync_dir` 必须在 entry 发事件，不能用 entry_state/kretprobe**：实测在 `vfs_fsync_range` 调用的目录 fsync 路径上，entry kprobe 更新 BPF hash map 会触发 `htab_map_update_elem` 的 lockdep `inconsistent {INITIAL USE} -> {IN-NMI}` warning；完整 splat 的 context 行未保留，具体触发上下文以 splat 为准。entry-only 不碰 hash map，warning 消失。事件窗口变为 `[now,now]`，仍落在 `fsync` syscall 的 call window 内。

#### 4.3.5 xattr

5.15 的 handler 签名不对称：

```c
// get
nfs4_xattr_get_nfs4_user(const struct xattr_handler *handler,
                         struct dentry *unused, struct inode *inode,
                         const char *key, void *buf, size_t buflen)
// arg1 handler, arg2 dentry, arg3 inode, arg4 key, arg5 buf, arg6 buflen

// set
nfs4_xattr_set_nfs4_user(const struct xattr_handler *handler,
                         struct user_namespace *mnt_userns,
                         struct dentry *unused, struct inode *inode,
                         const char *key, const void *buf,
                         size_t buflen, int flags)
// arg1 handler, arg2 mnt_userns, arg3 dentry, arg4 inode,
// arg5 key, arg6 buf, arg7 buflen, arg8 flags
```

- GET：`PT_REGS_PARM3` 是 inode。
- SET：`PT_REGS_PARM4` 是 inode；`PT_REGS_PARM6` 是 buf。x86_64 第 6 参在 `r9`；目标 libbpf 头若没有 `PT_REGS_PARM6`，用 `((struct pt_regs *)ctx)->r9`（代码中的 `NFS_PARM6` fallback）。
- SET 若 `buf == NULL`（removexattr）跳过；22 个 call 里没有 removexattr。
- 只处理 `user.*`：handler 本身已经是 user handler，不需要再比较前缀。**实测（2026-11-26）`key` 是 `"eifuzz3"`，不是 `"user.eifuzz3"`**；VFS 在调用 handler 前已剥离 `user.` 前缀。需要记录全名时自己拼 `"user."+key`，但不要用它做过滤。
- `listxattr` 走 `nfs4_listxattr_nfs4_user`，不进入 DAG；metadata 收集需要它。**已实测（2026-11-27）**：返回 `system.nfs4_acl user.eifuzz3`，`getxattr` 值正确；`system.nfs4_acl` 需过滤。server 未宣称 xattr 时它返回 0（不是 EOPNOTSUPP），metadata 会静默为空，见 §10.1。

**与 GlusterFS 的差异（重要）**：GlusterFS FUSE 的 xattr probe 在 `fuse_fop_resume` 看到的是**完整 `user.xxx`**（`gf_user_xattr` 检查前 5 字节，`glusterfs_trace.cc:user_xattr` 也按完整名过滤/存储）；NFS 的 handler 是 `XATTR_USER_PREFIX` handler，VFS 已经把 `user.` 剥掉，所以 key 是**后缀**。**不能复用 `gf_user_xattr`/`user_xattr` 前缀过滤**，否则 NFS xattr 事件会全部被丢弃。NFSv4.2 协议线上传输的也是后缀（`nfsd4_decode_xattr_name` 在 server 端补 `user.`），但 `listxattr` 的 XDR decode 会在 client 端补回 `user.`（`nfs42xdr.c:decode_listxattrs`）；所以 metadata/checker 看到的是全名。

### 4.4 CREATE / FILE_OPEN 决策（关键）

**采用“真实事件”语义；`FuncCreate` 表示“创建或截断型 open”，v1 不修改 call→func 映射。**

| syscall | 实际 NFS 路径 | 事件 |
|---|---|---|
| `creat` 新文件 | `nfs_atomic_open`，created=1 | CREATE |
| `creat` 已存在文件（O_TRUNC） | positive dentry 走 `nfs4_file_open`，`f_flags` 含 O_TRUNC | CREATE（截断，保持 modifier；Ino=EntryIno=file） |
| `open(O_CREAT)` 新文件 | `nfs_atomic_open`，created=1 | CREATE |
| `open(O_CREAT)` 已存在文件、无 O_TRUNC | positive dentry 走 `nfs4_file_open`，`f_flags` 含 O_CREAT 但无 O_TRUNC | FILE_OPEN |
| `open(O_CREAT\|O_TRUNC)` 已存在 | `nfs4_file_open`，`f_flags` 含 O_TRUNC | CREATE |
| `open(O_TRUNC)` 已存在 | `nfs4_file_open`，O_TRUNC | CREATE |
| `open` negative dentry（race/stale retry）、无 O_CREAT | `nfs_atomic_open`，`FMODE_OPENED` | FILE_OPEN |
| `open` 普通 positive dentry | `nfs4_file_open` | FILE_OPEN |
| `open(O_DIRECTORY)` | `nfs_opendir`（`nfs_atomic_open` 的 O_DIRECTORY 分支跳过） | DIR_OPEN |
| `close` 文件 | `nfs_file_release` | RELEASE |
| `close` 目录 | `nfs_closedir` | RELEASE |
| `fsync` 文件/目录 | `nfs_file_fsync` / `nfs_fsync_dir` | FSYNC |

理由：

- `FMODE_CREATED` 是 NFS 对“这次 OPEN 是否创建了新文件”的权威标记；`O_TRUNC` 表示这次 open 会截断（即使文件已存在）。两者组合足以区分 create / truncate / pure open。
- **v1 不修改 `callFuncClass` / `callFuncClasses`**。现有 GlusterFS 已经有 “flags-ambiguous open” 门控：`open(O_CREAT)` 的 `FuncCreate` 事件可以 discovered，但不会计入 found（`cellInModel`、`shapeDrainedLocked`、`TestCoverageFoundTemporalGate`）。NFS 复用这套门控，不碰 seed/mutation。
- `creat` 的 `CREATE` 事件本来就在 `callFuncClasses("creat") = {Create, FileOpen}` 的预测内。
- 若后续要把 `open` 的预测做得更精确（flags-aware），那是独立重构，必须单独做 seed/mutation/coverage 全量回归，不纳入 NFS v1。

**生成器事实（已核对 `prog/hmdfs_values.go:randOpenFlags`）**：

- write-only fd：85% `O_RDWR`，15% `O_RDWR|O_CREAT`。
- read-only fd：60% `O_RDONLY`，40% `O_RDWR`。
- 无能力要求：40% `O_RDONLY`，60% `O_RDWR`。
- isDir：`O_DIRECTORY`。
- `randOpenFlags` 明确不生成 `O_TRUNC` / `O_EXCL`（注释：这些组合会在 VFS 短路，到不了被追踪的函数）。
- `creat` 天然是 `O_CREAT|O_TRUNC`。
- 因此 `open(O_CREAT)` **会生成**，且主要出现在 write-only open；已有路径通常走 `nfs4_file_open`（FileOpen），新路径走 `nfs_atomic_open`（Create）。不能把所有 `O_CREAT` 都当 Create；否则这 15% 的已有文件 open 会产生假 create modifier。
- **`creat` 也会使用已有文件**：`preprocessPatternRootOp` 的 root `creat` 用 fresh 路径，但 `generateCallFromPatternOp` 对 `creat` 的 `PathSame/Self/SelfTwo` 保留 basePath；当 base 是已有文件时就是 existing-file creat。`directed_plan.go` 明确把它建模为 truncate-success：`variantKindAllowed` 的 `case "creat": RetSuccess && !bn.isDir`，以及 `planStateEffect` 的 “creat on an existing file” = `planEffectSize`。所以 existing-file creat 不是假设，而是 directed/pattern 的正式形态。

**已决：`creat` 已存在文件 + O_TRUNC 映射 CREATE**

- NFS `nfs_atomic_open`/`nfs4_file_open` 把 O_TRUNC 折进 open；VFS `handle_truncate()` 之后还会调用一次 `nfs_setattr`（`ia_valid & ATTR_OPEN`），tracer 已按 §4.3.3 抑制，不计为额外 SETATTR。因此 tracer 直接按 `FMODE_CREATED || (open_flags & O_TRUNC)` 判定 CREATE；`creat` existing（created=0 + O_TRUNC）也产生 CREATE。
- 这样 `FuncCreate` 统一表示“创建或截断型 open”，`creat` 在 DCT 中仍是 creation root，modifier 语义不丢；不需要 call-aware modifier，也不额外发 SETATTR。
- 具体规则：
  - `nfs_atomic_open` 成功：`created || (open_flags & O_TRUNC)` -> CREATE，否则 FILE_OPEN。
  - `nfs4_file_open` 成功：`filp->f_flags & O_TRUNC` -> CREATE，否则 FILE_OPEN。
- 不会重复计数：O_CREAT 的 negative-dentry 路径经 `nfs_atomic_open -> nfs_finish_open -> do_open`（NFS 本地 `do_open` 只做 fscache，不调用 `nfs4_file_open`）；positive-dentry 的 O_CREAT/creat 直接走 `nfs4_file_open`。
- existing `creat` 的 CREATE 事件用 `Ino=EntryIno=file inode`，避免 `vertexIno(Create)` 取到 0 并被 `InoByFunc[CREATE][1]` 误报为 capture failure；new `creat` 仍是 `Ino=parent, EntryIno=new file`。
- 代价是 `open(O_CREAT)` 已存在且无 O_TRUNC 时仍是 FILE_OPEN，不会产生假 create modifier；`creat` 的大小截断效果已由 CREATE 事件 + 后续 stat 验证覆盖。

### 4.5 entry_state / ret 归一化

建议 NFS 自己的 entry value：

```c
struct nfs_entry_val {
    u64 ino;
    u64 mode;
    u64 off;
    u64 size;
    u64 ptr;    // dentry* 或 file*
    u64 ptr2;   // 备用（atomic_open 的 file*）
    u64 ts;
    u32 flags;  // O_* / FMODE_* 等
};
```

- key：`{pid_tgid, func_id}`；NFS 函数不递归自身，一槽足够；丢失 return 时下一次覆盖。
- `ret` 归一化：
  - int 返回：原样。
  - `nfs_lookup`：`long fret`；`fret` 为 ERR_PTR（负的高地址）时写 `(int)(long)fret`；否则 0。EntryIno 从 entry/alias `d_inode` 读；`LOOKUP_EXCL`/`LOOKUP_RENAME_TARGET` 在 entry 跳过。
  - `nfs_get_link`：`long fret`；`-ECHILD` 丢弃（RCU 重试）；其他 ERR_PTR 写 `(int)(long)fret`；成功指针写 0。
  - `nfs_atomic_open`：0/-errno；成功时用 `FMODE_CREATED` + entry `open_flags & O_TRUNC` 决定 FuncID；`-EOPENSTALE (518)` 丢弃；`FMODE_OPENED==0` 不发。
  - `nfs4_file_open`：`-EOPENSTALE (518)` 丢弃；其他原样；FuncID 用 entry 捕获的 `filp->f_flags & O_TRUNC`，不能在 kretprobe 再读 `f_flags`（返回后已被 `do_dentry_open` 清除）。
  - `nfs_file_read/write`：0 或正字节数原样；负 errno 原样；`-EIOCBQUEUED` 仅 async DIO，v1 不预期。
  - `nfs4_xattr_get_nfs4_user`：0 或正长度原样；负 errno 原样。
- `FMODE_CREATED=0x100000`、`FMODE_OPENED=0x80000`、`O_CREAT=0x40`、`O_DIRECTORY=0x10000`、`O_APPEND=0x400`、**`ATTR_SIZE=1<<3`（0x8）**、**`ATTR_OPEN=1<<15`（0x8000）**。HMDFS BPF 旧版曾误写 `ATTR_SIZE 1<<10`，EIFuzz/Monarch/Horcrux 已统一修正为 `1u<<3`；NFS 5.15 必须用 `include/linux/fs.h` 的值。

#### 4.5.1 返回值语义总表（所有 probe）

Linux VFS 的统一约定：`int`/`ssize_t` 返回 **0 或正数 = 成功**，**负数 = -errno 失败**；指针返回用有效指针（或 `NULL`）表示成功、`ERR_PTR` 表示失败。NFS 没有例外；但“0 成功”不等于“产生了有效事件”，且 retry 信号必须先处理。

| probe | 返回类型 | 成功 | 失败/重试 | 事件 Ret / 处理 |
|---|---|---|---|---|
| `nfs_atomic_open` | int | 0；仅 `FMODE_OPENED` 才是真 open | 负 errno；`-EOPENSTALE` 是重试信号 | 成功且 `FMODE_OPENED`：`created \|\| O_TRUNC`→CREATE，否则 FILE_OPEN；`FMODE_OPENED=0` 不发；`-EOPENSTALE` 丢弃；O_CREAT 失败→CREATE 失败，非 O_CREAT 显式错误→FILE_OPEN 失败 |
| `nfs4_file_open` | int | 0 | 负 errno；`-EOPENSTALE` 重试 | 成功：`O_TRUNC`→CREATE，否则 FILE_OPEN；`-EOPENSTALE` 丢弃；其他错误 FILE_OPEN 失败 |
| `nfs_file_read` | ssize_t | `ret >= 0`（0=EOF） | `ret < 0`；`-EIOCBQUEUED` 仅 async DIO | Ret=bytes；0/正→Success |
| `nfs_file_write` | ssize_t | `ret >= 0`（0=零长度写） | `ret < 0`；`-EIOCBQUEUED` 仅 async DIO | Ret=bytes；0/正→Success |
| `nfs_file_fsync` | int | 0 | 负 errno | Ret 原样；0→Success |
| `nfs_file_release` | int | 0（函数恒返回 0） | 无 | Ret=0 |
| `nfs_lookup` | `struct dentry *` | `NULL`（negative 或 positive 无 alias）或 alias 指针 | `ERR_PTR`；`LOOKUP_EXCL`/`LOOKUP_RENAME_TARGET` early-return NULL（无 RPC） | `ERR_PTR`→errno，否则 0；EntryIno 从 `d_inode`；early-return 跳过 |
| `nfs_mkdir` | int | 0 | 负 errno（EEXIST 等） | Ret 原样；EntryIno/Mode 从 dentry |
| `nfs_rmdir` | int | 0 | 负 errno（ENOTEMPTY 等） | Ret 原样；Ino=target |
| `nfs_unlink` | int | 0 | 负 errno（EBUSY 等） | Ret 原样；Ino=target |
| `nfs_rename` | int | 0 | 负 errno（EBUSY 等） | Ret 原样；Ino=old parent，EntryIno=source |
| `nfs_link` | int | 0 | 负 errno | Ret 原样；Ino=source |
| `nfs_symlink` | int | 0 | 负 errno | Ret 原样；EntryIno=new symlink |
| `nfs_get_link` | `const char *` | 非 NULL 有效指针 | `ERR_PTR`；`-ECHILD` 是 RCU 重试 | 成功→0；`-ECHILD` 丢弃；其他 `ERR_PTR`→errno；NULL 视为异常 |
| `nfs_getattr` | int | 0 | 负 errno | Ret 原样；0→Success |
| `nfs_setattr` | int | 0 | 负 errno；`ATTR_OPEN` 是 open 内部调用 | `ATTR_OPEN` entry 跳过；其他 Ret 原样 |
| `nfs_opendir` | int | 0 | 负 errno | Ret 原样 |
| `nfs_readdir` | int | 0 | 负 errno；内部 `-EAGAIN`/`-EBADCOOKIE`/`-ETOOSMALL` 不直接成为最终错误 | Ret 原样 |
| `nfs_closedir` | int | 0（函数恒返回 0） | 无 | Ret=0 |
| `nfs_fsync_dir` | int | 0（函数恒返回 0） | 无 | Ret=0 |
| `nfs4_xattr_get_nfs4_user` | ssize_t | `ret >= 0`（0=空值/零长度） | 负 errno | Ret=length；0/正→Success |
| `nfs4_xattr_set_nfs4_user` | int | 0 | 负 errno；`buf==NULL` 的 removexattr 不在 22 calls | Ret 原样 |

- **`bucketizeRet` 不改**：现有 `ret == 0 || ret > 0 -> RetSuccess` 正好覆盖 NFS 的 0/正成功；`-EEXIST`/`-ENOENT` 特判保留；其他负数→`RetFailure`。不要为 NFS 增加“正数才是成功”或“0 是失败”的特判。
- **0 的唯一特殊**：`nfs_atomic_open` 的 0 可能带 `FMODE_OPENED==0`（`finish_no_open`/O_DIRECTORY），此时不发 open 事件；其他函数的 0 都是成功事件。
- **negative lookup 不是错误**：`nfs_lookup` 的 negative 表示“lookup 操作成功，结果是不存在”，Ret=0/RetSuccess、EntryIno=0；不要改成 RetENOENT。RetENOENT 只用于实际操作失败（如非 O_CREAT 的 `open` 返回 -ENOENT）。这是现有 DAG 的 operation-level 语义，与 GlusterFS/HMDFS 一致。
- **retry 信号**：`nfs_atomic_open`/`nfs4_file_open` 的 `-EOPENSTALE`，以及 `nfs_get_link` 的 `-ECHILD`，必须在 kretprobe 丢弃；否则 VFS 重试后同一个 syscall 会出现“失败 + 成功”两条事件。
- **`-ESTALE`（已决）**：VFS `retry_estale()` 会对 open/stat/chmod/rename 等路径操作重试；**v1 保留为 `RetFailure`，不丢弃**（与 GlusterFS 一致，也避免隐藏最终的 stale 失败）。D2 观察是否出现“失败 + 成功”重复；若稳定出现，再按 open 的 `-EOPENSTALE` 策略处理。
- **`-EIOCBQUEUED`**：仅 O_DIRECT + async AIO 的 read/write 可能出现；当前生成器不产生 O_DIRECT/AIO，v1 不处理；D2 若出现，不能当普通失败，记录或丢弃。
- **指针归一化**：`nfs_lookup`/`nfs_get_link` 必须先 `IS_ERR` 判断，再写 int32 Ret；不能直接把 64-bit 指针截断，否则 RetBucket 会随地址随机（GlusterFS 已踩过这个坑，见 `DAG_KNOWN_ISSUES.md` #631）。
- GlusterFS 的 FUSE handler 也是同一套约定：read/write 返回 `ssize_t`（0=EOF、正=字节数）、getxattr 正=长度、lookup/get_link 返回指针；`DAG_KNOWN_ISSUES.md` #23 的 read/write 正数被误判 Failure 已由 `bucketizeRet` 的 `ret > 0` 修复，#631 的 lookup 指针截断已由 IS_ERR 归一化修复。NFS 复用现有 `bucketizeRet`，不新增 profile flag。

### 4.6 过滤

- **sb magic**：`inode->i_sb->s_magic == 0x6969`；dentry 用 `dentry->d_sb->s_magic`。所有 probe 都必须过滤，避免 ext4/proc/其他挂载。
- **comm**：生产环境只保留 `syz-executor`（与 HMDFS 一致），避免 agent/daemon/后台访问污染。手工 smoke 需要一个 `filter_comm=0` 的只读全局开关，或编译测试版本；否则 perl/touch 不会命中。
- **server `nfsd`**：server 端没有 NFS client mount；即使 loopback 测试，`nfsd` 的 VFS 查询是 ext4，会被 magic 过滤。不要用 `vfs_*` 作为主事件，否则会引入 `security.selinux` 和 server 噪声。
- **xattr**：只用 `nfs4_xattr_*_nfs4_user`，天然 `user.*`；`listxattr` 不进入 DAG。
- **明确追踪（不是不追踪）**：`nfs_getattr`、`nfs_lookup`、`nfs_setattr`、`nfs_opendir/readdir/closedir/fsync_dir`、`nfs_file_release`、`nfs4_file_open`/`nfs_atomic_open`（带字段过滤）、xattr get/set handler。
- **明确不追踪**：
  - `nfs4_file_flush`：不是 release；close 的 RELEASE 事件用 `nfs_file_release`（文件）/`nfs_closedir`（目录）。
  - `nfs4_proc_readlink`：内部 RPC；READLINK 事件用 `nfs_get_link`。
  - `nfs42_proc_getxattr/setxattr/listxattr/removexattr`：内部 RPC；get/set 用 handler，`listxattr` 不进 DAG，`removexattr` 不在 22 calls。
  - `vfs_*`：通用 VFS 层会重复计数，并引入 ext4/server/`security.selinux` 噪声。
  - `nfs_create`/`nfs_mknod`：不在 22-call；`creat` 走 `nfs_atomic_open`，mknod 不在 call 集。
  - `nfs_file_open`（NFSv2/v3 路径）：目标 NFSv4.2 用 `nfs4_file_open`。
  - `nfs_lookup_revalidate`/`nfs_weak_revalidate`：dcache revalidate，不是一次真实 lookup；路径来自 call/fd，`nfs_lookup` 只在真实 lookup 时发事件。
  - `nfs_access`/`nfs_permission`：权限检查内部；权限失败在 VFS 层，事件无法代表用户操作，和 GlusterFS v1 一致接受这个盲区。
  - `nfs_revalidate_inode`/`nfs_refresh_inode`/`nfs_revalidate_mapping`：内部缓存/RPC；避免噪声；用户 `stat` 由 `nfs_getattr` 覆盖。
  - `nfs_sillyrename`/`nfs_async_rename`/`nfs_async_unlink`：内部 cleanup；用户 unlink/rename 事件 + BPF `nfs_lookup_is_silly()` + checker `.nfs` 过滤覆盖。
  - `nfs_readpages`/`writepages`/pageio/commit：后台 readahead/writeback，不是 syscall 事件；app `read`/`write`/`fsync` 覆盖。
  - `nfsd_*`：server 没有 client mount；server 只写空头，不 attach probe。
  - `listxattr`/`nfs4_listxattr_nfs4_user`：不进 DAG；metadata 收集使用，且 trace 已停止。
  - `removexattr`：不在 22 calls；set handler `buf==NULL` 时跳过。
- **字段级过滤 ≠ 不追踪**：`nfs_atomic_open FMODE_OPENED=0`、`nfs_lookup` 的 `LOOKUP_EXCL/RENAME_TARGET`、`nfs4_file_open`/`nfs_atomic_open` 的 `-EOPENSTALE`、`nfs_get_link` 的 `-ECHILD`、`nfs_setattr` 的 `ATTR_OPEN` 都是 trace 到但丢弃事件，不是没有 probe。
- **22-call 覆盖检查**：open/creat→`nfs_atomic_open`/`nfs4_file_open`；read/pread64→`nfs_file_read`；write/pwrite64→`nfs_file_write`；close→`nfs_file_release`/`nfs_closedir`；fsync/fdatasync→`nfs_file_fsync`/`nfs_fsync_dir`；stat→`nfs_getattr`；truncate/chmod→`nfs_setattr`；getdents64→`nfs_readdir`；rename/mkdir/rmdir/unlink/link/symlink/readlink/getxattr/setxattr→对应 NFS 回调。每个 call 都有至少一个事件源；不追踪项都不是唯一事件源。

### 4.7 ring / 输出 / 时间

- `nfs_trace.bpf.c`：
  - ringbuf `1 MB`。**容量估算**：事件 112B + ringbuf 8B header = 120B/record；1MB 可放约 8738 条；`MAX_NFS_TRACE_EVENTS=8192` 时 8192×120=983,040B，剩约 65KB headroom。
  - 事件量估算：`prog.MaxCalls=35`；每个 call 通常是 1 条操作事件，加上路径解析的 `nfs_lookup`（路径深度最多约 6–8）。粗估 35×(1+8)≈315 条，极端按 100 条/call 也只有 3500 条，低于 8192。实际 fuzz 程序通常 5–15 calls，事件更少。
  - NFS probe 在 VFS file-op 层，不是 RPC 层；`read/write/fsync/readdir` 不会因 RPC 分片放大事件。metadata 遍历前已 `stop_trace`，不会把 fsMd 遍历事件灌进 ring。
  - entry_state hash 8192；**22 个 entry + 21 个 return**（`nfs_fsync_dir` 是 entry-only，不占 entry_state）；`nfs_atomic_open` / `nfs4_file_open` / xattr 仍成对。
  - 加 per-CPU `nfs_drop_count`：`bpf_ringbuf_reserve` 失败时 `+1`；`stop_trace` 日志输出 `collected=%d dropped=%llu`。`collected == MAX_NFS_TRACE_EVENTS` 或 `dropped > 0` 时，D2 升到 2MB ring + `MAX_NFS_TRACE_EVENTS=16384`（2MB/120≈17476 条，16384×120=1,966,080B，仍有余量）。
- `nfs_trace.cc`：
  - skeleton load/attach；server 不 attach。**使用 `SEC("kprobe/...")`/`SEC("kretprobe/...")` + libbpf skeleton `nfs_trace_bpf__attach()` 自动 attach**；不经过 `kprobe_events`，也不需要 `PERF_EVENT_IOC_ENABLE`（HMDFS 的 15 对 kprobe 就是这样）。手工验证时如果用了 `kprobe_events`/`perf_event_open`，才会看到“先 attach 再 enable”的额外步骤。
  - client attach 失败必须是硬错误（记录失败 probe 名并 `fail`），不能静默降级成“无事件”；server 只写空头。
  - verifier/attach 估算：**22 个 entry + 21 个 return = 43 个 `bpf_link`**；每个程序只有 CO-RE 读和一次 ringbuf reserve，无循环，远低于 5.15 verifier 的 1M insn 限制；HMDFS 已用同样 skeleton 挂 30 个 kprobe/kretprobe，43 个不构成数量问题。真正的风险是符号不存在/BTF 字段缺失，attach/load 会直接报错。
  - ringbuf callback 收集 `nfs_event`（112B）。
  - `start_trace` 清空 collected、drain ring（没有 tracepoint fd 需要 enable）。
  - `stop_trace` drain、按 timestamp 排序、`tsc_ns_to_global` 转换、按 `g_prog_end_raw` 分 prog/collection、写 `[ratio][offset][gap][count][events]`。
  - 与 `hmdfs_trace.cc` 的头部/字段顺序完全一致；`parseHmdfsTraceEvents` 可直接解析。
  - server 角色只写 `count=0` 头；`trace_enabled_for` 对 server 也 true。
- 普通事件 `Timestamp` 在 kretprobe、`EntryTs` 在 entry；`nfs_fsync_dir` 的 `Timestamp=EntryTs=now`。DAG 统一用 `[EntryTs, Timestamp]` 做窗口匹配。

---

## 5. Go 数据路径

### 5.1 IPC：不新增 parser

- `src/pkg/ipc/ipc.go:1158` 的 `parseTraceEvents` 当前：
  - `DFSName == "glusterfs"` → `parseGlusterfsTraceEvents`
  - 否则 → `parseHmdfsTraceEvents`
- NFS 走 default，即 108-byte wire parser。**不需要新增 `parseNfsTraceEvents`。**
- 更新注释/测试，说明 NFS 也使用 108-byte wire（112-byte C/ring 结构）。
- `parseHmdfsTraceEvents` 已支持 FuncID 16–20 的数值；`HmdfsFuncName` 也已有 16–20。
- `ProgIdx` 仍由 IPC 层按 executor index 设置。
- server 空 trace 头也能被 parser 消费（28-byte header + count=0）。

### 5.2 BuildVertices 的 glusterfs 硬编码拆分

当前 `dag.go:243`：

```go
glusterfs := hmcfg != nil && hmcfg.ProfileOrDefault().Name == "glusterfs"
```

这个布尔值同时承担了 6 种语义，NFS 不能直接复用：

| 语义 | GlusterFS | HMDFS | NFS | 建议字段 |
|---|---|---|---|---|
| 事件自带 path | true | false | false | `EventProfile.PathFromTracer` |
| FuncID 16–20 可用 | true | false | true | `EventProfile.ExtendedFuncs` |
| offset Size 用 FileTree（不是 ev.Size） | true | false（用 ev.Size） | **true（用 FileTree）** | `EventProfile.SizeFromTracer`（true=用 ev.Size；GlusterFS/NFS 必须 false，HMDFS 必须 true） |
| server 不产生 trace | true | false | true | 已有 `FeatureProfile.ServerPrograms` |
| full v1 planner | true | false | true | 新增 `FeatureProfile.V1Planner` |
| 同 inode 关系 | false | true | false（v1） | 已有 `EventProfile.SupportsSameInode` |

建议 `BuildVertices` 改成（已按此实现，当前 `prog/dag.go` 使用能力位）：

```go
profile := hmcfg.ProfileOrDefault()
pathFromTracer := profile.Events.PathFromTracer
extended := profile.Events.ExtendedFuncs
sizeFromTracer := profile.Events.SizeFromTracer
serverTrace := profile.Feature.ServerPrograms

if serverTrace && hmcfg.Serv_num > 0 && ev.ProgIdx < hmcfg.Serv_num {
    continue
}
...
case FuncLookup:
    if pathFromTracer {
        v.Path = ev.Path
    } else {
        v.Path, v.OldPath = lookupPathFor(profile, nodeType, ...)
    }
case FuncLink:
    if extended {
        v.OldPath, v.Path = linkVertexPaths(call) // 原 glusterfsLinkVertexPaths
    }
case FuncSymlink:
    if extended {
        v.Path, v.OldPath = symlinkVertexPaths(call) // 原 glusterfsSymlinkVertexPaths
    }
...
if !sizeFromTracer && isOffsetFunc(v.FuncID) && isOffsetCall(v.CallName) {
    v.Size = fileTreeOffsetSize(hmcfg, v.Path)
}
```

**兼容性赋值（Phase 0 必须锁住，否则 HMDFS/GlusterFS 行为会变）**：

| profile | PathFromTracer | ExtendedFuncs | SizeFromTracer | V1Planner | DagFeedback | CoverageBoard |
|---|---|---|---|---|---|---|
| HMDFS | false | false | **true**（用 ev.Size） | false | **true** | **true** |
| GlusterFS | true | true | **false**（用 FileTree） | true | **true** | **true** |
| NFS | false | true | **false**（用 FileTree） | true | **true** | **true** |

**NFS 必须 `SizeFromTracer=false`**：`offsetBucketOf` / `bucketOfOffset` 与 planner 的 `directedNodeSize` 必须用同一个 FileTree baseline。若 NFS 用 `ev.Size`（entry i_size），同程序先 write/truncate 再 pread/pwrite 时，planner 按 baseline 分桶、DAG 按实际 entry size 分桶，cell/coverage 会对不上。tracer 仍记录 entry i_size，但 DAG 在 offset call 上覆盖为 `fileTreeOffsetSize`。

同时：

- `FuncSymlink` 的 target 类型解析仍用 `pathTypeBefore + FileTree + nodeType`；NFS 可以复用；不要按 `Name=="glusterfs"`。
- `ev.Truncated` 仅 `PathFromTracer` 时检查；NFS 恒 0。
- `isEntryInoFunc` / `vertexIno` 不变；NFS 使用 `EntryIno` 表示 mkdir/create/rename/lookup 的 entry inode。
- `funcMatchesCall` / `callNameOfFunc` / `funcDefaultIsDir` / `isModifierFunc` / `isOffsetFunc` 不变；NFS FuncID 语义相同。

### 5.3 路径解析规则

**非 LOOKUP 顶点**（与 GlusterFS v1 一致）：

1. 路径型调用参数：`stat/open/creat/mkdir/rmdir/unlink/chmod/truncate/getxattr/setxattr/link/symlink/readlink`。
2. fd 类调用：从同程序产生该 fd 的 `open/creat` 回溯，再按 open 之后的 rename 时间线修正。
3. 以上都没有时，才用事件自带的 path（NFS 没有，因此为空）。

**LOOKUP 顶点**：

- NFS 没有 `ev.Path`，使用 HMDFS 的 `lookupPathFor(profile, nodeType, ...)`：
  - `ev.Ino` = parent inode；
  - `ev.EntryIno` = child inode（positive）或 0（negative）；
  - fsMd 按 node 建 `ino -> path`；
  - 父/子 inode 都来自 NFS kprobe，和 `stat.st_ino` 应当一致。
- NFS 根 inode 是动态的 `TestDirIno`，而 `write_dir_info(cwd, NULL)` 不写根；`BuildVertices` 在 `profile.Name=="nfs"` 时把 `TestDirIno` seed 成 `"."`，否则首层 lookup 的父 inode 无法反查。
- `lookupPathFor` 只对 NFS 的 `link`/`rename` 走多路径归属分支（HMDFS/GlusterFS 行为不变）：
  - positive LOOKUP 用 `EntryIno` 的 child 路径判定 old/new；child 是某一侧的严格前缀时取该侧在 `parentPath` 下的分量；
  - negative LOOKUP 用 `parentPath` 下的 old/new 候选分量 + 后置 fsMd（`nodeType`）存在性判定；两边都在或都无法判定时丢弃，不猜；
  - NFS 的 rename/link 目标 final lookup 被 `LOOKUP_RENAME_TARGET`/`LOOKUP_EXCL` early-return 过滤，因此 negative final lookup 归 source，而不是 HMDFS 的 negative=destination；
  - `parentPath=="."` 的根层和 `dirB/sub` 这类目标中间目录都覆盖；不再默认落到 old 路径。
- `mkdir`/`symlink`/`link` 走 `filename_create()`，其 `LOOKUP_CREATE|LOOKUP_EXCL` 会进入 `nfs_lookup` 但 early-return NULL；必须在 tracer 跳过，否则每次 create 都会多一个 fake negative LOOKUP，污染 `lookupPath` 顶点。
- `hmdfsRootMergeIno=6`、`MergeViewPrefix`、`firstComponentUnderRoot` 只服务 HMDFS；NFS 不依赖，也不要改这些常量。
- 测试：`TestLookupPathNFSRootMultiPath`、`TestLookupPathNFSDestinationIntermediate`、`TestLookupPathNFSFinalNegative`、`TestLookupPathNFSRenameCrossParentSource`、`TestBuildVerticesNFSRenameRoot`、`TestBuildVerticesNFSRootParent`。

**link/symlink/readlink**：

- `link(old,new)`：`OldPath=old`（target），`Path=new`（linkpath）。
- `symlink(target,linkpath)`：`Path=linkpath`，`OldPath=canonical target`。
- `readlink(linkpath)`：`Path=linkpath`。
- NFS 事件不带 target/path；全部来自 call 参数；NFS 与 GlusterFS 共用 `linkVertexPaths`/`symlinkCanonicalTarget`。
- **实现注意（已修）**：`BuildVertices` 原来 `case FuncLink`/`FuncSymlink` 只有 `if glusterfs` 分支才设置 `OldPath/Path`，NFS 会走到空路径并被 `PathEmpty` 丢弃。现在这两个 case 已改为 `EventProfile.ExtendedFuncs` 驱动，NFS 与 GlusterFS 共用 call 参数解析。
- **跨目录语义已确认**：`link`/`symlink`/`rename` 都支持跨目录。VFS 只限制 `link` 的 source/target 在**同一 superblock**、`rename` 在**同一 mount**（`do_renameat2` 的 `old_path.mnt != new_path.mnt` → EXDEV）；同一 NFS mount/export 内跨目录正常。硬链接不能指向目录（EPERM）；directory rename 不能移入自身子目录（server/VFS 返回 ENOTEMPTY/EINVAL）。这些约束在 VFS/server，tracer 不需要额外限制。
- 因此路径角色/`PathRel` 可以继续参考 GlusterFS；但 NFS 事件没有 FUSE 的 `Path/Path2`，且 `nfs_rename` 在函数内 `d_move`，source 必须 entry 读，不能照抄 GlusterFS 的返回字段。
- `FileTree` 不建模链接；linkpath 为 program-local；`HardlinkGroupKey` 规则不变。

**xattr**：

- `getxattr/setxattr` 是路径型调用；`v.Path = extractPathFromCall(call)`。
- 事件只需提供 inode/mode/ret；name 不需要写入事件（call 有）。
- `nfs4_xattr_*_nfs4_user` 天然只覆盖 `user.*`；不要为 `security.*`/`trusted.*` 增加路径。

### 5.4 重复事件与去重

**v1 不做按 syscall 去重**，理由：

- GlusterFS 的 FUSE 请求是一请求一事件；一个 `read` syscall 可能因为 readahead/分片产生多个 FUSE READ，GlusterFS tracer 没有按 syscall 去重，DAG 现有 `matchEventToCall` + 多顶点是已知近似。
- NFS 不同：probe 在 `nfs_file_read`/`nfs_file_write`/`nfs_file_fsync`/`nfs_readdir` 这些 **VFS 文件操作层**，不是 NFS RPC 层；通常一个 `read`/`write`/`fsync` syscall 只进入一次，`nfs_readdir` 一次 `getdents64` 只进入一次。一次 `ls`/`cat` 的多个事件来自多个 syscall，不是同一 syscall 内部多次。
- 如果现在加 dedup，会改变 NFS 与 GlusterFS 的 pair 位空间/覆盖统计，难以对照。

只做以下“语义性抑制/retry 丢弃”：

1. `nfs4_file_open` 返回 `-EOPENSTALE` 时丢弃（VFS 会重试）。
2. `nfs_atomic_open` 成功但 `FMODE_OPENED==0` 时不产生事件（`finish_no_open`/O_DIRECTORY；目录由 `nfs_opendir`）。
3. `nfs_setattr` 的 `ia_valid & ATTR_OPEN` 丢弃（open(O_TRUNC)/existing creat 的 VFS `handle_truncate` 二次 SETATTR，见 §4.3.3）。
4. `nfs_lookup` entry 的 `flags & (LOOKUP_EXCL|LOOKUP_RENAME_TARGET)` 直接跳过（`.nfs` 无关；函数 early-return NULL、无 RPC，见 §4.3.3）。
5. `nfs_get_link` 的 `-ECHILD` 丢弃（RCU 重试，见 §4.5.1）；否则一次 readlink 会多一条失败顶点。

**open 边界的事件数**：

- positive dentry 正常：`nfs4_file_open` 一条。
- positive dentry `-EOPENSTALE`：第一条 `nfs4_file_open` 丢弃；VFS `LOOKUP_REVAL` 重试后，要么 `nfs4_file_open` 成功一条，要么 dentry 变 negative 后 `nfs_atomic_open` 成功一条；不会两条都发。
- negative dentry 无 O_CREAT（stale retry 常见）：`nfs_atomic_open` 成功且 `FMODE_OPENED` 一条 FILE_OPEN；`finish_no_open` 不发。
- negative dentry O_CREAT 新文件：`nfs_atomic_open` created=1 一条 CREATE。
- positive dentry O_CREAT/creat：`nfs4_file_open` 一条；O_TRUNC 额外 `nfs_setattr(ATTR_OPEN)` 被抑制。
- O_DIRECTORY：`nfs_atomic_open` 不发；`nfs_opendir` 一条 DIR_OPEN。

诊断：

- `DagDiag.PerFuncVertices` 观察 READDIR/READ/FSYNC 是否异常膨胀。
- `matchEventToCall` 的 `MFTime`/`MFGap` 监控同一 call 内多事件是否落到窗口外。
- 如果 READDIR 重复导致 coverage 噪声明显，再考虑“同一 call + 同一 func + 同一 path 只保留一个顶点”的 profile 可选去重；不作为 v1 默认。

### 5.5 create/open 映射与 `callFuncClass`（v1 不修改）

**v1 决策：不修改 `callFuncClass` / `callFuncClasses`，不动 seed/mutation。**

原因：GlusterFS 已经遇到过同一问题，并在 coverage 层用“flags-ambiguous open”门控处理，而不是改 call→func 映射：

- `coverage_board.go:1072` 注释明确：

  ```text
  open(O_CREAT) event carries FuncCreate at the extractor level but the
  call name "open" is not a modifier, so its HB/CC pairs have no model cells
  ```

- `cellInModel` 对 `open` 的 temporal form 做门控，避免 out-of-model 观测抬高 found。
- `shapeDrainedLocked` 对 `ck.Variant == "open"` 直接返回 false（flags-ambiguous，保留 directed pick）。
- `TestCoverageFoundTemporalGate` 专门锁住：`open(O_CREAT)` 的 `FuncCreate` 事件可以 discovered，但不计入 found。

因此 NFS v1 复用同一套门控：

- `callFuncClass(profile, "open", isDir)` 继续返回 FileOpen/DirOpen。
- `callFuncClasses(profile, "creat", ...)` 继续返回 `{Create, FileOpen}`。
- NFS tracer 仍可按 `FMODE_CREATED` / `O_TRUNC` 产生真实事件；`open(O_CREAT)` 的 CREATE 事件由现有 gate 处理。
- `creat` existing 的 `CREATE` 事件本来就在 `{Create, FileOpen}` 预测内，不需要改映射。
- 不修改 `generateCallByName`、`randOpenFlags`、DCT、seed derivation、mutation。

**可选后续（独立项目，不纳入 NFS v1）**：flags-aware `callFuncClass` / `callFuncClasses`。它会影响 coverage board、directed plan、seed/mutation 的 shape guard，必须单独做全量回归；不要和 NFS 支持混在一起。

### 5.6 server 事件

- NFS tracer 只在 client attach；server 端 `nfs_init_trace(is_client=false)` 不 attach，只写空头。
- `BuildVertices` 对 `Feature.ServerPrograms` 的 DFS 跳过 `ev.ProgIdx < Serv_num` 的事件；即使服务端错误地产生事件，也不会进入 DAG。
- `nfsd` 的 VFS 事件是 ext4，不是 NFS magic，本来也会被 tracer 过滤。

---

## 6. Profile / planner / coverage

### 6.1 nfsProfile

已在 `src/prog/dfs_profile.go` 实现（实际复用 `glusterfsProfile.Calls`/`Paths`/`Plan`，避免复制列表漂移）：

```go
var nfsProfile = &DFSProfile{
    Name:  "nfs",
    Calls: glusterfsProfile.Calls,
    Events: EventProfile{SupportsSameInode: false, PathFromTracer: false,
        ExtendedFuncs: true, SizeFromTracer: false},
    Paths: glusterfsProfile.Paths,
    Plan:  glusterfsProfile.Plan,
    Tree:  TreeProfile{Prefix: ""},
    Gen:   GenProfile{Stash: false, Dcache: false, Fsops: true, ClientOnly: true},
    Check: CheckerProfile{SymlinkPath: true, FullType: true, WeakNlink: false,
        DiagnosticMtime: false, UserXattrsOnly: true},
    Trace: TraceProfile{Name: "nfs"},
    Feature: FeatureProfile{
        Stash: false, Dcache: false, Persistence: false, C2san: false,
        NetFailure: false, NodeCrash: false, ServerPrograms: true,
        V1Planner: true, DagFeedback: true, CoverageBoard: true,
    },
}
```

`dfsProfiles` 已增加 `"nfs": nfsProfile`。

**注意**：

- `nfsProfile` 直接复用 `glusterfsProfile.Calls`/`Paths`/`Plan`，避免复制列表漂移。
- `MaxClientNum=3` 与 1-3 topology 一致。
- `SupportsSameInode=false` 是 v1 保守决定；NFS 单 server 理论上 inode 稳定，但 `inoKey` 只保留 32-bit，先不启用。
- `Feature.V1Planner` 是新增字段；如果不加，所有 `Name=="glusterfs"` 分支都要写 `|| nfs`，不建议。

### 6.2 硬编码清单与替换

**A. GlusterFS 门控，NFS 必须进入**

| 文件/位置 | 替换 |
|---|---|
| `prog/dfs_profile.go:249` `NewFileTreeForConfig` | profile 优先；fallback 加 `nfs` 或改为 `!Profile.Tree.Prefix` |
| `prog/dfs_profile.go:266` `NamespacePrefix` | 同上 |
| `prog/dag.go:243` | `glusterfs` 单布尔 -> §5.2 capability |
| `prog/dag.go:478/483/487/508/528` | `PathFromTracer` / `ExtendedFuncs` / `SizeFromTracer` |
| `prog/coverage_board.go:662/700/717/771/1105/1928/2008` | `Feature.V1Planner`（不是 `Name=="glusterfs"`） |
| `prog/directed_plan.go:833/843/850/860/986/1892` | `Feature.V1Planner` |
| `prog/directed_plan.go:1717/1721/1725/1729/1733` + `1744 profileIncludesGlusterfsFuncs` | `Events.ExtendedFuncs`，函数改名 |
| `prog/distributed_choice.go:1651/1817/2319` | `Feature.V1Planner` |
| `prog/generation.go:393` | `Feature.V1Planner`；函数名去 GlusterFS |
| `prog/mutation.go:3737/4089` | `Feature.V1Planner` |
| `prog/seed_derivation.go:259/273` | `Feature.V1Planner` |
| `syz-fuzzer/fuzzer.go:197` `defaultMetadataDelayMs` | NFS **10000（冻结）**；当前 fork 否则掉进 30s；原版 0s 仅作对照，见 §20 |
| `syz-fuzzer/proc.go:308` | NFS 走 shared client config loader（`loadNfsConfig`/`loadSharedClientConfig`） |
| `syz-fuzzer/proc.go:323` | NFS 校验 executor count / `TotalNum` / server slots |
| `syz-fuzzer/proc.go:340` | `Feature.CoverageBoard`（见 C） |
| `syz-fuzzer/proc.go:410` | NFS 走 GlusterFS 式 `GenerateProgsForDfsFsops` 分支 |
| `syz-fuzzer/proc.go:456` | NFS 走 GlusterFS 式 `mutateDfs` 分支 |
| `syz-fuzzer/proc.go:864` | `mutateDfs` 的 `DFSName=="glusterfs"` 包含 NFS |
| `syz-fuzzer/proc.go:1390` | `Feature.DagFeedback`（见 C） |
| `syz-fuzzer/proc.go:1490` | GlusterFS 式 batch 校验包含 NFS（server slots 为空） |
| `syz-fuzzer/proc.go:1630/1643` | `Feature.CoverageBoard`/`DagFeedback`（见 C） |
| `pkg/mgrconfig/load.go:183` | NFS 单独走 `nfsconfig.ValidateV1`，不套 GlusterFS 校验 |
| `checker/conc-fs.go:368-474` | NFS 需要 full `S_IFMT`、symlink target、`user.*` 双向 xattr；见 §6.4 |
| `executor/executor.cc:115-118` `check_glusterfs_cmd` | 重命名 `check_dfs_cmd`，NFS 的 config/node-up 非 0 也要 fail；见 §9.3 |

**B. GlusterFS 门控，NFS 不应进入**

| 文件/位置 | 原因 |
|---|---|
| `pkg/ipc/ipc.go:1161` | NFS 走 108-byte wire `parseHmdfsTraceEvents`，不走 GlusterFS 1228-byte parser |
| `checker/conc-fs.go:40` | `glusterfsCSANDiag` 是 GlusterFS DHT/AFR 诊断，NFS 不需要 |
| `checker/conc-fs.go:408-419` | GlusterFS nlink/mtime B-class；NFS 用 strict（非 hmdfs 分支） |
| `checker/symsc/checker.py` `is_glusterfs` | NFS 走 generic strict，**无需 `is_nfs`**：已核对原版 `monarch-master-bak` 与当前 repo，link 由 nlink/inode 计数检查、xattr 由 `check_meta`/`getxattr`/`listxattr` 检查、symlink 由 `check_symlink` 检查；仅在 D2 发现具体漏检时才补 |
| `vm/qemu/qemu.go` GlusterFS server `data.img` 分支 | NFS 用 rootfs export，data.img 不使用（legacy NFS 分支已有，保持） |

**C. HMDFS 门控，NFS 必须进入**

| 文件/位置 | 替换 |
|---|---|
| `syz-fuzzer/proc.go:340` | 与 HMDFS/GlusterFS 共用 `LayeredChoiceStrategy`/coverage board；条件是新增 `Feature.CoverageBoard`（三者都 true），不是 `V1Planner`（HMDFS 是 false） |
| `syz-fuzzer/proc.go:1390` | DAG feedback 条件改为新增 `Feature.DagFeedback`（HMDFS/GlusterFS/NFS 都 true） |
| `syz-fuzzer/proc.go:1630` | DCT board log 条件改为 `Feature.CoverageBoard`/`DagFeedback`，NFS 进入 |
| `syz-fuzzer/proc.go:1643` | BuildVertices/ExtractPairs/ComputeFeedback 条件改为 `Feature.DagFeedback`，NFS 进入 |
| `vm/qemu/qemu.go:710` | `ip=...:::::eth0:off` 必须包含 NFS；否则 5.15 可能选到 hwsim0/gretap0/erspan0，NFS 网络起不来 |

**D. HMDFS 门控，NFS 不应进入**

| 文件/位置 | 原因 |
|---|---|
| `syz-fuzzer/proc.go:105` | HMDFS cids params 格式（NFS 是 `3 ''`，不能走这里） |
| `syz-fuzzer/proc.go:319` | HMDFS `Node_num` / executor count 校验 |
| `syz-fuzzer/proc.go:401/448` | HMDFS stash/fsops 生成与 `mutateHmdfs`；NFS 走 GlusterFS 分支 |
| `syz-fuzzer/proc.go:912` | HMDFS `Serv_num==0` 特例 |
| `syz-fuzzer/proc.go:1482` | HMDFS batch 长度检查；NFS 用 1490 的 GlusterFS 式检查 |
| `vm/qemu/qemu.go:602` | HMDFS 按 VM index 拼镜像名；NFS 单镜像 |
| `checker/conc-fs.go:45/428/432/458/463` | HMDFS remote-view nlink/mode/mtime/size 特例；NFS 用 generic strict |
| `executor/executor.cc` HMDFS agent/peer wait | HMDFS 专属启动同步 |
| `common_linux.h:265` | HMDFS test_dir |
| `checker/symsc/checker.py` `is_hmdfs` | HMDFS remote-view 特例 |

**E. 失败模式 deferred**

- `executor/common_linux.h:263` 的 GlusterFS `test_dir` 只在 `syz_failure_crash_client/server` 路径使用；NFS v1 `node_crash=false`，不需要。后续做 NFS failure 时再加 `/root/nfs-client/eifuzz_root` 分支。
- `checker/symsc/checker.py` 的 GlusterFS 分支只影响 GlusterFS；NFS 走 generic strict。**已核对原版 `monarch-master-bak/src/checker/symsc/checker.py`：它本身就是 FS 无关的**——`check_meta` 检查 nlink/mode/size/xattr（`system.nfs4_acl` 在 blacklist），`check_symlink` 检查 target，`test_self_consistency` 用 nlink vs inode 计数检查 link，`state_check` 检查 read/readlink/stat/getxattr/listxattr/getdents。当前 repo 只加了 `is_hmdfs`/`is_glusterfs` 两个例外，NFS 落回同一套 strict generic 分支，因此 **不需要新增 `is_nfs`**；D2 只做回归确认。

**F. HMDFS 常量/路径硬编码，NFS 必须处理**

- **`prog/dag.go:1841 DepthBucketOf` 使用 `MergeViewPrefix`，但对空 prefix 是安全的**：`NormalizePath` 只在前缀确实存在时剥离，NFS 的 `dirA/a` 仍是 depth 2；`DirA/a` 不会被强加 `merge_view/`。唯一风险是 NFS 初始树里恰好有顶层 `merge_view/` 目录，会被误当 HMDFS root alias。若要彻底消除歧义，可把相关调用改成 `FileTree.DepthBucketOf`（已经是 prefix-aware）；这不是 v1 blocker，但要在 D2 的 depth 诊断里确认。
- `lookupPathFor` 的 `hmdfsRootMergeIno=6` / `MergeViewPrefix` 只服务 HMDFS；NFS 用空 prefix，走 `TestDirIno -> "."` seed 和 §5.3 的 link/rename 多路径归属分支，HMDFS 常量不变。
- `firstComponentUnderRoot` 只服务 `merge_view/`；NFS 不依赖。
- `HMDFS_PAGE_SIZE=4096` 只用于 offset bucket 的 tail 判定；NFS 的 page/写回单位也是 4K，v1 沿用，但要在 Diag 中记录，不要和 NFS 的 `wsize`/`rsize` 混为一谈。
- `CanonicalizeFsMd` 是 HMDFS checker 预处理；NFS 不调用，改用 `.nfs` filter（§6.4）。

### 6.3 DCT / coverage / directed 语义

NFS 与 GlusterFS v1 共享：

- 19 root calls / 21 variant calls。
- `readlink` 只作为 `symlink` root 的 Same variant；只 HB Success。
- `link/symlink` 的 target/linkpath 双角色；`linkpath` role 只 HB。
- `setxattr` EEXIST、`getxattr` ENODATA、`rmdir`/`rename` ENOTEMPTY 的 FailurePolicy。
- `mkdir`/`creat` fresh-fresh race；`rmdir`/`unlink`/`rename` 的 failure shape。
- `DualPathCausalEnabled=true`、`PathStateTracking=true`。
- `HardlinkGroupKey` 只用于 directed/C2 authority；不进入 FileTree/DCT/cellKey/checker。
- `SupportsSameInode=false`；DAG 只做路径相等/父子/同父/None。
- **语义风险（不是漏定位）**：`coverage_board.go:1928 producibleRetsFor` 的 GlusterFS 分支把 `link/symlink/readlink` 限定为 `RetSuccess`；NFS 实际可能返回 EEXIST/ENOENT。v1 先沿用 `V1Planner` 表，D2 若看到这些 cell 记为 out-of-model，再给 NFS 增加专用 ret 列表；不要只把 `Name=="glusterfs"` 改成 `V1Planner` 就认为语义完全等价。

**NFS 可确定构造的 standalone 失败 cell（v1 与 GlusterFS `V1Planner` 相同）**：

| call | RetB | 触发 | NFS 回调 |
|---|---|---|---|
| `rmdir` | `RetFailure`（ENOTEMPTY） | 目标是已存在的非空目录 | `nfs_rmdir` |
| `rename` | `RetFailure`（ENOTEMPTY） | 源是目录，目标是同父非空目录 | `nfs_rename` |
| `getxattr` | `RetFailure`（ENODATA） | 目标存在、key 未设置 | `nfs4_xattr_get_nfs4_user` |
| `setxattr` | `RetEEXIST` | key 已存在且调用带 `XATTR_CREATE` | `nfs4_xattr_set_nfs4_user` |

**不构造（VFS 短路，NFS 回调不会命中）**：

- `unlink`/`rmdir`/`rename` 的 ENOENT：negative dentry 在 VFS `do_*` 里就返回；只有 `nfs_lookup` negative（Ret=0），没有 unlink/rmdir/rename 事件。
- `mkdir` EEXIST、`link`/`symlink` EEXIST：目标 positive dentry 时 VFS `filename_create` 直接 EEXIST；只有“server 已存在 + client 负 dcache”才会进 NFS 回调，单程序不可确定。
- `creat` Failure：已有文件是 Success（truncate）；目录/缺父路径在 VFS 短路。
- `stat`/`chmod`/`truncate` ENOENT：VFS lookup 为负；没有 getattr/setattr 事件。
- `read`/`write`/`fsync`/`close`/`getdents64`/`readlink`：没有可由文件树状态确定的 NFS 回调失败。
- `rename` Failure 必须源目录、目标非空目录；源文件→非空目录会在 VFS `may_delete` 返回 EISDIR，到不了 `nfs_rename`。
- **已知限制（P1-2）**：directed rename 的 `ENOTEMPTY` 只构造同父 source/destination；跨父 rename 由 DCT/seed 生成。D2 前不改 directed/causal planner，D2 通过反馈观察 rename cell。

以上四种是**单程序 directed 可构造**；CC 并发下 `mkdir`/`link`/`symlink` 的 EEXIST、`unlink`/`rmdir`/`rename` 的 ENOENT 等也可能出现，但属于 race，不作为确定性构造。

**NFS fresh-fresh：核心是冲突，不是 cell 合同**：

- `freshSameForms` 的注释本身就是 “concurrent create/delete/lookup outcomes, not single-operation failure injection”；它的首要作用是让两个 client 在同一 fresh path 上调度 create/open/delete/stat 冲突，cell 是否命中是观察结果，不是构造前提。
- 因此 NFS **保留**现有冲突对：`mkdir/creat`、`creat/creat`、`creat/open`、`mkdir/open`、`creat/unlink`、`mkdir/rmdir`、`creat/stat`、`creat/chmod`、`mkdir/stat`、`mkdir/chmod`、`creat/read`、`creat/write`、`mkdir/getdents64`。不要因为某个 RetB 不保证命中就把冲突对删掉或收窄成只有 `mkdir EEXIST`。
- NFS 的事件预期只作为**诊断/覆盖率解释**：
  - `creat/open`：现有 directed 生成路径已经是 `directedNodeFlags` → fresh file 不在树里 → 返回 `O_RDWR`（不是 `O_CREAT`），`generateOpenCallSeq` 直接使用该 flags。所以失败侧（variant 先跑、路径还不存在）会进 `nfs_atomic_open` 并返回 `-ENOENT`，FILE_OPEN failure 是现有实现就能产生的；不需要新 gate。
  - `mkdir/open`：`directedVariantCallsSeq` 已有显式分支 `plan.FreshSame && plan.Cell.TypeB && variant=="open"` → `O_DIRECTORY`。所以 flags 也是对的；只是失败侧 `nfs_atomic_open` 走 `no_open -> nfs_lookup -> finish_no_open` 时可能不发 open 事件，只剩 nested `nfs_lookup` `Ret=0`。保留冲突，cell 不命中记 diagnostic。
  - `creat/stat`/`chmod`、`mkdir/stat`/`chmod` 的 ENOENT 可能只留下 `nfs_lookup` `Ret=0`；`creat/unlink`、`mkdir/rmdir` 的 ENOENT 也可能在 VFS 短路；`mkdir/creat` 的 creat 撞目录在 VFS EISDIR。它们仍是有效的 create-vs-lookup/delete 冲突，只是不要把预测的 RetB 当保证。
  - 只有当一侧完全到不了任何 NFS probe 时，这个冲突对才不可观测；这是诊断问题，不是 cell 不命中就删。
- 结论：`plannableFreshSameFormsFor` 对 NFS 应**保留冲突矩阵**，只增加 NFS 的 expected-cell/observability 诊断；不要按 cell 白名单收窄。standalone 的四种失败仍是唯一“确定构造失败 cell”的集合，二者职责不同。

**可选扩展**：`open` ENOENT（negative dentry、无 O_CREAT）能到 `nfs_atomic_open` 并返回 -ENOENT；但 `randOpenFlags` 不保证无 O_CREAT，需要 directed-only 的 flag override + fresh path。v1 暂不加，避免动生成器；若加，不改 seed/mutation，只改 directed plan 的 flag。

**实现注意**：把 `directedVariantKinds` / `producibleRetsFor` 里的 `profile.Name == "glusterfs"` 改成 `profile.Feature.V1Planner`。NFS 的 `V1Planner=true` 后会自动得到上面四种 standalone 失败；如果保留 name 判断，NFS 会落到 HMDFS default，错误地把 standalone `mkdir EEXIST`/`unlink ENOENT`/`rmdir ENOENT` 当可构造。fresh-fresh 冲突矩阵另走保留/诊断路径，不受这条影响。

standalone 的四种失败/FailurePolicy 不需要 NFS 专用代码，`V1Planner` 打开后沿用 GlusterFS 表即可；fresh-fresh 则保留完整冲突矩阵，不按 cell 收窄，只对 NFS 的事件预期/可观测性做诊断。

### 6.4 CSAN / checker NFS 策略

NFS 是单 server，client 看到的是同一份元数据；建议比 GlusterFS 更严格：

- 全 `S_IFMT` 比较（file/dir/symlink）。
- mode 权限位、regular file size 比较。
- symlink target 比较。
- `user.*` xattr 双向比较（忽略 `system.nfs4_acl`、`security.selinux`）。
- nlink / mtime：过滤 `.nfs` 后按 strict 比较；只有非 `.nfs` 路径出现 D2 误报，才降为 B-class diagnostic（类似 GlusterFS）。
- **[已实现] 代码落点**：`compareFileMetaWithDiag` 原来把 full `S_IFMT`、`SymlinkPath`、双向 `user.*` 都放在 `isGlusterfs` 分支里；现在加入 `isNfs`：
  - `isGlusterfs || isNfs` -> full `S_IFMT`；
  - `isGlusterfs || isNfs` -> `m1.SymlinkPath != m2.SymlinkPath`；
  - `isGlusterfs || isNfs` -> `xattrCmpUser`；
  - NFS 的 nlink/mtime 仍走非 GlusterFS/非 HMDFS 的 strict 分支；
  - HMDFS 的 `!= hmdfs` 排除和单向 `xattrCmp` 保持不变；
  - 注意：`CheckerProfile.WeakNlink/DiagnosticMtime` 目前未被 `compareFileMetaWithDiag` 读取，NFS profile 设 false 只是声明；strict 实际走 checker 的默认分支（非 GlusterFS，且 `fsType != "hmdfs"` 的 nlink/mode/mtime/size 比较）。
  - `glusterfsCSANDiag` 不需要 NFS；若以后 NFS 需要 B-class，改名 `dfsCSANDiag`、日志 `<dfs>-csan.log`。
- **[已实现] `.nfs` 过滤有两层**：
  - metadata 遍历：`getmetadata.h` 的 `write_dir_info()` 在 `file_stat`/递归前用 `is_nfs_silly_name()` 跳过精确 `.nfs` + 24 hex（NFS-only）。async sillydelete REMOVE 可能在 readdir 与 stat 之间删掉 `.nfs` 文件，不跳过会触发 `fail("file_stat ... failed")`；CSAN 入口过滤只处理比较阶段，不能替代这里。
  - CSAN 入口：`ConcFSCheck` 在 file count/missing 之前过滤，防止 `.nfs` 路径造成 count/nlink 假差异；只改 checker，不改 executor/DAG/seed/mutation。
  - 依据 `fs/nfs/unlink.c:409-469`：`SILLYNAME_PREFIX=".nfs"` + 16 位十六进制 fileid + 8 位十六进制 counter，即 `.nfs` 前缀、总长 28。
  - 不要用宽泛的 `strings.Contains(path, ".nfs")` 或只匹配后缀；必须 NFS-only + basename 精确匹配，避免误删用户合法文件。
  - 过滤 `.nfs` 只消除路径/count/nlink 假差异；sillyrename/REMOVE 对父目录 mtime/size 的影响靠 v1 的 10s settle 覆盖。
- server fsMd 不参与（`lfs_based=false`）。
- **symsc 结论（已核对原版）**：`monarch-master-bak/src/checker/symsc/checker.py` 是 FS 无关的，NFS 自动走 generic strict：
  - `check_meta`：nlink/mode/size、每个 crashed xattr 必须在 emulated inode 中存在且值一致；`black_list=["system.nfs4_acl"]`；
  - `check_symlink`：`inode.target` vs `IDX_SYMTARGET`；
  - `test_self_consistency`：非目录 `nlink == count(same inode)`，覆盖 hardlink；
  - `state_check`：`read/readlink/pread64` checksum、`stat/fstat`、`getxattr`、`listxattr`、`getdents`。
  当前 repo 只加了 `is_hmdfs`/`is_glusterfs` 例外，NFS 落回 strict generic，**不需要 `is_nfs`**；D2 只做回归确认。
- `initTreeSubset` 空前缀；NFS `FileTree.Prefix=""`。

---

## 7. Config / topology

### 7.1 nfs-1-3 config

目标文件：`fuzz-config/eval-config/non-fault-mode/nfs/nfs-1-3-normal.cfg`

模板（路径用占位符，实际配置时替换）：

```json
{
  "target": "linux/amd64",
  "workdir": "<NFS_WORKDIR>/",
  "image": "<NFS_IMAGE_DIR>/stretch.qcow2",
  "sshkey": "<NFS_IMAGE_DIR>/stretch.id_rsa",
  "monarch": "<MONARCH_SRC>/",
  "enable_syscalls": [
    "open", "read", "write", "close", "stat", "pread64", "pwrite64",
    "fsync", "fdatasync", "truncate", "getdents64",
    "rename", "mkdir", "rmdir", "creat", "unlink", "chmod",
    "link", "symlink", "readlink", "getxattr", "setxattr"
  ],
  "disable_syscalls": [
    "bpf$*", "mount", "ioctl$*", "fcntl$setlease", "openat$*", "write$P9*"
  ],
  "server_num": 1,
  "fuzzing_vms": 4,
  "dfs_name": "nfs",
  "dfs_setup_params": "3 ''",
  "initial_dir": "<NFS_INITIAL_DIR>/",
  "kernel_server": true,
  "kernel_client": true,
  "net_failure": false,
  "node_crash": false,
  "enable_csan": true,
  "enable_c2san": false,
  "enable_server_feedback": true,
  "enable_client_feedback": true,
  "vm": {
    "cmdline": "net.ifnames=0",
    "count": 4,
    "cpu": 2,
    "mem": 4096,
    "kernel": "<NFS_IMAGE_DIR>/kernel-5.15-nfs-bzImage"
  }
}
```

说明：

- `dfs_setup_params` 的第一个 `3` 是 **client 数**，不是 server 数；`nfs-config.sh` 签名是 `start_ip client_cnt mount_opts`。Monarch 的 1-1 配置是 `"1 ''"`、1-2 配置是 `"2 ''"`（已核对 `fuzz-config/all-config/nfs/1-2/default/nfs-normal.cfg`）；我们的 1+3 必须写 `"3 ..."`。如果照抄 `"1 ''"`，`nfs-config.sh` 只会 mount 一个 client，另外两个 client 的 `/root/nfs-client` 不可用，D2 会直接失败。v1 写 `"3 ''"`：`3` 是 client 数，`''` 是空 `mount_opts` 占位，不是挂载选项。
- `initial_dir` 必须有 manifest；否则 FileTree 为空，coverage/DCT 无法工作。
- `mem=4096` 为起点；如果 NFS server/rsync OOM，再升 8192/10240。
- `enable_c2san=false` 表示不做 C2SAN bug 检测，但 CSAN/symsc 仍可能跑；见 §6.4。

**与 `fuzz-config` 现有 NFS 配置的对照**：

- 参考文件：`fuzz-config/eval-config/non-fault-mode/nfs/nfs-{c,s,cs}-normal.cfg`、`fuzz-config/all-config/nfs/1-1/{default,non-default}/nfs-{normal,failure}.cfg`、`fuzz-config/all-config/nfs/1-2/...`。
- 沿用：`target=linux/amd64`、`image=.../stretch.qcow2`、`sshkey=.../stretch.id_rsa`、`kernel=.../kernel-5.15-nfs-bzImage`、`workdir`/`monarch` 占位符、`dfs_name=nfs`、`server_num=1`、`kernel_server/client=true`、`disable_syscalls` 列表、`vm.cmdline=net.ifnames=0`、`vm.cpu=2`、`net_failure/node_crash=false`。
- Monarch NFS mount 配置的实际分组（已核对）：
  - `1-1/default`: `"1 ''"`；`1-1/non-default`: `"1 'noac,nocto'"`。
  - `1-2/default`: normal `"2 ''"`、failure `"2 'noac,sync,cto'"`。
  - `1-2/non-default`: normal `"2 'noac,nocto'"`、failure `"2 'nocto,actimeo=10,async'"`。
  - 因此 `noac,sync,cto` 是 Monarch 自己的“一致性优先”故障配置，但 v1 不采用；v1 用默认 mount（保留 attribute cache + 默认 cto）+ 10s settle。`nocto,actimeo=10,async` 是 `non-default` 故障注入下的弱一致性/缓存组合，不是默认值，也不是我们 CSAN 的基线。
- **CSAN 配置差异（关键）**：`eval-config/{non-fault-mode,fault-mode}/nfs/*.cfg` 全部 `enable_csan=false`、`dfs_setup_params="1 ''"`，没有 CSAN 比较；原版 `all-config/nfs/1-2/*/nfs-normal.cfg` 虽然 `enable_csan=true`，但用的是 `"2 ''"` + **原版无 metadata delay**（`Monarch-master-bak` 的 `write_metadata()` 在 `clt_finish()` 后直接遍历），且只有 2 clients。当前 repo 的 30s 是后来补的 `defaultMetadataDelayMs`，不是原版。v1 选择默认 mount + 10s；`noac` 只作为 D2 出现 stale-attr 差异时的 fallback。
- 有意改动：
  - `enable_syscalls`：Monarch 的 NFS 配置是宽泛 syscall 列表（含 `readv/writev/chown/faccessat/*at/removexattr/flock/lseek/fcntl` 等）；NFS v1 只保留 GlusterFS 对齐的 **22-call** 集合，避免无事件/噪声 call 进入 DAG/coverage。
  - `fuzzing_vms: 3 → 4`、`vm.count: 3 → 4`：从 1-2 的 3 VMs 扩到 1 server + 3 clients。
  - `dfs_setup_params: "1 ''"/"2 ''" → "3 ''"`：第一个数字是 client 数，`''` 是空 `mount_opts` 占位；不传 `noac/nocto/actimeo`，client mount 就是 `vers=4.2,timeo=1,retrans=1,soft`。`nocto` 因 flush 点不确定不用；export 沿用默认镜像。10s 是 `MetadataDelayMs`，不在 `dfs_setup_params` 里。
  - `enable_csan: false → true`（Monarch `eval-config` 多为 false，`all-config` NFS 1-1/1-2 normal 多为 true，存在差异）；`enable_c2san=false`。
  - `enable_server_feedback`/`enable_client_feedback`：Monarch 的 c/s/cs 配置分别只开一侧或两侧；NFS 1-3 按目标要求两侧都开。
  - `vm.mem: 10240 → 4096` 作为 4-VM 起点；OOM 再升 8192/10240。
  - 新增 `initial_dir`：Monarch NFS 配置没有显式 manifest；FileTree/coverage 需要，不能省略。
- `fault-mode/nfs/*` 不纳入 v1（normal 模式）。

### 7.2 nfsconfig 校验

已新增 `src/pkg/nfsconfig/nfsconfig.go`：

```go
const (
    V1Servers = 1
    V1Clients = 3
    V1FuzzingVMs = 4
    v1SetupParams = "3 ''"
    v1NoacSetupParam = "3 'noac'"
)

func ValidateV1(params string, servNum, fuzzingVMs int) (servers, clients int, err error)
```

规则：

- 归一化单/双引号后必须是 `3 ''`（默认，`3` = client 数，`''` = 空 mount_opts 占位）或 `3 'noac'`（仅 D2 stale-attr fallback）；其他 opts 拒绝。
- `servNum == 1`。
- `fuzzingVMs == 4`。
- 返回 `(1, 3)`。

`src/pkg/mgrconfig/load.go` 增加：

```go
if cfg.DFSName == "nfs" {
    if _, _, err := nfsconfig.ValidateV1(cfg.DfsSetupParams, cfg.ServNum, cfg.FuzzingVMs); err != nil {
        return err
    }
}
```

测试与 GlusterFS `glusterfsconfig_test.go` 对齐。

### 7.3 共享 client config loader

`src/syz-fuzzer/glusterfs_config.go` 的 `loadGlusterfsConfig` 逻辑对 NFS 完全适用：

- `Serv_num=1`、`ClientNum=3`、`TotalNum=4`、`RootProgIdx=1`、`Node_num=3`。
- `RootPrefix=""`。
- `Cids` 重复 `"shared"` 3 次。
- 清空 persistence/stash。
- 读 `shared.file/.dir/.tmpdir/empty_dirs.info`，空前缀。

已实现：

- 重命名为 `loadSharedClientConfig`，接受 `validate func(...)`；`loadGlusterfsConfig`/`loadNfsConfig` 各自包一层。
- 不复制 120 行到 NFS；两套 manifest 格式保持同源。
- `NewProc` 已增加 `else if hc.DfsName == "nfs"` 调用。

### 7.4 VM / QEMU / network

- `server_num=1`；QEMU index 0 = server，1–3 = clients。
- `qemu.go` 的 legacy `ImageDevice` 路径有 NFS server `data.img` 分支（index 0）；`UseNewQemuImageOptions` 路径没有 NFS data.img。NFS export 在 rootfs，`data.img` 业务上不使用，但 legacy 分支仍会 attach **`$(dirname(image))/../data.img`**（例如 image 为 `/data/dimage-kernel/nfs/stretch.qcow2` 时，文件是 `/data/dimage-kernel/data.img`），所以 D2 前必须确认该文件存在（或移除 NFS data.img 分支/创建 empty raw），不能假设“不使用”就不会 attach。
- `init_ip` 是 server IP；NFS client 由 `nfs-config.sh` 从 `start_ip+1..+3` SSH 挂载。
- QEMU 4 VM 的 MAC/IP 必须与 `nextip` 顺序一致；D2 前用 `ip -4 addr` 对照。
- `qemu.go:710` 的 `ip=...:::::eth0:off` 已加入 NFS；否则 5.15 可能选到 hwsim0/gretap0/erspan0，NFS 网络起不来。
- NFS 镜像/kernel 对所有 4 VM 相同；server/client 角色由 executor index 决定。

---

## 8. 镜像与脚本

### 8.1 镜像构建参考（v1 使用默认镜像）

**当前状态（镜像构建脚本不写 export）**：`nfs-create-image.sh:182` 只 `apt-get install nfs-kernel-server`，不写 `/etc/exports`，也不建 `/root/nfs-server`/`/root/nfs-client`。运行时 `nfs-config.sh` 只在 `/etc/exports` 缺少 `/root/nfs-server` 行时补一行 `async,rw,fsid=0,no_root_squash`，不覆盖镜像已有选项；`sync/no_subtree_check/insecure` 仍是可选项。**v1/D2 使用默认 `stretch.qcow2`，不运行、不修改 `nfs-create-image.sh`；它只作为未来重建镜像的参考。** 下面补的是镜像构建目标。

**D2 前默认镜像检查（不重建）**：在 server 上确认 `which rsync sshpass`、`ls /root/nfs-server /root/nfs-client /home/baseline/nfs`、`cat /etc/exports`；**`src/dfs-config/nfs/*.sh` 会在每台 VM 启动时由 syz-manager 自动 scp 到 `/root`（`manager.go` 遍历 `DFSConfigBins` 下的 `.sh`），所以不需要把脚本烘进镜像；只需确认 manager 的源码路径包含最新脚本**。在 host 确认 `<NFS_IMAGE_DIR>/stretch.qcow2`、`stretch.id_rsa`、`kernel-5.15-nfs-bzImage`，以及 legacy `ImageDevice` 路径需要的 `data.img`（`$(dirname(image))/../data.img`）。缺项一次性手工补到默认镜像/VM；只有未来重建才执行下面的构建清单。

**仅未来重建时**，`src/dfs-config/nfs/nfs-create-image.sh` 需要（或单独 build 脚本）：

1. 包：
   - `nfs-kernel-server`（含 nfsd/exportfs/mount.nfs）
   - `rsync`（restore 必需）
   - `sshpass`（`nfs-config.sh`/`nfs-node-up.sh` 必需）
   - `attr`（可选；手工 xattr smoke 方便；生产可不依赖）
   - `perl`（已有；手工 xattr smoke 用 syscall）
   - `timeout`/coreutils（已有）
2. 目录：
   - `/root/nfs-client`（client 挂载点，空目录）
   - `/root/nfs-server`（server export 根）
   - `/home/baseline/nfs/`（baseline 树）
3. `/etc/exports`：

**默认镜像已有这条，v1/D2 直接沿用，不重建、不改。** 原版镜像通常是：

```text
/root/nfs-server *(async,rw,fsid=0,no_root_squash)
```

原版 NFS 1-2 CSAN 就是用它跑的；`sync` 影响 durability/commit，不是 GETATTR 可见性，对 CSAN 的 mtime/nlink 比较不是必需。只有 D2 实测到 server 端提交/可见性问题，才在 `nfs-config.sh` 里临时改成：

```text
/root/nfs-server *(rw,sync,no_subtree_check,no_root_squash,fsid=0,insecure)
```

   - `fsid=0` 是 NFSv4 pseudo-root，客户端挂 `server:/`；默认镜像已有。
   - `no_root_squash` 保证 root 的 chmod/setxattr/chown 语义；默认镜像已有。
   - `sync` 是可选加固，不是跑起来的必要条件；不要为了 CSAN 强行重建镜像。
   - `no_subtree_check`/`insecure` 也是可选；默认 line 没有也能工作。
   - **客户端 mount 不写 `sync`**：v1 不传 `noac`，client 默认就是 `async`；`nfs-config.sh:13` 的裸 `sync` 是 shell flush，不是 NFS mount/export option。
   - **客户端不使用 `nocto`**：Monarch 的 `src/dfs-config/nfs/readme.md` 明确写 "nocto means the flush point is non-deterministic"；CSAN 需要确定的 close/flush 点，因此保留默认 close-to-open（cto）。v1 不传 `noac`，保留默认 attribute cache。
   - **与 Monarch 配置的差异（有意）**：Monarch 的 NFS 配置不只一种：`1-1/default` 是 `"1 ''"`，`1-1/non-default` 是 `"1 'noac,nocto'"`，`1-2/default` normal 是 `"2 ''"`、failure 是 `"2 'noac,sync,cto'"`，`1-2/non-default` normal 是 `"2 'noac,nocto'"`、failure 是 `"2 'nocto,actimeo=10,async'"`。v1 采用最接近原版 `1-2/default normal` 的默认 mount：只加 `vers=4.2,timeo=1,retrans=1,soft`，不传额外 opts；不用 `nocto`（flush 点不确定），也不用 `actimeo=10,async`（故障注入下的弱一致性组合，见下一条）。`nfs-config.sh` 先沿用这个超时基线，D2 监测 EIO/ETIMEDOUT；若 3 clients 下出现假超时，再调大（例如 `timeo=10,retrans=2`），不在没有实测时预先改。`noac` 只作为 D2 stale-attr 差异的 fallback；server export 沿用默认镜像。
   - **为什么不用 `actimeo=10,async`**：`async` 管写回（不强制每次都等 server commit），`actimeo` 管 attribute cache 有效期，二者在 NFS 里是独立的；不是“因为 async 才把 actimeo 改成 10”。`actimeo=10` 把 file/dir 的 min/max 都设为 10s（默认是 file 3–60s、dir 30–60s），是一个有界缓存，不是比默认更激进的缓存。它和 `nocto`、`async` 一起，构成 Monarch `non-default` **failure** 配置的弱一致性组合：断网注入时靠缓存和写回让负载继续跑，10s 把陈旧窗口限制在 metadata 收集延迟以内。我们的目标是确定性 CSAN，不是 fault-mode 存活；`nocto` 让 flush 点不确定，`async` 让写可见性滞后，`actimeo=10` 又会和 0s/10s metadata delay 卡边界，所以 v1 不用。若未来因性能评估 `actimeo`，应保持 `nocto` 关闭、用 `sync`/默认 cto，并确保 `metadata_delay > actimeo`。
   - `insecure` 可保留，兼容非特权端口；不影响生产。
4. `systemctl disable nfs-kernel-server`，避免开机自动启动后 `nfs-config.sh` 再 restart 触发 `svc_destroy` panic。由 `nfs-config.sh` 显式启动。
5. root 认证：
   - `nfs-config.sh` 使用 `sshpass -p 123456`；镜像必须设置 root 密码 `123456`，或改写脚本用 SSH key。
   - 与 GlusterFS 脚本保持一致：设置 `123456` 最简单；fuzzer 主通道仍用 SSH key，不使用密码。
6. Debian stretch EOL：
   - 重建时使用 `archive.debian.org` + `Acquire::Check-Valid-Until false`，或直接使用已验证的 `stretch.qcow2`。
   - 不要在 stretch 中混入 focal/bullseye 包。

### 8.2 nfs-config.sh

原脚本问题（已修）：

- `exportfs -a` + `systemctl restart nfs-kernel-server` 无条件执行。
- client mount 后台 `sshpass ... &`，`wait` 不检查每个挂载是否成功。
- 没有 `set -e` / 失败退出。
- **没有显式启动 `rpc.statd`**；手工验证中缺少 statd 会让 `mount.nfs` 卡在 `start-statd`。不能只依赖 `nfs-kernel-server` 服务，它不保证 statd 已运行。

已实现逻辑（保留现有 `nextip()`）：

```bash
#!/bin/bash
set -u
start_ip=$1
client_cnt=$2
mount_opts=$3

ensure_statd() {
    if ! pgrep -x rpc.statd >/dev/null 2>&1; then
        systemctl start nfs-common 2>/dev/null || \
        systemctl start rpc-statd 2>/dev/null || \
        rpc.statd 2>/dev/null || \
        /sbin/rpc.statd 2>/dev/null || \
        /usr/sbin/rpc.statd 2>/dev/null || exit 1
    fi
}

# server: idempotent start, never unconditional restart
ensure_statd
if ! systemctl is-active --quiet nfs-kernel-server; then
    systemctl start nfs-kernel-server || exit 1
fi
if [ "$(cat /proc/fs/nfsd/threads 2>/dev/null || echo 0)" = "0" ]; then
    rpc.nfsd 8 || exit 1
fi
# 默认镜像应已有；仅在缺失时补，不覆盖已有 async/sync 选择
if ! grep -q '^/root/nfs-server[[:space:]]' /etc/exports 2>/dev/null; then
    echo '/root/nfs-server *(async,rw,fsid=0,no_root_squash)' >> /etc/exports
fi
exportfs -ra || exit 1

# clients: nfs-remount.sh does statd + umount + mkdir + mount
cur_ip=$(nextip "$start_ip")
i=0
rc=0
while [ $i -lt "$client_cnt" ]; do
    timeout 60s sshpass -p 123456 ssh -o StrictHostKeyChecking=no \
        root@"$cur_ip" \
        "bash /root/nfs-remount.sh '$start_ip' '$client_cnt' '$mount_opts' $i" || rc=1
    cur_ip=$(nextip "$cur_ip")
    i=$((i+1))
done
[ $rc -eq 0 ] || exit 1
```

注意：

- 不要用 `systemctl restart`；如果 nfsd 已经 active 但 threads=0，用 `rpc.nfsd 8`。
- `exportfs -ra` 刷新 export，不需要重启 nfsd。
- **client loop 通过 SSH 执行 `bash /root/nfs-remount.sh`**；该脚本由 syz-manager 启动 VM 时自动 scp 到每个 client 的 `/root`（见 §8.4），`nfs-config.sh` 自身只负责 server 启动/export 和逐 client 调用。
- **server 和每个 client 都必须确保 `rpc.statd` 在跑**；`nfs-kernel-server` 只负责 nfsd/mountd，不保证 statd。缺少 statd 时 `mount.nfs` 可能在 start-statd 卡住，这是手工验证实际踩到的坑。
- 默认镜像已有 `/etc/exports`，**不要每次覆盖**；只在 `exportfs -ra` 前检查 `/root/nfs-server` 行是否存在，缺失时才补，且不要强行把 `async` 改成 `sync`（除非 D2 证实需要）。
- `timeout` 避免 SSH/挂载挂死。
- `timeo=1`（0.1s）/`retrans=1`：沿用 Monarch 原脚本；3 clients + 默认 mount 下可能偏激进，D2 监测 EIO/ETIMEDOUT；若出现假超时再调大（如 `timeo=10,retrans=2`），不在没有实测时预先改。`soft` 保留以避免 server 异常时挂死。
- 返回非 0 让 executor 的 `check_dfs_cmd` 失败（见 §9.3）。

### 8.3 nfs-node-up.sh

实现前的问题（已修）：

- server 分支原来 `exportfs -a; systemctl restart nfs-kernel-server`。
- client 分支原来 `umount -f`/`mount` 没有 `|| exit 1`。
- 原脚本**没有显式保证 `rpc.statd`**；client remount 前缺 statd 会卡住。

已实现行为（当前脚本）：

`nfs-node-up.sh` **只保留节点启动/崩溃恢复语义**；client remount 统一交给 `nfs-remount.sh`。client 分支只做一次 `exec bash` 转交，不包含 `umount`/`mount`/`statd` 逻辑：

```bash
#!/bin/bash
set -u
start_ip=$1
client_cnt=$2
mount_opts=$3
cur_idx=$4

ensure_statd() {
    if ! pgrep -x rpc.statd >/dev/null 2>&1; then
        systemctl start nfs-common 2>/dev/null || \
        systemctl start rpc-statd 2>/dev/null || \
        rpc.statd 2>/dev/null || \
        /sbin/rpc.statd 2>/dev/null || \
        /usr/sbin/rpc.statd 2>/dev/null || exit 1
    fi
}

# Node start / crash recovery only.  Per-round client remounts live in
# nfs-remount.sh and are driven by the executor's post_restore hook.
if [ "$cur_idx" -lt 1 ]; then
    ensure_statd
    if ! systemctl is-active --quiet nfs-kernel-server; then
        systemctl start nfs-kernel-server || exit 1
    fi
    if [ "$(cat /proc/fs/nfsd/threads 2>/dev/null || echo 0)" = "0" ]; then
        rpc.nfsd 8 || exit 1
    fi
    exportfs -ra || exit 1
else
    exec bash /root/nfs-remount.sh "$start_ip" "$client_cnt" "$mount_opts" "$cur_idx"
fi
```

- `cur_idx=0` server；1–3 client。
- **这里修改 `nfs-node-up.sh` 不是让它承担每轮 remount**：它仍是节点启动/崩溃恢复入口；client 分支只把动作转交给 `nfs-remount.sh`，避免 crash 恢复和正常每轮 restore 维护两套挂载逻辑。
- **每次 restore 后 client remount，清 dcache/attr cache；由 §9.1 的 `post_restore` hook 直接调用 `nfs-remount.sh`，不走 node-up，server 不重启。**
- server 分支不 restart；只用 idempotent start + `rpc.nfsd 8`（threads=0 时）+ `exportfs -ra`。
- `nfs-node-down.sh` 当前缺失；normal 模式不需要。若后续做 fault/crash，再补 `umount -f`（client）/ `exportfs -u`（server，谨慎）。

### 8.4 nfs-remount.sh

`nfs-remount.sh` 是 **每轮 restore 后 client remount** 的专用脚本；不处理 server/export/nfsd。签名与 `nfs-node-up.sh` 保持一致，方便 `post_restore` 直接复用完整 `dfs_setup_params`（`3 ''`）：

```bash
#!/bin/bash
set -u
start_ip=$1
client_cnt=$2      # unused; keep for dfs_setup_params compatibility
mount_opts=$3
cur_idx=$4         # unused; keep signature compatibility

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
if [ -n "$mount_opts" ]; then opts="$opts,$mount_opts"; fi

ensure_statd
cd /root || exit 1

if grep -q ' /root/nfs-client ' /proc/mounts; then
    # Mounted: EBUSY must be fatal.  Silently continuing would stack a second
    # NFS mount over the old one and leave the old superblock/state alive.
    timeout 30s umount -f /root/nfs-client || exit 1
fi
mkdir -p /root/nfs-client
timeout 30s mount -t nfs -o "$opts" "$start_ip":/ /root/nfs-client || exit 1
```

- `client_cnt`/`cur_idx` 不参与逻辑，但保留位置，避免调用方拆分 `dfs_setup_params` 时丢掉空 `$3`。
- **`umount` 不会删除 `/root/nfs-client`**；`mkdir -p` 只是防御性幂等操作。真正需要 `rm -rf` + `mkdir` 的是 server 的 `/root/nfs-server/eifuzz_root`。
- **不要用 `umount -f ... || true`**：未挂载时跳过 `umount` 是对的；已挂载但 `umount -f` 失败（典型是 EBUSY）必须 `exit 1`，否则 `mount` 会在旧 mount 上再叠一层，旧 superblock/clientid 和旧 dcache 都不会消失。脚本用 `/proc/mounts` 区分“未挂载”和“卸不掉”。
- 脚本里的 `cd /root` 只改变脚本自身 shell 的 cwd；**它不能替 executor 的进程换 cwd**。真正保证 `umount` 不 busy 的是 §9.2.1 的两点：NFS client handshake chdir `/root`（父进程不再持有 mount），以及 `nfs_restore_initial` 在 barrier 前 `chdir("/root")`（loop 进程在 remount 时不在 mount 内）。`cd /root` 只是避免脚本自己的相对路径落在挂载点里。
- 失败 `exit 1`，让 `post_restore` 直接 `fail`。
- **脚本部署方式**：syz-manager 每次启动 VM 时自动把 `src/dfs-config/nfs/*.sh` scp 到 `/root`（`manager.go` 遍历 `DFSConfigBins`），所以 `nfs-config.sh`/`nfs-node-up.sh`/`nfs-remount.sh` 不需要烘进 `stretch.qcow2`；`-snapshot` 下 VM 关机后脚本消失，下次启动会重新复制。`nfs-trace-test` 不是 `.sh`，仍需手工 scp。
- 所有调用点统一用 `bash /root/nfs-remount.sh ...`（`post_restore`、`nfs-config.sh`、`nfs-node-up.sh`），因此脚本不需要依赖可执行位；避免镜像复制后 mode 丢失导致 `exec` 失败。

### 8.5 baseline / manifest

Host：

```bash
python3 HorcruxSourceCode/generate_test_files.py shared \
  --num-large-files 0 \
  --seed 1
```

输出：

```text
HorcruxSourceCode/shared/          # 实际树
HorcruxSourceCode/shared.file      # rel path + size
HorcruxSourceCode/shared.dir
HorcruxSourceCode/shared.tmpdir
HorcruxSourceCode/empty_dirs.info
```

复制：

```bash
# 只复制 shared/ 的内容，不要把 shared/ 这一层带进去
cp -a HorcruxSourceCode/shared/. <image>/home/baseline/nfs/
```

manifest 放到 host `<NFS_INITIAL_DIR>/`（`shared.file/.dir/.tmpdir`、`empty_dirs.info`），供 fuzzer `InitialDir` 加载。
`large_dir.info` 不用于 NFS；`Persistence_dir=""`。

约束：

- baseline 只含普通文件/目录/空目录；不含 xattr/hardlink/symlink。
- 每轮由 **server 本地** `rm -rf /root/nfs-server/eifuzz_root`，再从 `/home/baseline/nfs/` rsync；`rm -rf` 会清掉 fuzz 产生的 xattr/hardlink/symlink。
- server 本地 rsync 直接写 export root，写完 `sync`；client 不写 baseline，只等 barrier 后 remount 读取。这样避免 client 1 的 NFS mount 健康状态影响 restore。
- `/home/baseline/nfs/` 必须存在于 server 镜像；四台 VM 共用同一镜像，client 也有副本，但 v1 restore 只使用 server 的副本。
- **目录布局**：`/home/baseline/nfs/` = baseline 根（`shared/` 内容直接铺平）；`/root/nfs-server/` = NFSv4 export root（`fsid=0`），其下 `eifuzz_root/` = 每轮工作树，restore 只 `rm -rf`/重建这一层；`/root/nfs-client/` = client 挂载点，挂载后 client cwd = `/root/nfs-client/eifuzz_root`。不要在 `/root/nfs-server` 根下直接放 baseline 内容，否则 restore 的 `rm -rf` 目标与 export root 混在一起。

---

## 9. Executor runtime

### 9.1 nfs_runtime

`src/executor/dfs_runtime.cc` 增加：

```cpp
static bool nfs_trace_enabled(bool is_client) { return true; } // client events; server empty header
static bool nfs_init_trace(bool is_client, const char *trace_root) {
    return init_nfs_trace(is_client, trace_root) != 0;
}
static void nfs_start_trace() { start_nfs_trace(); }
static void nfs_stop_trace() { stop_collect_nfs_trace(); }

static bool nfs_restore_initial(bool is_restarting, bool is_client,
                                bool is_reset_client);
static bool nfs_post_restore(bool is_client, const char *init_ip,
                             const char *setup_params, uint64_t index);
static bool nfs_needs_restore_barrier() { return true; }
static const char *nfs_client_cwd() { return "/root/nfs-client/eifuzz_root"; }
static const char *nfs_server_cwd() { return "/root"; }
static const char *nfs_metadata_root(bool is_client) {
    return is_client ? "/root/nfs-client/eifuzz_root"
                     : "/root/nfs-server/eifuzz_root";
}
```

- `init_nfs_trace(is_client=false)` 不 attach，只准备空头。
- `DfsRuntimeOps` 在 `needs_restore_barrier` 后新增 `bool (*post_restore)(bool is_client, const char *init_ip, const char *setup_params, uint64_t index);`；`nfs_runtime` 表填 `nfs_post_restore`，HMDFS/GlusterFS 填 `nullptr`。**参数必须显式传入**：`dfs_runtime.cc` 拿不到 executor.cc 的 `init_ip`/`dfs_setup_params`/`executor_index`，不要用 `extern` 把这三个全局变量泄露到 runtime 层。`nfs_restore_initial` 的 `is_reset_client` 参数保留签名但不再使用（server restorer 模式）。**`nfs_runtime` 的字段顺序必须与 `dfs_runtime.h` 完全一致**：`name, trace_enabled_for, init_trace, start_trace, stop_trace, restore_initial, needs_startup_barrier, needs_restore_barrier, post_restore, client_cwd, server_cwd, metadata_root, client_metadata_enabled, server_metadata_enabled, config_command, node_up_command, node_down_command`。
- `start_nfs_trace`/`stop_collect_nfs_trace` server 只写 header。
- `restore_initial`（**server 本地 rsync；client 只 barrier**）：
  - `is_restarting` → true（恢复轮不重复 restore）。
  - 所有角色先 `chdir("/root")`，确保没有 cwd 留在 NFS mount 内。
  - **server（`!is_client`）**：
    ```bash
    sync
    rm -rf /root/nfs-server/eifuzz_root
    mkdir -p /root/nfs-server/eifuzz_root
    timeout 60s rsync -a --numeric-ids --delete --one-file-system --checksum \
      /home/baseline/nfs/ /root/nfs-server/eifuzz_root/
    sync
    ```
    失败返回 false；barrier 统一失败。
  - **client**：直接返回 true，只等 barrier；不在客户端执行 rsync。
  - 实现位置：`nfs_restore_initial`/`nfs_post_restore` 都在 `dfs_runtime.cc`，用本地 `run_cmd()`（`popen` + 把输出转发到 stderr + `pclose`/`WEXITSTATUS`）执行；不要引用 `executor.cc` 里 `static` 的 `run_restore_cmd()`。
- **restore 后 client remount**：`DfsRuntimeOps::post_restore` 的唯一调用点是 `executor.cc` 的 `restore_initial_file_tree()`：在 `dfs_rt->needs_restore_barrier()` 为 true 时，先 `restore_start_barrier()`，再 `dfs_rt->restore_initial(...)`，再 `restore_finish_barrier(restore_ok)`；**`post_restore` 必须在 `restore_finish_barrier()` 返回之后、`restore_initial_file_tree()` 返回之前调用**。此时 server 的 `rm -rf` + rsync 已完成、finish barrier 已放行，而所有 client 还没进入 `tmpDirEstablished`/`chdir(client_cwd)`，是唯一安全的 remount 窗口。每个 client 执行 `timeout 30s bash /root/nfs-remount.sh <init_ip> <dfs_setup_params> <idx>`，由专用脚本做 `ensure_statd` + `umount -f` + `mkdir` + `mount`，清掉上一轮的 dentry/attribute cache。**必须复用 `dfs_setup_params`（`3 ''`），不要拆成 client_cnt/mount_opts 后丢掉空参数**，否则 `$3/$4` 会错位；命令里 `dfs_setup_params` **不能加引号**，必须让 shell 把它拆成 `3` + 空 `$3`。失败直接 `fail("nfs post restore failed")`，不能静默继续。server 的 `post_restore` 为 no-op（直接返回 true）。
- `post_restore` 在 **`is_restarting` 时不会执行**：`restore_initial_file_tree()` 在 `is_restarting` 为 true 时于入口 `return true`（`executor.cc:1449-1450`），这是有意的；restart 的 remount 由 `reconfigure_dfs()` 调 `/root/nfs-node-up.sh` 的 client 分支完成（见 §8.3），不要在两处重复 remount。
- 为什么 server 做 restorer：server 是唯一 export authority，本地 ext4 写入避免 NFS 往返，且不依赖 client 1 的 mount 健康；server executor 本来只跑空程序，restore 窗口正好利用。额外加一个 dedicated restorer VM 没有必要。
- `metadata_root` server `/root/nfs-server/eifuzz_root`：本版 `lfs_based=false`，server 不收集 fsMd；但路径对齐，未来可开 server CSAN。
- `server_cwd` 当前 executor 的 `reconfigure_dfs` 仍硬编码 `/root`；hook 暂不使用；NFS 保持 `/root`。
- `config_command`/`node_up_command`/`node_down_command`：第一版保持 nullptr，启动/restart 仍走 executor 现有 `/root/nfs-config.sh`、`/root/nfs-node-up.sh`；但必须修 §9.3 的错误传播。例外是 `post_restore`：它直接调用 `bash /root/nfs-remount.sh` 做每轮 remount，不依赖 `node_up_command`。

### 9.2 executor 适配清单

**executor 侧已改的文件是 3 个**（`dfs_runtime.h`、`dfs_runtime.cc`、`executor.cc`），外加 fuzzer 的 1 处 metadata delay 默认值；其余调用点是“确认无需改”。

| 位置 | 已实现改动 | 原因 |
|---|---|---|
| `src/executor/dfs_runtime.h` | `DfsRuntimeOps` 增加 `post_restore(is_client, init_ip, setup_params, index)` | 每轮 restore 后 remount；参数显式传入，避免 runtime 层访问 executor 全局 |
| `src/executor/dfs_runtime.cc` | 增加 `nfs_*` 函数、`nfs_runtime` 表、`runtime_ops[]` 注册 | NFS runtime hook |
| `src/executor/executor.cc` `receive_handshake()`（约 1780 行） | **NFS client 的启动 chdir 改为 `/root`**，不要 chdir `/root/nfs-client` | 见下方“父进程 cwd” |
| `src/executor/executor.cc` `restore_initial_file_tree()`（1448-1476） | barrier 之后调 `dfs_rt->post_restore(...)`；false → `fail` | 每轮 client remount |
| `src/executor/executor.cc` `check_glusterfs_cmd`（115、1527、1745） | 改名 `check_dfs_cmd`；`nfs` 也检查 `pclose`；`popen==NULL` 对 nfs 也 `fail` | NFS config/node-up 失败不再静默忽略 |
| `src/executor/executor.cc` `write_metadata()`（3749） | metadata root 存在性检查加上 `nfs` | 防止 remount 失败后静默产出空 fsMd |
| `src/executor/executor.cc` `init_trace`（724-731） | 无需改：`trace_root` 只对 glusterfs client 非空，NFS 传 nullptr | `nfs_init_trace` 不应依赖 cwd |
| `src/executor/executor.cc` `receive_execute`（1954-1978） | 无需改：`runtime_client_cwd` + `tmpDirEstablished` 已泛化 | NFS client cwd 固定，不再创建 `dfs-<pid>-<iter>` |
| `src/executor/executor.cc` `reconfigure_dfs`（约 1573 行） | **[已修 9280e9a]** NFS client 的 cwd 固定 `/root`，不进入 `/root/nfs-client`；命令拼接仍走 unquoted params | 与 `receive_handshake()` 同理：restart 时父进程/loop 进程不能 pin 住 mount，否则下一轮 `umount -f` EBUSY；`3 ''` 仍正确拆分 |
| `src/syz-fuzzer/fuzzer.go` `defaultMetadataDelayMs`（196-201） | 增加 `nfs` → `10000` | 否则落入 else 的 30s |

#### 9.2.1 为什么 NFS client 的 handshake cwd 必须是 `/root`

`receive_handshake()` **修改前**对 client 无条件执行：

```cpp
char cwdbuf[240] = "/root";
if (is_dfs_client)
  sprintf(cwdbuf, "/root/%s-client", dfs_name);   // NFS 变成 /root/nfs-client
if (chdir(cwdbuf)) fail(...);
```

随后 `main()` 调 `do_sandbox_none()`，后者在 `common_linux.h:4273` `fork()` 出 loop 子进程；**父进程留在 `wait_for_loop(pid)`（`common_linux.h:4274-4275`）直到整个 run 结束，它的 cwd 一直停在 handshake 的 `/root/nfs-client`**。`umount -f` 走 `do_umount()`，即使 `MNT_FORCE` 也只调用 `sb->s_op->umount_begin()`，之后仍然检查 `propagate_mount_busy()`（`fs/namespace.c:1630-1674`）；cwd 持有 mount 引用，`mnt_get_count()` 大于阈值，于是**每轮 remount 都会 EBUSY**。

因此 NFS client 必须在 handshake 时 chdir `/root`，把“进入 NFS 树”推迟到 `receive_execute()` 里 `chdir(client_cwd)`（2016 行）。loop 子进程在每轮 `restore_initial` 入口再次 `chdir("/root")`，所以 remount 时没有任何 executor 进程的 cwd 在 mount 内。

```cpp
// receive_handshake(), before chdir:
if (!strcmp(dfs_name, "nfs")) {
  // NFS client must not pin the mount with its cwd: the parent process
  // forked by do_sandbox_none() keeps this cwd for the whole run and
  // would make the per-round `umount -f` fail with EBUSY.
  snprintf(cwdbuf, sizeof(cwdbuf), "/root");
} else if (is_dfs_client) {
  snprintf(cwdbuf, sizeof(cwdbuf), "/root/%s-client", dfs_name);
}
```

`reconfigure_dfs()`（restart 路径）在 **9280e9a** 也做了同样的 `/root` 固定。只在 handshake 修一处不够：否则 restart 后 `reconfigure_dfs()` 会把 cwd 再切回 `/root/nfs-client`，下一轮 `nfs-remount.sh` 的 `umount -f` 仍会 EBUSY。

不要用 `umount -l` 绕过：lazy detach 会把旧 NFS superblock 留到进程退出，旧 clientid/sillyrename 状态仍在，且会掩盖真正的 cwd/fd 泄漏；D2 应该让 `umount -f` 干净成功。

#### 9.2.2 每轮时序（源码级）

1. fuzzer `Execute()` 每次把新的零值 `executeControl` 复制进共享内存（`ipc.go:2216-2224`），所以 `restoreStart`/`restoreState`/`tmpDirEstablished`/`executionsFinish` 每轮都会重置，barrier 不是一次性的。
2. 每个 executor 的 loop 进程进入 `receive_execute()`（`common.h:642`），先调 `restore_initial_file_tree()`（1935）。
3. `restore_start_barrier()`：所有节点到齐；**NFS `restore_initial` 一开始就 `chdir("/root")`**（所有角色），确保没有 loop 进程的 cwd 留在 mount 内。
4. server：`sync` → `rm -rf /root/nfs-server/eifuzz_root` → `mkdir` → `rsync` → `sync`；client：直接返回 true。
5. `restore_finish_barrier()`：server rsync 完成、所有 client 到达后才放行。
6. 每个 client 调 `nfs_post_restore()` → `bash /root/nfs-remount.sh <init_ip> <dfs_setup_params> <idx>` 完成 `ensure_statd` + `umount -f` + `mkdir` + `mount`；server no-op。
7. `runtime_client_cwd` 分支：`executor_index == server_num`（即 client 1，index 1）置 `tmpDirEstablished=1`，其余 client 等待；然后所有 client `chdir("/root/nfs-client/eifuzz_root")`（2016-2027）。
8. server `remote_cover_enable(usp_covers)`（2031-2039）后 fork 程序子进程；client 同样 fork。
9. 程序子进程退出后，**loop 进程**在 `common.h:845` 调 `reply_execute()`：`stop_trace` → `write_metadata`（此进程 cwd 仍是 client_cwd）→ server `remote_cover_disable` → `executionFinished=1`。因此 metadata 遍历时没有任何程序子进程还持有 mount 引用。
10. 下一轮 `receive_execute()` 的 `restore_initial` 再次 `chdir("/root")`，然后 remount。**不要在 `reply_execute` 里 remount**：那时 metadata 刚收集完，remount 会打断/丢失本轮 fsMd。

#### 9.2.3 其余调用点确认

- `executor.cc:724-730` `init_trace`：`trace_root` 只对 glusterfs client 非空；NFS 传 nullptr，`nfs_init_trace` 不依赖 cwd。
- `executor.cc:2354`/`:2228` `start/stop_trace`：已通过 runtime hooks 分派；NFS 只需 `dfs_rt` 注册。`stop_trace` 在 `write_metadata` 之前，metadata 遍历不会进 trace。
- `executor.cc:3730` `metadata_root`：已通过 runtime hook；NFS client `/root/nfs-client/eifuzz_root`，server `/root/nfs-server/eifuzz_root`。
- `executor.cc:3749`：已对 `glusterfs` 和 `nfs` 检查 metadata root；缺失直接 `fail`。
- `executor.cc:1504` node-up：NFS 走 unquoted params；`3 ''` 正确拆成 `3` + 空 `$3` + index（`''` 是空 `mount_opts` 占位，不是挂载选项）。`is_restarting` 时 `restore_initial_file_tree()` 直接返回，remount 只由这里触发。
- `executor.cc:1725` config：只有 `executor_index==0` 执行 NFS config；server 通过 SSH 配置所有 client。client executor 自己不跑 `nfs-config.sh`；config 失败由 executor 0 的 `check_dfs_cmd` 传播。
- `executor.cc:1972` `tmpDirEstablished`：`executor_index == server_num` 即 client 1 设置标志；NFS 1-3 正确。client 1 在设置前已经完成自己的 `post_restore`，所以其余 client 等到的是“mount 已刷新”的状态。
- `executor.cc:980` `in_kernel`：NFS 由 manager 配置 `KernelSrv=true`/`KernelClient=true`，server/client 都返回 1；保持。
- `executor.cc:739` `in_userspace`：NFS 为 0；保持。
- `executor.cc:831-840`/`:2033`/`:2246` server feedback：`!is_dfs_client && in_kernel(SERVER)` 时开 100 个 remote kcov fd（`kCoverFd + kMaxThreads + i`），`remote_cover_enable` 用 handle `0x30+i`；NFS 无需额外代码，只要 `EnableSrvFb=true` 且 kernel 有 nfsd `kcov_remote_start/stop` hook（已实测 B 的 `0x31/0x37`）。


### 9.3 错误传播

已实现（原问题是 `check_glusterfs_cmd` 只对 glusterfs 失败 `failmsg`；NFS 的 config/node-up 失败会被静默忽略）：

- 已重命名 `check_glusterfs_cmd` → `check_dfs_cmd`，对 `glusterfs` 和 `nfs` 都检查 `pclose` 非 0。
- `popen` 返回 NULL：NFS 也 `fail`，不只 glusterfs。
- `restore_initial` 失败：已有 barrier/fail；保留。
- `write_metadata` root 缺失：NFS 也 `fail`。

### 9.4 timing

建议 NFS：

| 项 | NFS v1 |
|---|---|
| metadata_delay_ms | **10000（冻结）**；`write_metadata()` 只等所有 client `executionsFinish`；no failure + 默认 mount 下正常 write/close/attr 已在 `clt_finish` 前稳定，只剩 sillydelete async REMOVE。原版是 0s；10s 只是多等、不会更容易不一致，代价是吞吐；见 §20 |
| metadata_wait_grace_ms | 0 |
| restore_start_barrier_ms | 30000 |
| restore_finish_barrier_ms | 90000 |
| restore_cleanup_timeout_ms | 30000 |
| rsync_timeout_ms | 60000 |
| node_up_timeout_ms | 30000（normal 每轮 remount；不算 failure） |
| node_down_timeout_ms | 15000（failure 预留；normal 不用） |
| startup/config timeout | 由脚本内 `timeout` 控制；executor 外层建议 60s |

原版 `Monarch-master-bak` **没有** `MetadataDelayMs`/`metadata_delay_ms`：`reply_execute()` 里 `clt_finish()` 之后直接 `write_metadata()`，`write_metadata()` 等所有 client `executionsFinish` 后立刻遍历。当前 repo 的 `defaultMetadataDelayMs` 是后来加的补丁（glusterfs 10s、else 30s），NFS 若不做特殊处理会掉进 30s 分支。因此 NFS v1 显式设置 `defaultMetadataDelayMs("nfs")=10000`（用户选择）。10s 功能上没问题：delay 在所有 client 结束后才开始，等更久只会让 async sillydelete 更有机会完成，不会让一致状态变差；唯一代价是每轮多等。原版 0s 仍可作为对照，但不作为 v1 默认。依据见 §20。

---

## 10. CSAN / feedback / triage

### 10.1 CSAN

- `enable_csan=true`：每个 client 在程序结束后收集 fsMd；server `lfs_based=false` 不收集。
- `ConcFSCheck` 对 `fsMds[ServNum:]` 做相邻 client 比较；NFS 3 clients → 2 组比较。
- **metadata 遍历阶段也要跳 `.nfs`**：`write_dir_info()` 在 `file_stat`/递归前调用 `is_nfs_silly_name()`，只匹配 NFS + `.nfs` + 24 hex。async sillydelete REMOVE 可能在 readdir 与 stat 之间删除 `.nfs` 文件，不跳过会直接 `fail()`；CSAN 入口的比较过滤不能替代 metadata 遍历。
- 字段：
  - 全 `S_IFMT`、mode 权限、regular size、symlink target、`user.*` xattr：strict。
  - **mtime：strict**（close/writeback 在 `clt_finish` 前完成；默认 cto + 10s settle）。详见 §20。
  - **nlink：先过滤 `.nfs` sillyrename 残留，再 strict + metadata_delay=10s**。过滤发生在 file count/missing 之前；只有非 `.nfs` 路径仍有差异时才考虑 B-class 或进一步延长。不要无条件 B-class。
  - `system.nfs4_acl`/`security.selinux`：过滤。
- `file_xattr` 依赖 `listxattr`/`llistxattr`/`lgetxattr`（`getmetadata.h:87/99/108`）。**已实测（2026-11-27）**：NFSv4.2 `listxattr` 返回 `system.nfs4_acl user.eifuzz3`，`getxattr` 值正确，metadata 可用；`getmetadata.h` 的 `should_filter` 已补 `system.nfs4_acl`/`security.selinux`（`getmetadata.h:60-61`），CSAN 不会拿 NFS ACL 做客户端比较。注意：server 未宣称 `FATTR4_WORD2_XATTR_SUPPORT` 时，`nfs4_listxattr_nfs4_user()` 返回 **0**，不是 `EOPNOTSUPP`（`fs/nfs/nfs4proc.c:7854-7855`）；`file_xattr` 会静默记录空 xattr，CSAN 的 xattr 比较变成空集对空集，不会误报但会漏检。`getxattr`/`setxattr` 在这种情况下返回 `-EOPNOTSUPP`（`nfs4proc.c:7786/7823`），fuzzer 也无法制造 xattr 差异。
- `SymlinkPath` 由 `write_stat` 的 `readlink` 得到；NFS `readlink` 正常。
- `testdirIno` 对 NFS 是 **DAG 根 seed 的输入**：`BuildVertices` 把 `TestDirIno` 映射成 `"."`，否则根层 lookup 的父 inode 无法反查；它同时也是 symsc 的 `-n` 参数。executor 应返回测试根 cwd 的 `st_ino`；若为 0，D2 会看到首层路径退回完整 syscall path。见 §5.3。

### 10.2 server feedback

- `EnableSrvFb=true`：server executor 空程序；`collect_srv_cover` 用 server kernel coverage。
- 机制：`remote_cover_enable`（`executor_linux.h:431`）开 100 个 kcov remote handle `0x30+i`；server executor 在 clients 执行期间收集 nfsd/sunrpc 内核代码，`remote_cover_disable` 后由 `collect_srv_cover` 写出。
- **为什么不能只用普通 KCOV**：`KCOV_ENABLE` 只对调用 ioctl 的 `current` task 生效（`kernel/kcov.c:598-621` 把 kcov 挂到 `current->kcov`）；nfsd 是独立内核线程，server executor 在用户态 enable 覆盖不到它。`KCOV_REMOTE_ENABLE` 只注册 handle→kcov buffer 的映射；nfsd 线程还必须在 RPC 分发点调用 `kcov_remote_start(0x30+i)`，由它把 `t->kcov` 指向 buffer（`kernel/kcov.c:821-902`），`kcov_remote_stop()` 后再收回。没有这组 start/stop，nfsd 的 instrumented 代码执行了也不会写 PC。remote 指“remote execution context”，不是网络远端。
- **可采集性有原版证据**：`bugs/nfs-wild-memory-access-36dc22772d6fac6e93b39f16332ddf4f5a40bd38/log0` 的 server executor 0 在 `remote server cover enable` 后出现 `cov->size=262143`、`signal number: 1988`（第二个 buffer 16），说明该 NFS kernel image 已带 remote kcov hook；我们复用同一 image/executor 路径，D2 只做回归确认，不是从零实现。
- **本 VM 实测（2026-11-27，`5.15.0+`）**：`nfsd()` 主循环确实有 hook；start 在 `svc_recv` 前、stop 在 `svc_process` 后；一次文件操作 start/stop 各 13 次；start 返回点在 `nfsd+0x2ef`、stop 返回点在 `nfsd+0x340`；handle 从 nfsd 线程索引全局计数 `+0x30` 得到（首线程 `0x30`，与 executor 的 `0x30+i` 一致）。**端到端采集已用 `/tmp/kcov_test 30` 确认：`KCOV_REMOTE_ENABLE(common_handle=0x30)` 读到 `count=262143`（256K buffer 满），与原版 bug 日志 `cov->size=262143` 一致。** 当前 image 不需要补 kernel patch。
- **B（新编 5.15.0，带 nfsd patch）复验**：kprobe 看到 nfsd 线程 `handle=0x31/0x37`；`/tmp/kcov_test 31` 与 `37` 均返回 `count=262143`；其余 handle 为 0 只是因为对应 nfsd 线程未处理本次 RPC，正常。executor 注册全部 100 个 handle，因此 server feedback 能覆盖活跃线程。
- 注意：仓库里的 `linux-5.15.184` 是 stock/reference tree（用于 BTF/vmlinux.h），不是 NFS server kernel 源码；实际 `kernel-5.15-nfs` 源码在 Linux host（`src/dfs-config/nfs/readme.md` / `machineInfo` 的 `/home/tlyu/.../kernel-5.15-nfs/`），应在 VM 上 `grep -rn kcov_remote_start fs/nfsd net/sunrpc` 确认 hook。原版 bug log 已证明运行镜像有非零 server coverage；若换 image，server coverage 可能为 0。
- server executor `trace_enabled_for=true`，但只写空 trace header；不 attach nfs_trace。
- `write_metadata` server `lfs_based=false` → `stat_cnt=-1`；parser 正常。
- 若 server coverage 始终为 0：先确认是否同一 `kernel-5.15-nfs-bzImage`、`remote_cover_enable`/`remote_cover_disable` 日志、`in_kernel(SERVER)=1`、以及 handle `0x30+i` 是否与镜像匹配；不要把 nfsd 的 VFS 事件当 client 事件。
- Horcrux 侧的 measurement-only 采集（不复用 executor 的完整控制流、不改 nfsd）见 `docs/horcrux-feedback-measurement.md`：NFS 直接用同一批 `0x30..0x93` handle，每轮读 `srv_new/srv_total`，不按 client 归属。

**确认当前 kernel（不是原版 image）是否带 NFS remote hook**：

```bash
# 1) 源码树（编译当前 kernel 的那棵）
grep -rn "kcov_remote_start" fs/nfsd net/sunrpc

# 2) 运行中的 server VM：kprobe kcov_remote_start
mount -t tracefs nodev /sys/kernel/tracing 2>/dev/null || true
cd /sys/kernel/tracing
echo > kprobe_events
echo 'p:kcov_probe kcov_remote_start handle=$arg1' > kprobe_events  # 失败则用 %di
echo 1 > events/kprobes/kcov_probe/enable
echo 'stacktrace' > events/kprobes/kcov_probe/trigger
echo 1 > tracing_on
# 从 client 触发 NFS 操作（touch/cat/rm）
cat trace | tail -50
```

命中且 handle 在 `0x30..0x93`、stack 含 `nfsd`/`svc` 才算通过；完全不命中就是缺 hook。`kcov_remote_start` 即使没注册 handle 也会被调用，所以 kprobe 命中只证明 hook 存在；handle 值用于确认和 executor 的 `0x30+i` 匹配。确认缺失时，优先换回原版有 hook 的 `kernel-5.15-nfs-bzImage`，或从原版 `kernel-5.15-nfs` 源码树 diff/移植 hook；不要在 D2 才发现 `EnableSrvFb=true` 是空跑。

### 10.3 DAG feedback

- `proc.go` 的 DAG feedback gate 用新增 `Feature.DagFeedback`；HMDFS/GlusterFS/NFS 都 true，不能只用 `V1Planner`（HMDFS 会是 false，丢失原 DAG feedback）。
- `BuildVertices` 使用 NFS profile；`ExtractPairsFor` 使用 V1 表。
- `ComputeFeedback`、`feedbackDagPairs`、`directDagTriage` 与 GlusterFS 相同。
- DAG 只消费 client events（`infos[ServNum:]`）；server 为空。
- `MaxDagCorpus`/`saturatedCalls`/`minimize` 不改。

### 10.4 symsc

- `ConcFSCheck` 总会尝试 symsc（只要 `SerializeForSymc3` 非空），即使 `enable_c2san=false`。
- `monarch_emul.py` 已支持 `-t nfs`；`fault_model.nfs` 只处理节点/网络可用性，normal 模式应返回 true。
- **已核对原版 `monarch-master-bak/src/checker/symsc/checker.py`**：它本身是 FS 无关的，NFS 自动走 generic strict；link 由 `nlink`/inode 计数检查，xattr 由 `check_meta`/`getxattr`/`listxattr` 检查，symlink 由 `check_symlink` 检查。当前 repo 只加了 `is_hmdfs`/`is_glusterfs` 例外，NFS 仍走 strict generic；**不需要 `is_nfs`**，D2 只做回归确认。
- 不要为了 C2SAN off 而跳过 CSAN。

---

## 11. 构建

### 11.1 vmlinux.h

- NFS 与 GlusterFS 使用同一个 5.15 kernel，直接复用 `src/tools/glusterfs/vmlinux.h`，**不新增 `src/tools/nfs/vmlinux.h`**。
- `nfs_trace.bpf.c` 只使用 VFS 结构（inode/dentry/file/kiocb/iattr/path/super_block），不需要 NFS 私有结构；GlusterFS 的 vmlinux.h 已包含这些类型。
- 只有确认两个 `bzImage` 不是同一构建/config 时，才从 NFS VM 重新生成：

```bash
bpftool btf dump file /sys/kernel/btf/vmlinux format c > src/tools/glusterfs/vmlinux.h
```

- CO-RE 会在 load 时按目标 BTF 重定位字段偏移；如果目标内核缺少某个字段，`nfs_trace_bpf__load` 会直接失败，不会静默读错。Phase 1 的 attach smoke 会暴露这一点。

### 11.2 Makefile

已实现（`src/Makefile`）：

```make
NFS_BPF_SRC   = executor/nfs_trace.bpf.c
NFS_BPF_OBJ   = executor/nfs_trace.bpf.o
NFS_BPF_SKEL  = executor/nfs_trace.skel.h
NFS_TRACE_SRC = executor/nfs_trace.cc
NFS_TRACE_TEST_SRC = executor/nfs_trace_test.cc
NFS_VMLINUX_H = $(GLUSTERFS_VMLINUX_H)      # tools/glusterfs/vmlinux.h
NFS_BPF_INC   = -Itools/glusterfs
```

- `executor` 目标：
  - `$(MAKE) $(HMDFS_BPF_SKEL) $(GLUSTERFS_BPF_SKEL) $(NFS_BPF_SKEL)`
  - 链接 `$(HMDFS_TRACE_SRC) $(GLUSTERFS_TRACE_SRC) $(NFS_TRACE_SRC) $(DFS_RUNTIME_SRC)`。
- `nfs-trace-test` 可选，类似 `glusterfs-trace-test`；包含 `nfs_trace.cc`，是交互式 smoke harness（`--all`/`--raw` 关闭 comm 过滤），没有子命令或自动断言。
- clean 增加 `nfs_trace.bpf.o`、`nfs_trace.skel.h`、`nfs-trace-test`。

### 11.3 Go 构建 / 测试

- 已在 Windows 上做 `GOOS=linux GOARCH=amd64 go build`；`go test -c ./prog` 编译通过；`go test ./pkg/nfsconfig` 实跑通过。`go vet`/完整 `go test` 受仓库既有 `vm/gce` 测试编译错误阻塞，与本改动无关。
- 已新增测试：
  - `nfsconfig` 校验。
  - `nfsProfile` 注册/能力位。
- 待补测试：
  - `BuildVertices` 合成 NFS 事件：mkdir/create/lookup/rename/link/symlink/readlink/xattr。
  - `parseHmdfsTraceEvents` 108B wire NFS 事件（FuncID 16–20）。
  - CSAN NFS strict/user xattr 的单元级覆盖。
- **不新增 callFuncClass flags-aware**；现有 `open(O_CREAT)` flags-ambiguous open 门控测试保留。
- HMDFS/GlusterFS 回归必须通过；能力位默认值不能改变它们的现有行为。

### 11.4 executor 构建

- `make executor` 在 Linux VM/host 上；BPF skeleton 从 `tools/glusterfs/vmlinux.h` 构建。
- 运行前确认：
  - `/sys/kernel/btf/vmlinux` 存在。
  - tracefs 可挂载（kprobe_events）。
  - NFS kernel 模块/内建（`CONFIG_NFS_FS=y`）。
  - `bpf`/`perf_event` 权限（root）。
- executor 启动日志应出现 `nfs_trace: ... probes attached`（客户端）和 `nfs_trace: server empty header`（服务端）。

---

## 12. 实施阶段

### Phase 0：能力位/Profile/文档（无 NFS tracer）

- [x] **Kernel gate（已实测通过，2026-11-27）**：当前 `5.15.0+` 内核在 `nfsd()` 主循环带 remote kcov hook；start 在 `svc_recv` 前、stop 在 `svc_process` 后；start/stop 各 13 次；start 返回点 `nfsd+0x2ef`、stop 返回点 `nfsd+0x340`；handle=nfsd 线程索引全局计数 +0x30（首线程 0x30）。`kcov_test 30` 端到端读到 `count=262143`，与原版日志一致。**B（新编 5.15.0 + nfsd patch）也实测 `handle=0x31/0x37 count=262143`**。无需补 kernel patch；D2 仍回归 `server coverage > 0`。
- [x] 新增 `FeatureProfile.V1Planner/DagFeedback/CoverageBoard`、`EventProfile.PathFromTracer/ExtendedFuncs/SizeFromTracer`。
- [x] **冻结兼容性赋值**：HMDFS `{PathFromTracer:false, ExtendedFuncs:false, SizeFromTracer:true, V1Planner:false, DagFeedback:true, CoverageBoard:true}`；GlusterFS `{true,true,false,true,true,true}`；NFS `{false,true,false,true,true,true}`。这些是 §5.2 表的实现值，写错会改变 HMDFS/GlusterFS 的 offset Size、path 或 DAG/coverage 行为。
- [x] 把 `glusterfs` 硬编码替换为能力位；HMDFS/GlusterFS 行为不变。
- [x] **不修改** `callFuncClass/callFuncClasses`；现有 flags-ambiguous open 门控（`TestCoverageFoundTemporalGate` 等）保留。未新增专门锁测试，留给 D2/后续回归。
- [x] `nfsProfile` 注册；`dfsProfiles` 加 nfs。
- [x] `NewFileTreeForConfig`/`NamespacePrefix` 支持 nfs。
- [x] `defaultMetadataDelayMs` 加 nfs **10000（冻结）**；`fuzzer_test.go` 的 `{"nfs", 30000}` 已改成 10000。
- [x] `nfsconfig` 校验 + 测试。
- [x] 文档冻结本计划的 CREATE/OPEN、CSAN、timing 决策。

验收：`go test ./prog ./pkg/mgrconfig ./pkg/ipc` 通过；HMDFS/GlusterFS 事件/pair 不变。

### Phase 1：NFS tracer standalone

- [x] `src/executor/nfs_trace.h/.bpf.c/.cc`。
- [x] 复用 `tools/glusterfs/vmlinux.h`（同一 5.15 kernel），不新增 NFS 专用头。
- [x] Makefile skeleton/test 目标。
- [x] probe 表：**22 个 entry + 21 个 return**（`nfs_fsync_dir` entry-only）；filter magic/comm；xattr handler；atomic_open/created；EOPENSTALE。
- [x] 按 §4.3.3 的 5.15 `mnt_userns` 偏移实现 `nfs_mkdir`/`nfs_symlink`/`nfs_rename`，不要照抄 HMDFS 的 PARM1/PARM2 假设。
- [x] `nfs-trace-test` harness 已写（`--all` 可关闭 comm 过滤）；正常路径字段矩阵已在 VM 跑完（见 §13.2.1）。
- [x] 108B wire 输出/header/TSC 转换；server 空头。
- [x] 单 VM tracefs smoke：skeleton attach、事件、xattr、fsync_dir、lookup、link/symlink。
- [x] 观察到的只有 NFS client 事件，没有 ext4/proc/nfsd 噪声；`dmesg` 的 fsync_dir lockdep warning 已通过 entry-only 消除。

验收：events > 0；FuncID 0–14 和 16–20 可观测（15 不发出）；`nfs_fsync_dir` 可触发；xattr user.* 事件；无噪声；无 verifier 失败。

### Phase 2：IPC/DAG/profile

- [x] NFS 走 `parseHmdfsTraceEvents`；注释已更新（NFS 也用 108-byte wire）。
- [x] `BuildVertices` 能力位；NFS lookup via `lookupPathFor`（root seed + link/rename 多路径归属）；link/symlink call paths；**offset size 用 FileTree baseline（`SizeFromTracer=false`），event.Size 只做诊断**；server skip。
- [ ] `FuncID 16–20` 路径的独立合成测试（当前只有 profile/能力位测试）。
- [ ] `bucketizeRet` 语义单测：read/write/xattr-get 的 0 和正数→Success；namespace/getattr/setattr 的 0→Success；负 errno→Failure；不改函数行为（现有行为未改，未新增 NFS 专用测试）。
- [x] **不修改** `callFuncClasses`；NFS `open(O_CREAT)` 的 CREATE 事件继续走现有 `cellInModel`/`shapeDrainedLocked` 门控。
- [x] `nfsProfile` DCT/coverage/planner；`V1Planner` 开启。
- [x] `coverage_board`/`directed_plan`/`distributed_choice`/`generation`/`mutation`/`seed_derivation` 去硬编码。
- [x] NFS `plannableFreshSameFormsFor`：保留 freshSame 冲突对，不按 cell 白名单收窄；expected-cell 诊断留 D2。
- [x] `ConcFSCheck`：NFS `.nfs` sillyrename 过滤（file count/missing 之前）+ full `S_IFMT`/symlink target/`user.*` 双向 xattr + strict mtime/nlink；`WeakNlink=false`、`DiagnosticMtime=false`。
- [ ] 合成测试：NFS event → vertex → pair → DCT；link/symlink/readlink/xattr；`.nfs` 过滤。

验收：`BuildVertices` 对 NFS 合成事件产生正确 Path/OldPath/PathRel/RetBucket；GlusterFS/HMDFS 回归通过。

### Phase 3：Executor runtime / image / scripts / config

- [x] `nfs_runtime` + `dfs_runtime` 注册。
- [x] **NFS client handshake cwd 改为 `/root`**（`receive_handshake`），否则父进程 cwd pin 住 mount，每轮 `umount -f` EBUSY；见 §9.2.1。
- [x] `restore_initial_file_tree()` 在 `restore_finish_barrier()` 后调用 `post_restore`；`nfs_restore_initial` barrier 前 `chdir("/root")`；server 本地 rsync；见 §9.2.2。
- [x] cwd/metadata/restore hooks；server empty trace；`check_dfs_cmd` 错误传播；`write_metadata` 对 NFS metadata root 存在性检查。
- [ ] 验证默认镜像已有 `rsync`/`sshpass`、`/root/nfs-server`、`/root/nfs-client`、`/etc/exports`、`/home/baseline/nfs/`；缺则一次性手工补，不重建。**脚本不需要烘进镜像：manager 每次启动 VM 会自动 scp `src/dfs-config/nfs/*.sh` 到 `/root`。**
- [x] `nfs-config.sh`/`nfs-node-up.sh` 幂等启动、失败退出、**server 和每个 client 都 `ensure_statd`**；`nfs-remount.sh` 负责每轮 client remount。
- [ ] baseline/manifest 复制（默认镜像没有时，一次性放进 server 的 `/home/baseline/nfs/`）。
- [x] `nfs-1-3-normal.cfg`（路径由实际 D2 配置替换）。
- [x] `nfsconfig`/`mgrconfig` 接入；`NewProc` loader/generation/mutation/DAG gate。
- [x] `make executor` 和 `make nfs-trace-test` 在 Ubuntu 上构建成功；`syz-executor` 在 `c090f87`（fsync_dir entry-only）之后重新构建，内嵌 22 kprobes + 21 kretprobes skeleton；`nfs-trace-test` 已在 VM 运行。

验收：executor 启动到 client cwd `/root/nfs-client/eifuzz_root`；config 脚本成功；4 VM 全部挂载；server nfsd 稳定；无 node-up panic。

### Phase 4：4-VM D2 smoke

- [ ] 1 server + 3 clients 启动；`nfs-config.sh` 挂载全部 client。
- [ ] 首轮 restore；server 本地 rsync 到 `/root/nfs-server/eifuzz_root`；3 clients 在 barrier 后 remount。
- [ ] 短跑 10–20 分钟；观察 trace/DAG/coverage/directed。
- [ ] CSAN：fsMds 非空、xattr/symlink 比较、symsc NFS；确认 `.nfs` 已过滤且日志有跳过计数。
- [ ] server feedback coverage > 0。
- [ ] 每轮 remount 后无 stale；rsync/rm 成功。
- [ ] 指标：`events>0`、`matchFail` 低、`vertices>0`、`hbPairs/ccPairs>0`、`obs/model/plan` 增长、`dcPlans/dcHits>0`、`cfgErr` 不增长。

### Phase 5：D3 短/中跑、D4 长跑与回归

- [ ] D3 诊断 noPlan/dcMiss；按 §13 分类。
- [ ] 调整 ring/去重/CSAN 误报。
- [ ] 长跑；DAG feedback on/off 对照。
- [ ] HMDFS/GlusterFS 回归。
- [ ] 文档/配置定稿。

---

## 13. 测试计划

### 13.1 单元测试

已实现：
- `nfsconfig`：合法/非法 params、servNum、fuzzingVMs。
- `dfs_profile`：nfsProfile 能力位；profile 注册。

待补：
- `BuildVertices`：
  - 108B wire NFS 事件；FuncID 0–14 和 16–20（15 不发出）。
  - `FuncCreate` created/not created；`FuncFileOpen`。
  - `FuncLookup` parent/child/negative；rename 双路径。
  - `FuncLink/Symlink/Readlink` call paths。
  - `FuncGetxattr/Setxattr` path。
  - fsMd inode→path；空 prefix；root parent。
  - server event skip。
- 现有 `callFuncClasses` 不变：`creat -> {Create, FileOpen}`；`open` 仍按 isDir 返回 FileOpen/DirOpen。新增测试锁住 `open(O_CREAT)` 的 CREATE 事件只 discovered、不 found。
- `parseHmdfsTraceEvents`：108B wire NFS FuncID 0–14 和 16–20；`sizeof(nfs_event)==112` 编译期断言的是 C/ring 结构；手写 buffer 覆盖 Timestamp/FuncID/Ret/Ino/Off/Size/EntryIno/Mode/EntryTs 的字节偏移；count=0 header。
- `ConcFSCheck`：NFS strict type/mode/size/symlink/user xattr；`system.nfs4_acl` 过滤。
- `ConcFSCheck` `.nfs` 过滤：只在 NFS、只匹配 basename `^\.nfs[0-9a-f]{24}$`；删除发生在 file count/missing 之前；检查 `.nfs-not-silly`、`.nfs123`、普通 `a.nfs` 不被删；过滤后 symsc 不包含 `.nfs`。
- `initTreeSubset`：空前缀 NFS。
- `NewFileTreeForConfig`：NFS prefix empty。

### 13.2 单 VM standalone / tracefs smoke

不假设 NFS 已挂载、不假设 `/root/nfs-client` 或 `eifuzz_root` 存在；使用临时目录和本机 loopback：

```bash
# server (inside VM)
mkdir -p /srv/nfs-test
chmod 777 /srv/nfs-test
# export: /srv/nfs-test *(rw,sync,no_subtree_check,no_root_squash,insecure)
# 注意 NFSv4 pseudo-root：如果要挂 /srv/nfs-test，给它 fsid=0；否则用已有 /root/nfs-server
exportfs -ra
systemctl is-active nfs-kernel-server || systemctl start nfs-kernel-server
```

客户端：

```bash
MNT=$(mktemp -d /tmp/nfs-mnt.XXXXXX)
mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.1:/ "$MNT"   # 按实际 export/pseudo-root
```

> tracefs 参数配方（已实测）：5.15 普通 kprobe 不支持 `$argN`；x86_64 PARM1–6 = `%di %si %dx %cx %r8 %r9`。`string` 只能接内存地址，写 `+0(%cx):string`/`+0(%r8):string`，不能写 `%cx:string`。返回探针写 `r:<event> <func> ret=$retval`。先 `echo '-:kprobes/<event>'` 删旧 event，否则报 `exact same probe event`。`trace` 是快照，`trace_pipe` 是消费流。生产 executor 用 skeleton 自动 attach，不用这套手工命令。

probe 注册/触发按已验证命令执行。以下清单已于 2026-11-27 覆盖正常路径（详见 §13.2.1）；仍需构造 `-EOPENSTALE`、lookup alias/ERR_PTR、mkdir 目录 alias、`-ECHILD`：

- `nfs_fsync_dir`：目录 fd + fsync（C 小程序 / Perl syscall）。
- `listxattr` / `llistxattr`：Perl syscall 194/195 或 `getfattr -d`。
- `nfs_lookup` root 第一层、negative、fresh parent。
- `mkdir` / `symlink` / `rename`：**已覆盖（2026-11-27）**，事件 `Ino`、`EntryIno`、`i_mode` 与 `stat` 的 inode 对应，`mnt_userns` 参数偏移正确。
- `open(O_CREAT)` 新/旧文件、`creat` 新/旧文件；记录 CREATE/FILE_OPEN。
- `link/symlink/readlink`；`getxattr/setxattr`。
- `stat`/`truncate`/`chmod`；`getdents64`。
- `nfs4_file_open -EOPENSTALE` 是否出现（可用 cold cache / drop_caches 尝试）。

验收：

```text
skeleton attach 成功（22 entry + 21 return probe，fsync_dir entry-only）
trace 有预期事件
无 ext4/proc/nfsd 事件
xattr get/set/list 成功
fsync_dir 命中
FuncID 0–14 和 16–20 至少各出现一次（15 是 HMDFS WRITEPAGE_CB，NFS 不发出）
```

#### 13.2.1 字段级验收（正常路径已通过 2026-11-27；边界仍需合成测试）

新增 `nfs-trace-test`（参考 `glusterfs-trace-test`）：交互式 smoke harness，`--all`/`--raw` 都只是关闭 comm 过滤并打印解析后的字段；**没有 `--self-test`，也不 dump 原始 108B wire 字节**。字段比对由操作者在另一个 shell 执行 syscall，再用 `stat` 取父/目标/新 inode 与 mode 后逐字段核对：

> **早期 raw kprobe 预验证（2026-11-27，B/5.15.0；已被下方 `--all` 结果覆盖）**：
> - `nfs_fsync_dir` / `nfs_file_fsync` 均实际命中；
> - `nfs_getattr` 的 `Ino/i_mode` 与 `stat` 一致（如 20062 / 0x81a4）；
> - `nfs4_file_open` 的 `ino/flags/f_mode` 读取正确（只读 open flags=0x8000，无 O_CREAT/O_TRUNC）；
> - `nfs_atomic_open` 的 `open_flags=0x8241`（O_CREAT|O_TRUNC|O_WRONLY|O_LARGEFILE）；entry `f_mode=0x2`，`FMODE_CREATED/OPENED` 尚未置位，必须 return 读；
> - `nfs_setattr` 的 `ia_valid=0xa068`，`ATTR_OPEN` 置位、`ia_size=0`；
> - `nfs_rename` 的 `old_ino/old_mode`（20058/0x41ed）、`nfs_link` 的 source ino、`nfs_get_link` 的 symlink ino/mode（20059/0xa1ff）均与 `stat` 一致；
> - `nfs_mkdir`/`nfs_symlink` 的 parent ino 正确；child `EntryIno` 已由下方 `--all` 结果验证；
> - **`nfs_lookup` 实测 `ret=0x0` 但 positive**：NFS 对已实例化 positive dentry 返回 NULL；raw kretprobe 用 `$retval` 读 child ino 会得到 NULL deref 垃圾。tracer 在 entry 保存 dentry 指针，return 时用 entry/alias `d_inode`，不能只看 `ret`。

> **源码分析（以 `linux-5.15.184` 为参考；B 的 5.15.0 函数结构相同，路径/行号可能略有差异）**：
> - `nfs_lookup`（`fs/nfs/dir.c:1763-1829`）：`nfs_is_exclusive_create()` 或 `LOOKUP_RENAME_TARGET` 在 `:1783-1784` 直接返回 NULL；正常路径在 `:1814` 调 `d_splice_alias(inode,dentry)`，`:1815-1819` 的 `res` 为 alias 时用它、否则 entry dentry 已被实例化；返回 NULL 既可能是 negative（`inode=NULL`）也可能是 positive 无 alias。因此 **entry 保存 dentry 指针 + return 读 entry/alias `d_inode`** 是源码级正确做法，不依赖 `ret` 非空。
> - `FMODE_CREATED/OPENED`：`nfs_atomic_open` 在 `fs/nfs/dir.c:1945-1946` 收到 `created` 后置 `FMODE_CREATED`，随后 `:1971` 调 `nfs_finish_open`；`nfs_finish_open` 的 `finish_open` → `do_dentry_open` 在 `fs/open.c:825-830` **先调用 open 回调、再置 `FMODE_OPENED`**。所以 `nfs_atomic_open` return 时两位都稳定；`nfs4_file_open`（`fs/nfs/nfs4file.c:28`）entry 时 `FMODE_OPENED` 尚未置位，符合实测 `f_mode=0x801d`。
> - **`nfs_atomic_open` 的成功返回不保证真的 open 了文件**：`:1935` 的 `finish_no_open(file,dentry)` 和 `:2010` 的 `no_open` 路径都返回 0，但不走 `do_dentry_open`，`FMODE_OPENED` 保持 0、`file->f_inode` 也不可靠。因此 tracer 必须以 **`ret==0 && (f_mode & FMODE_OPENED)`** 作为发事件条件；仅有 `ret==0` 会把 VFS 准备重试的 non-O_CREAT negative open 误记成一次 FILE_OPEN。
> - **`nfs_setattr` 的 `ATTR_OPEN` 来源已闭合**：`fs/namei.c:3594-3605` 对 existing + `O_TRUNC` 置 `do_truncate=true`，`:3611-3612` 在 `vfs_open` 之后调用 `handle_truncate()`，后者 `:3265-3267` 用 `ATTR_MTIME|ATTR_CTIME|ATTR_OPEN` 调 `do_truncate` → `nfs_setattr`。NFS 自己已在 `nfs_atomic_open`/`nfs4_file_open` 里处理 O_TRUNC，这次 VFS 调用是重复的；entry 见 `ATTR_OPEN` 直接丢弃不会漏掉真实用户 `truncate`/`chmod`。
> - `nfs4_file_open`：`filp->f_flags` 在 `:34` 读取；`:59` 只清 `O_CREAT|O_EXCL`，不清 `O_TRUNC`；`:70` 用 `O_TRUNC` 设置 `ATTR_OPEN|ATTR_SIZE`。`do_dentry_open` 在 open 回调返回后才清 `O_CREAT|O_EXCL|O_NOCTTY|O_TRUNC`（`fs/open.c:839`），所以 **entry 读 `f_flags` 是唯一安全时机**。
> - `nfs_mkdir`/`nfs_symlink`：`nfs_mkdir`（`fs/nfs/dir.c:2185-2207`）由 `nfs4_do_create` → `nfs_instantiate`（`fs/nfs/nfs4proc.c:4979-4995`）→ `nfs_add_or_obtain` → `d_splice_alias` 实例化 entry；`nfs_symlink`（`fs/nfs/dir.c:2331-2387`）成功后在 `:2374` 直接使用 `d_inode(dentry)`，说明 symlink 的 entry dentry 必然已 positive（非目录不会走 alias 分支）。`nfs_symlink` 的 `attr.ia_mode=S_IFLNK|S_IRWXUGO`（`:2346`）。
> - **`nfs_mkdir` 的目录 alias 边界**：`d_splice_alias` 只对目录查 alias（`fs/dcache.c:3073-3104`）。若命中已存在的 root alias，`__d_move(new,dentry,false)`（`:3099`）把 alias 移到入参名字上，**入参 `dentry` 被 unhash 且保持 negative**；`nfs_instantiate` 又 `dput` 掉 alias。因此 kretprobe 读入参 `dentry->d_inode` 得到 NULL 而不是野指针，EntryIno=0。这只在“CREATE 成功但回复丢失/重试、目录 inode 已有 alias”时出现，v1 接受为 capture 缺失，不伪造边；symlink/regular create 不受影响。
> - `nfs_setattr`（`fs/nfs/inode.c:628-676`）：`ATTR_OPEN` 在 `NFS_VALID_ATTRS` 中且只用于 open 内部；`:654` 的“无实际变化”优化仍会保留 `ATTR_SIZE` 的 truncate。tracer 在 entry 看到 `ATTR_OPEN` 直接丢弃，源码级成立。
> - `nfs_fsync_dir`（`fs/nfs/dir.c:1209-1220`）：dummy `return 0`，只做 stats；事件是否存在只取决于目录 fd `fsync` 是否触发。

> **`nfs-trace-test --all` 实测（2026-11-27，单 VM loopback NFSv4.2）**：
> - `mkdir d`：`fid=0 ret=0 ino=parent entry=<new dir> mode=0x41ed`；
> - `touch new`：`fid=1 ret=0 ino=parent entry=<new file> mode=0x81a4`；
> - `: > new` / `dd of=new`：`fid=1 ret=0 ino=entry=<file> mode=0x81a4`，**没有额外 `fid=10 SETATTR`**；
> - `cat`/`echo`/`dd conv=fsync`：`fid=7` FILE_OPEN，`fid=5` WRITE（`off/size` 为 entry 值），`fid=11` FSYNC，`fid=6` READ，`fid=12` RELEASE；
> - `chmod 600` / `truncate -s 0`：`fid=10`，chmod `off=0`，truncate `off=0` 且 `size=entry i_size`；
> - `mv` / `ln` / `ln -s` / `readlink` / `rm` / `rmdir`：`fid=4/16/17/18/3/2`，`Ino/EntryIno/Mode` 与 `stat` 一致；
> - `stat missing`：`fid=13 ret=0 ino=parent entry=0`；
> - `mkdir` / `ln` / `ln -s` 的 raw syscall 场景**没有**目标 negative lookup；此前 `ev33/37/40` 的 `fid=13 entry=0` 是 coreutils `stat(target)` 的预检查，不是 `LOOKUP_EXCL/RENAME_TARGET` 过滤失效；
> - `setxattr(user.k,"v")` / `getxattr(user.k)`：`fid=20 ret=0` / `fid=19 ret=1`，`Ino` 为目标文件；
> - `drop_caches` 后 `stat new3`：`fid=13 ret=0 ino=parent entry=<child> mode=0x81a4`，positive lookup 正确；
> - 目录 `fsync`：`fid=8` OPENDIR、`fid=11` FSYNC、`fid=12` CLOSEDIR，`Ino=dir mode=0x41ff`；改成 entry-only 后 `dmesg` 不再出现 `htab_map_update_elem` 的 lockdep warning；
> - **修复后完整矩阵重跑（2026-11-27）**：重新执行全部 22-call 正常路径操作，`dmesg` 无 `htab_map_update_elem`/lockdep warning；其它 probe 仍使用 `entry_state`，正常路径未再触发；
> - `prog_events=0` 是 `nfs-trace-test` 的 `g_prog_end_raw=0` stub 现象，不是事件丢失。

| FuncID / 场景 | 事件字段期望 |
|---|---|
| MKDIR `d` | `Ino=parent d_ino`, `EntryIno=new d_ino`, `Mode=S_IFDIR\|mode`, `Ret=0` |
| CREATE 新文件 `f` | `Ino=parent d_ino`, `EntryIno=f_ino`, `Mode=S_IFREG`, `Ret=0` |
| CREAT 已存在 `f`（O_TRUNC） | 只有一条 `FuncCreate`：`Ino=EntryIno=f_ino`, `Mode=S_IFREG`, `Ret=0`；`ATTR_OPEN` 的 `nfs_setattr` 被抑制 |
| FILE_OPEN `f`（positive valid） | 只有一条 `nfs4_file_open`：`Ino=f_ino`, `EntryIno=0`, `Mode=S_IFREG`, `Ret=0` |
| OPEN(O_TRUNC) `f` | 只有一条 `FuncCreate`：`Ino=EntryIno=f_ino`, `Ret=0`；无额外 SETATTR |
| `f` positive 但 `-EOPENSTALE` | 第一条 `nfs4_file_open` 被丢弃；retry 后只有一条最终 FILE_OPEN/CREATE（可能来自 atomic_open） |
| `f` negative、无 O_CREAT、server 已存在 | 只有一条 `nfs_atomic_open` FILE_OPEN：`Ino=f_ino`, `EntryIno=0`, `Mode=S_IFREG`, `Ret=0` |
| open(O_CREAT) 已存在、无 O_TRUNC | 只有一条 `nfs4_file_open` FILE_OPEN；不产生 CREATE |
| open(O_CREAT) 已存在、带 O_TRUNC | 只有一条 `nfs4_file_open` CREATE；无额外 SETATTR |
| open(O_DIRECTORY) `d` | 只有一条 `nfs_opendir` DIR_OPEN；`nfs_atomic_open` 的 `FMODE_OPENED==0` 不发 |
| RMDIR/UNLINK `d`/`f` | `Ino=target_ino`, `EntryIno=0`, `Mode=target mode`, `Ret=0` |
| RENAME `a -> b` | `Ino=old_parent_ino`, `EntryIno=a_ino`, `Mode=a mode`, `Ret=0` |
| LINK `a -> b` | `Ino=a_ino`, `Mode=a mode`, `Ret=0` |
| SYMLINK `l -> d/f` | `Ino=parent_ino`, `EntryIno=l_ino`, `Mode=S_IFLNK`, `Ret=0` |
| READLINK `l` | `Ino=l_ino`, `Mode=S_IFLNK`, `Ret=0`（payload 由 syscall 验证，不进事件） |
| LOOKUP `d/f` | `Ino=d_ino`, `EntryIno=f_ino`（positive）/0（negative），`Ret=0`；**已实测 `ret=0` 也可能是 positive**；raw `$retval` 不能读 child ino，必须用 entry/alias dentry；`flags` 0x400/0x800 的 early-return 不产生事件 |
| EXCL/RENAME_TARGET lookup | `mkdir`/`symlink`/`link` 的 final lookup flags=0x400、rename target flags=0x800：**0 事件**（不能进 DAG）；source lookup 仍正常产生 |
| WRITE `f` at off N | `Ino=f_ino`, `Off=N`, `Size=entry i_size`, `Ret=bytes` |
| READ `f` at off N | `Ino=f_ino`, `Off=N`, `Size=entry i_size`, `Ret=bytes` |
| FSYNC `f` / `d` | `Ino=f_ino` / `d_ino`, `Ret=0`；`nfs_file_fsync` 用 entry/return；`nfs_fsync_dir` 是 **entry-only**，`Timestamp=EntryTs=now` |
| GETATTR `f`/`d`/`l` | `Ino=target_ino`, `Mode=target mode`, `Ret=0` |
| SETATTR/TRUNCATE `f` | `Ino=f_ino`, `ATTR_SIZE` 时 `Off=ia_size`, `Ret=0`；chmod 时 `Off=0` |
| OPENDIR/READDIR/CLOSEDIR `d` | `Ino=d_ino`, `Mode=S_IFDIR`, `Ret=0`（readdir 可多次） |
| GETXATTR/SETXATTR `user.k` | `Ino=f_ino`, `Ret` 与 syscall 一致；handler 的 `key` 是剥离前缀后的 `"k"`，不是 `"user.k"` |
| 失败路径 | `mkdir` EEXIST（cold dcache，避免 VFS 用 positive dentry 直接拦截）、`rmdir` ENOTEMPTY、`getxattr` ENODATA 会产生对应失败事件（`Ret` 负 errno）；`unlink`/`rmdir`/`rename` 的 ENOENT 在 VFS negative-dentry 检查就被拦截，**不会进入** `nfs_unlink`/`nfs_rmdir`/`nfs_rename`，只有 LOOKUP negative（`Ret=0`） |
| Directed 失败构造 | `rmdir` 非空目录→`RetFailure`（ENOTEMPTY）；`rename` 目录→同父非空目录→`RetFailure`（ENOTEMPTY）；`getxattr` 缺 key→`RetFailure`（ENODATA）；`setxattr` `XATTR_CREATE` 已存在→`RetEEXIST` |

额外不变量：

- `Timestamp >= EntryTs`，且事件窗口落在对应 syscall 的 call window 内。
- 指针返回函数（`nfs_lookup`/`nfs_get_link`）成功统一写 0，不把内核指针当 `ret`。
- `nfs4_file_open`/`nfs_atomic_open` 的 `-EOPENSTALE`、`nfs_get_link` 的 `-ECHILD` 不产生事件（都是 VFS 重试信号）。
- `nfs_file_read/write` 的 0（EOF/零长度）和正字节数都是 Success；`nfs4_xattr_get` 的 0/正长度都是 Success。
- 同一 open syscall 不能同时出现 `nfs_atomic_open` + `nfs4_file_open` 两条 open 事件；`EOPENSTALE` 的第一次失败必须被丢弃，只保留 retry 的最终结果。
- `nfs_atomic_open` 成功但 `FMODE_OPENED==0` 不发；O_DIRECTORY 只应有 `nfs_opendir` 的 DIR_OPEN。
- `creat` existing / `open(O_TRUNC)` 只应有一条 `FuncCreate`；`nfs_setattr` 的 `ATTR_OPEN` 事件被抑制。
- 用 `drop_caches`/强制 dcache 失效/服务器端 rename 制造 `nfs4_file_open` ret=-518；raw log 应看到第一次 EOPENSTALE，但最终只保留 retry 后的一条 open event。
- 在 `open(O_TRUNC)` 后紧接 `truncate`/`stat`，确认 open 内部的 `ATTR_OPEN` SETATTR 不会被归因到后面的 `truncate` call（看 `MFTime`/`MFGap` 和实际 FuncSetattr 路径）。
- `Ino` 用完整 64-bit 与 `stat` 比对；**v1 已决不改 `inoKey`，保留低 32 位**。字段测试只确认当前 ext4 镜像 inode < 2^32；若出现高位，记录为已知限制/风险，不在 NFS v1 修改 `inoKey`。
- 事件里的 mode 必须来自目标 inode（`dentry->d_inode->i_mode`），不是调用参数 mode；`nfs_mkdir` 的 umask 后真实 mode 以 inode 为准。

验收：上述每条 case 的 raw dump 与 `stat` 逐字段一致，0 mismatch；任何 mismatch 先修 tracer，不进入 D2。

### 13.3 D2：4-VM executor 集成

v1/D2 先定死：

- **默认**：`dfs_setup_params="3 ''"`，`MetadataDelayMs=10000`；client mount `vers=4.2,timeo=1,retrans=1,soft`；默认 attribute cache + cto；server export 沿用默认镜像。
- **仅 fallback**：若 D2 出现非 `.nfs` 的 stale-attr mtime/nlink 差异，再把 `dfs_setup_params` 改成 `"3 'noac'"`，`MetadataDelayMs` 仍 10s，复跑同一批程序。
- **可选对照**：原版 0s 只作为定位手段，不作为 v1 默认。

注意原版 `all-config/nfs/1-2` 是 `enable_csan=true` + 默认 mount + **无 delay**，但只有 2 clients；`eval-config` 不能作为依据（全部 `enable_csan=false`，且 1+1 无 client-client 对）。

通过标准：

```text
executor attach 成功（3 clients）
server trace header count=0
client trace events > 0
server 本地 rsync 成功；3 clients remount 成功
第二轮 file count/hash 回到 baseline
cwd = /root/nfs-client/eifuzz_root
fsMds 非空（CSAN）
xattr/symlink 可比较
symsc -t nfs 通过
DAG vertices > 0
hbPairs/ccPairs > 0
coverage obs/model/plan 增长
dcPlans/dcHits > 0
cfgErr 不增长
server feedback coverage > 0
无 parse/Serialize 错误
```

失败定位顺序：

1. trace attach / kprobe 注册。
2. trace events / matchFail / progIdxBad。
3. DAG vertices/pairs / PathRel / typeFunc / inoFunc。
4. coverage obs/model/plan。
5. directed plans/hits/noPlan/insertFail。
6. CSAN/symsc。
7. restore/remount/rsync。

### 13.4 D3/D4

- D3 看 `dcNoPlans/dcMisses/dcMissFresh/dcMissOther/dcBatches`、`noPlanCombo/Cell/Empty/Tree`、`obs/outModel/modelOnly/model/plan`、`dagCorpusEntries`、`cfgErr`。
- `noPlanCombo` 高：饱和；`noPlanCell` 高：covered/suppressed；`noPlanEmpty` 高且集中非 creation-root：plannable/planner 缺口；`noPlanTree` 高：树太小。
- D4 长跑、DAG feedback on/off、bug 数/首现时间、覆盖曲线。
- HMDFS/GlusterFS 回归：相同配置/测试，确认能力位默认值未改变。

---

## 14. 验收标准

### 14.1 功能

- [ ] NFS 1-3 config 能启动；`server_num=1`、`fuzzing_vms=4`、`vm.count=4`。
- [ ] 4 VM 全部启动；server nfsd 稳定；3 clients 挂载成功。
- [ ] executor 0 server 空程序；1–3 client 程序；cwd 固定测试根。
- [ ] NFS tracer 22 entry + 21 return probe 在 client attach；server 空头；无 verifier/attach 失败。
- [ ] FuncID 0–14 和 16–20 可观测（15 是 HMDFS-only，NFS 不发出）。
- [ ] NFS 正常路径字段矩阵（含 `nfs_fsync_dir`/`nfs_file_fsync`、xattr get/set/list）已在独立 VM 实测；D2 回归 remount / 多 client / server coverage。
- [ ] DAG vertices/pairs > 0；coverage/directed 增长；无异常 matchFail。
- [ ] CSAN client-client 通过；symsc NFS 通过；server feedback coverage > 0。
- [ ] restore 每轮确定性；无 stale dentry/attr；无 nfsd panic。
- [ ] config/脚本可复现；默认镜像的 `/etc/exports`、baseline、rsync/sshpass 状态已记录并验证；export/xattr 正确。（镜像构建脚本的可复现是后续阶段目标。）

### 14.2 回归

- [ ] HMDFS 原 DAG/coverage/rename 测试通过。
- [ ] GlusterFS 3-3 行为不变；`glusterfsconfig` 校验仍拒绝非 3-3。
- [ ] `parseGlusterfsTraceEvents` / 1228B 不变。
- [ ] `HmdfsTraceEvent` 108-byte wire 布局不变（C/ring 结构 112 bytes）；HMDFS parser 不变。
- [ ] `SupportsSameInode`/`PathSameInode` 行为不变。

### 14.3 明确不做

- NFS failure/crash、C2SAN、server fsMd CSAN、NFSv3、pNFS、BPF path 遍历。

---

## 15. 风险与开放问题

> Review 的 P0/P1/P2 状态、已接受限制和“只记录不修”的 P2 清单见 `docs/nfs-review-backlog.md`；本表保留详细原因和 D2 验证口径。

| # | 问题 | 现状/影响 | 计划 |
|---:|---|---|---|
| 1 | CREATE/FILE_OPEN 映射 | `FMODE_CREATED` + `O_TRUNC` 可区分；现有 callFuncClass 无 flags，但 GlusterFS 已有 flags-ambiguous open 门控 | **已决**：按 §4.4/§5.5；**不改 callFuncClass/seed/mutation**；D2 只验证 open(O_CREAT) cell 按现有门控工作 |
| 2 | `creat` existing O_TRUNC modifier | NFS `creat` 即使 created=0 也截断；只发 FILE_OPEN 会丢 modifier | **已决**：create-or-truncate，created 或 O_TRUNC → CREATE；无需 call-aware modifier。内核 VFS `handle_truncate` 仍可能调 `nfs_setattr(ATTR_OPEN)`，tracer 按 `ATTR_OPEN` 抑制，不产生额外 SETATTR 顶点。 |
| 3 | `inoKey` 32-bit | 已确认：NFSD 的 `FATTR4_FILEID` 编的是 server `stat.ino`（底层 VFS inode），NFS client 在 x86_64 上 `inode->i_ino = fileid`（64-bit）。当前 ext4 镜像的 inode 号是 32-bit，高 32 位应为 0；但 NFS 协议允许 64-bit fileid，且 Linux NFS 明确允许两个 inode 有相同 `i_ino`（`fs/nfs/inode.c:319-324` 的 re-export/64-bit 注释），`inoKey = ino & 0xFFFFFFFF` 会放大碰撞，导致 `inoToPath` 路径串线、delete timeline/vertex ino 错配。CSAN 用完整 `StatMd.Ino`，不受影响 | **已决：v1 不改 `inoKey`，保留低 32 位；只记录风险。** Phase 1 字段测试打印完整 64-bit Ino 与 `stat -c %i`；确认当前 ext4 镜像 inode < 2^32。若出现高位，记录为已知限制，不在 NFS v1 修改；需要时另开任务做 profile-aware 64-bit key。 |
| 4 | hardlink lookup alias | NFS inode 对 hardlink 相同；`lookupPath` 可能选错 alias | v1 接受；`SupportsSameInode=false`；link path 由 call 提供 |
| 5 | 空 prefix + root parent lookup | `lookupPathFor` 已做 NFS `TestDirIno -> "."` seed；link/rename 的根层/目标中间目录用 child inode + fsMd 存在性归属；未命中则丢弃 | 已加 `TestLookupPathNFSRootMultiPath`/`DestinationIntermediate`/`FinalNegative`/`RenameCrossParentSource`/`BuildVerticesNFSRenameRoot`；D2 观察 `pathDrop`/`PathEmpty` |
| 6 | readdir/read/fsync 多次 | NFS probe 在 VFS file-op 层，一个 syscall 通常一次；`ls`/`cat` 的多次来自多个 syscall。GlusterFS FUSE 请求层才可能一个 read syscall 多个 READ | v1 不去重；诊断 PerFuncVertices；必要时 profile 可选去重 |
| 7 | `listxattr` **已实测/已实现过滤** | `setxattr(user.eifuzz3)` 成功；`listxattr`/`llistxattr` 返回 `system.nfs4_acl user.eifuzz3`，`getxattr` 值正确，metadata 可用。`getmetadata.h:should_filter` 已补 `system.nfs4_acl`/`security.selinux` | 保留过滤；若 `listxattr` 返回 0 再查 server `FATTR4_WORD2_XATTR_SUPPORT`/底层 fs |
| 8 | nfsd restart panic | 5.15 `svc_destroy BUG_ON`；无条件 restart 可能崩 | §8.2/8.3 幂等 start，不 restart |
| 9 | 默认镜像依赖 | v1 用已手工准备的默认镜像；若该镜像缺 `rsync`/`sshpass`/`/home/baseline/nfs`/`/etc/exports`，1-3 跑不起来；构建脚本 minimal，不能直接复现 | D2 前按 §8.1 检查并一次性手工补；不重建；未来重建才改 `nfs-create-image.sh` |
| 10 | server feedback | **已实测闭环**：A/当前 `5.15.0+` 与 B（新编 + nfsd patch）均在 `nfsd()` 主循环有 hook；A 的 start/stop 为 `nfsd+0x2ef/0x340`；B 的 kprobe 看到 handle=0x31/0x37，`/tmp/kcov_test 31/37` 均读到 `count=262143`；其余 handle 为 0 是线程未处理该 RPC，正常 | D2 只做回归；若为 0 先查 image/handle，不要重写 collection |
| 11 | symsc NFS | 已核对原版/当前 `checker.py`：FS 无关，NFS 走 generic strict；link 由 nlink/inode 计数、xattr 由 `check_meta`/`getxattr`/`listxattr`、symlink 由 `check_symlink` 检查；`system.nfs4_acl` 已 blacklist | 不需要 `is_nfs`；D2 只做回归确认 |
| 12 | ring 溢出 | 112B 事件 + 8B header = 120B；1MB≈8738 条，8192 条约 983KB，余 65KB；MaxCalls=35，估算 <3500 条 | 先 1MB/8192；per-CPU drop 计数 + collected 日志；`dropped>0` 或 `collected==8192` 升 2MB/16384 |
| 13 | `nfs_getattr/setattr` 参数位置 | 5.15 签名已核对；不同内核可能变 | 目标固定 5.15；kprobe 注册 smoke 校验 |
| 14 | atomic_open/file_open 双事件 | positive dentry 走 `nfs4_file_open`；negative dentry 走 `nfs_atomic_open`，**非 O_CREAT 也会走**（尤其 EOPENSTALE 重试后）；成功必须 `FMODE_OPENED` | 对 `-EOPENSTALE` 抑制；`FMODE_OPENED==0` 不发；重试只保留最终一条；D2 看重复 |
| 15 | `client_setup` 硬编码 mount | `executor.cc` 的 `client_setup` 已注释；实际走脚本 | 确认启动只走 `nfs-config.sh`；不要复活旧路径 |
| 16 | `nfs-node-down.sh` 缺失 | normal 不用；failure 才需要 | v1 不做 failure；后续补 |
| 17 | ROOTDIR 占位符 | 现有 NFS eval config 用 ROOTDIR | 实际配置替换；D2 前检查路径存在 |
| 18 | NFS server export 可复现 | 当前靠手工镜像状态 | v1/D2 直接用默认镜像并记录 `cat /etc/exports`；不重建；只有 D2 出问题才运行时改 `sync` |
| 19 | `ConcFSCheck` symsc 即使 C2SAN off | CSAN 可能跑 symsc | D2 确认；不要误以为 `enable_c2san=false` 就跳过 |
| 20 | `nfs4_file_open` O_CREAT | 源码只清本地 `openflags`，`filp->f_flags` 保留 O_CREAT/O_TRUNC | 按 O_TRUNC 判定：有 O_TRUNC → CREATE，否则 FILE_OPEN |
| 21 | 5.15 namespace probe 参数偏移 | **写计划时发现**：`nfs_mkdir`/`nfs_symlink`/`nfs_rename` 有 `mnt_userns` 首参，`dir`/`old_dir` 在 PARM2；按 PARM1 会读错 | 已按源码修正 §4.3.3；2026-11-27 已用 `nfs-trace-test --all` 校验 mkdir/symlink/rename 的 Ino/Mode/EntryIno |
| 22 | `.nfs` sillyrename 残留 | unlink-open 的异步 REMOVE 未完成时，客户端 fsMd 可能多出 `.nfs` 路径，导致 count/missing/nlink 假差异；REMOVE 在 readdir/stat 之间完成还会让 metadata 遍历 `fail()` | NFS-only、basename `^\.nfs[0-9a-f]{24}$`；`write_dir_info()` 在 `file_stat` 前跳过，CSAN 在 count/missing 前过滤；保留跳过计数日志；见 §6.4/§10.1/§20 |
| 23 | 字段语义边界仍待合成测试 | 正常路径 22-call 字段矩阵已用 `nfs-trace-test --all` 在 VM 验证通过（§13.2.1）；`nfs_lookup` alias、`nfs_mkdir` 目录 alias、`-EOPENSTALE`、`-ECHILD` 仍难手工构造 | 边界项留 Phase 1 合成/字段测试；正常路径已不阻塞 D2 |
| 24 | open(O_TRUNC) 的额外 SETATTR | VFS `handle_truncate` 在 `nfs4_file_open` 处理 O_TRUNC 后仍调 `do_truncate -> nfs_setattr`，`ia_valid` 带 `ATTR_OPEN`；不处理会多一条 SETATTR | `nfs_setattr` entry 检测 `ATTR_OPEN` 直接丢弃；真正 truncate/chmod 不受影响；字段测试验证 creat existing/open(O_TRUNC) 只有一条 CREATE |
| 25 | getattr/setattr 内部调用被 call-window 误归因 | `nfs_getattr` 基本只由 `stat`/`fstatat` 的 VFS `i_op->getattr` 触发；NFS 内部 revalidate 走 `NFS_PROTO(inode)->getattr`，不经过 `nfs_getattr` probe。`nfs_setattr` 的内部来源包括 open(O_TRUNC) 的 `handle_truncate`（带 `ATTR_OPEN`，已过滤）和 write 触发 `file_remove_privs` 的 `ATTR_KILL_SUID/ATTR_KILL_SGID`（会命中 `nfs_setattr`，但 `FuncSetattr` 不匹配 write，通常成为未匹配事件）；其他 NFS SETATTR 走 `nfs4_proc_setattr`，不命中 `nfs_setattr`。剩余风险是 `matchEventToCall` 的 ~60us tolerance 把相邻同类型 call 误配 | v1 保留 `ATTR_OPEN` 过滤；D2 看 `MFTime`/`MFGap`；字段测试用 open(O_TRUNC) 旁边放 truncate/stat，确认 SETATTR 不被 `truncate` call 偷走 |
| 26 | `nfs_lookup` 返回值/early-return | **已实测**：positive 且无 alias 时 `ret=0x0`，不是 negative；raw kretprobe 用 `$retval` 读 child ino 会得到 NULL deref 垃圾。`LOOKUP_EXCL`/`LOOKUP_RENAME_TARGET` 无 RPC 直接返回 NULL，若发事件会伪造 negative lookup；alias 时 ret 指向另一个 dentry | harness 在 entry 保存 dentry 指针；return 时 alias 读 `ret->d_inode`，否则读 entry `d_inode`；entry 按 flags 0x400/0x800 跳过；positive/negative 已实测，alias/ERR_PTR 仍待合成测试 |
| 27 | retry/异步返回被误判 | `nfs_get_link` 的 `-ECHILD` 是 RCU 重试；O_DIRECT+async read/write 的 `-EIOCBQUEUED` 是“进行中”，都不是最终失败 | `-ECHILD` 丢弃；`-EIOCBQUEUED` v1 不预期（生成器无 O_DIRECT/AIO），D2 若出现记录/丢弃；`bucketizeRet` 不改 |
| 28 | xattr key 前缀语义差异 | GlusterFS FUSE probe 看到完整 `user.xxx`，`gf_user_xattr`/`user_xattr` 按前缀过滤；NFS handler 看到 VFS 剥离后的后缀（实测 `eifuzz3`）；照抄 GlusterFS 会把 NFS xattr 事件全部丢掉 | NFS 不做 `user.` 前缀过滤；需要全名时手动拼 `"user."`；`listxattr` 结果仍是全名；字段测试断言 key=suffix |
| 29 | `timeo=1/retrans=1` 假超时 | Monarch 1-2 client 配置验证过，但我们是 3 clients + 默认 mount，负载不同；0.1s/1 retry 可能假 EIO | v1 先沿用 Monarch 值；D2 看 EIO/ETIMEDOUT 和 `ErrHist`；出现假超时再调大 `timeo/retrans`，不预先改 |
| 30 | 默认 attr cache 与 10s settle | v1 不传 `noac`，默认 attr cache 的 file max 是 60s；10s delay 未必让未访问文件的 attr cache 过期，mtime/nlink 可能跨 client 不同 | D2 若出现非 `.nfs` 的 stale-attr 差异，fallback 到 `"3 'noac'"`（actimeo=0）；不要先改 `actimeo=10` |
| 31 | 10s delay 吞吐成本 | v1 选择 10s；每轮多等 10s，若程序本身很短会主导吞吐 | 先按 10s 跑 D2；需要提速时用 `-MetadataDelayMs=0` 做对照；不影响正确性 |
| 32 | server 本地 rsync 后 client 缓存陈旧 | server 直接改 export 树，client 的 dentry/attr cache 可能仍指向上一轮；默认 attr cache file max 60s，10s settle 不一定清掉 | restore 后每个 client 强制 remount（`post_restore`）；D2 校验第二轮 file count/hash 回到 baseline；失败则回退 client-side rsync 或加 `noac` |
| 33 | NFS `data.img` 被 QEMU attach | legacy `ImageDevice` 分支对 index 0 仍 attach `$(dirname(image))/../data.img`（如 image=`/data/dimage-kernel/nfs/stretch.qcow2` → `/data/dimage-kernel/data.img`）；文件不存在会 QEMU 启动失败 | D2 前确认/创建 empty `data.img`，或移除 NFS data.img 分支；不要只因为“业务不使用”就假设不会 attach |
| 34 | `nfs_fsync_dir` lockdep warning | 目录 fsync 的 entry kprobe 更新 `entry_state` 触发 `htab_map_update_elem` 的 lockdep `IN-NMI` 告警；完整 splat 未保留 | **已关闭（2026-11-27）**：`nfs_fsync_dir` 改为 entry-only；修复后完整 22-call 矩阵重跑 `dmesg` 干净。其它 probe 仍用 `entry_state`，正常路径未再触发；异步上下文 D2 观察 |

---

## 16. 文件落点（实际）

### 新增

```text
src/executor/nfs_trace.bpf.c
src/executor/nfs_trace.h
src/executor/nfs_trace.cc
src/executor/nfs_trace_test.cc            # 字段级验证 harness（已使用）
# 不新增 vmlinux.h；复用 src/tools/glusterfs/vmlinux.h
src/pkg/nfsconfig/nfsconfig.go
src/pkg/nfsconfig/nfsconfig_test.go
fuzz-config/eval-config/non-fault-mode/nfs/nfs-1-3-normal.cfg
src/dfs-config/nfs/nfs-remount.sh         # 每轮 restore 后 client remount
docs/nfs-full-support-plan.md             # 本文件入库版本
docs/nfs-review-backlog.md                # P0/P1/P2 review 状态与已知限制
```

未创建（failure 预留）：

```text
src/dfs-config/nfs/nfs-node-down.sh
```

### 修改

```text
src/Makefile
src/executor/dfs_runtime.h
src/executor/dfs_runtime.cc
src/executor/executor.cc
src/prog/dfs_profile.go
src/prog/dag.go
src/prog/coverage_board.go
src/prog/directed_plan.go
src/prog/distributed_choice.go
src/prog/generation.go
src/prog/mutation.go
src/prog/seed_derivation.go
src/prog/prog.go                           # HmdfsTraceEvent 注释
src/syz-fuzzer/fuzzer.go
src/syz-fuzzer/proc.go
src/syz-fuzzer/glusterfs_config.go         # 泛化/重命名
src/pkg/mgrconfig/load.go
src/pkg/ipc/ipc.go                        # 注释/测试；parser 不新增
src/checker/conc-fs.go                    # NFS strict/A 类
src/checker/getmetadata.h                 # NFS ACL/SELinux xattr 过滤
src/checker/symsc/checker.py              # 已核对：NFS 走 generic strict，无需 is_nfs
src/vm/qemu/qemu.go                       # ip=...eth0:off 包含 NFS
src/dfs-config/nfs/nfs-config.sh
src/dfs-config/nfs/nfs-node-up.sh
src/dfs-config/nfs/nfs-create-image.sh    # 仅未来重建；v1 不修改
src/dfs-config/nfs/readme.md
docs/glusterfs-nfs-adaptation-plan.md     # 更新或标注历史
```

---

## 17. 回滚 / 兼容

- NFS profile 默认不启用；只有 `dfs_name="nfs"` 才选择 `nfs_profile`/`nfs_trace`/`nfs_runtime`。
- 能力位默认值保持 HMDFS/GlusterFS 现状；先加测试锁住现有行为。
- 旧 NFS 1-1/1-2 config 保留为历史；不删除。
- 若 NFS tracer 不稳定，可关闭 `-EnableDagFb=false` / `enable_server_feedback=false` 做对照，但不影响 HMDFS/GlusterFS。
- 不修改内核 `.config`；若需 fentry 再单独评估。

---

## 18. 附录

### A. 关键常量（5.15）

```text
NFS_SUPER_MAGIC   0x6969
FMODE_CREATED     0x100000
FMODE_OPENED      0x80000
O_CREAT           0x40
O_DIRECTORY       0x10000
O_APPEND          0x400
O_TRUNC           0x200
ATTR_SIZE         (1 << 3)    # 0x8; HMDFS 旧版曾误写 1<<10，已三臂修正
ATTR_OPEN         (1 << 15)   # 0x8000; open(O_TRUNC) 的 handle_truncate 标记
EOPENSTALE        518
```

### B. 单 VM xattr / fsync_dir smoke（不依赖已有挂载）

```bash
# 临时导出和挂载（按实际 pseudo-root 调整）
MNT=$(mktemp -d /tmp/nfs-mnt.XXXXXX)
mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.1:/ "$MNT"

# set/get xattr（perl；stretch 无 python3）
P="$MNT/xattr-test"; touch "$P"
perl -e '
  my $p=shift; my $n="user.test\0"; my $v="1";
  my $r=syscall(188,$p,$n,$v,1,0); print "set=$r $!\n";
  my $b="\0"x128; $r=syscall(191,$p,$n,$b,128);
  print "get=$r ",substr($b,0,$r),"\n";
' "$P"

# listxattr（194）和 llistxattr（195）
perl -e '
  my $p=shift; my $b="\0"x1024;
  my $r=syscall(194,$p,$b,1024);
  print "list=$r $!\n";
' "$P"

# fsync 目录 fd（74=fsync）；需要 open 目录的 Perl 写法或 C 小程序
perl -e '
  my $d=shift; sysopen(my $fh,$d,0) or die $!;
  my $fd=fileno($fh); my $r=syscall(74,$fd);
  print "dir fsync=$r $!\n"; close($fh);
' "$MNT"

umount "$MNT" 2>/dev/null || true
rmdir "$MNT"
```

> NFS `nfs_fsync_dir` 需要目录 fd 的 fsync；Perl 的 `sysopen` 对目录在部分内核/发行版可用，失败就用 C 小程序。不要假设 `setfattr`/`python3` 存在。

### C. NFS 1-3 config 模板

见 §7.1；实际运行时替换 `<NFS_WORKDIR>`、`<NFS_IMAGE_DIR>`、`<MONARCH_SRC>`、`<NFS_INITIAL_DIR>`。

### D. 22-call 清单

```text
open read write close stat pread64 pwrite64
fsync fdatasync truncate getdents64
rename mkdir rmdir creat unlink chmod
link symlink readlink getxattr setxattr
```

---

## 19. 已确认的关键选择

以下选择已经确认，作为实现冻结项：

1. **CREATE/FILE_OPEN**：采用 `FMODE_CREATED` + `O_TRUNC` 真实语义；`FuncCreate` = 创建或截断型 open。**不修改 callFuncClass/callFuncClasses，不碰 seed/mutation**；复用现有 flags-ambiguous open 门控。
2. **`creat` existing O_TRUNC**：直接映射 `CREATE`；不需要 call-aware modifier / 额外 SETATTR。
3. **NFS CSAN nlink/mtime**：A 类字段 strict；**mtime strict**；**nlink 先过滤 `.nfs` sillyrename 残留（basename `^\.nfs[0-9a-f]{24}$`，NFS-only），再 strict + 10s settle**。只有非 `.nfs` 路径仍有差异，才考虑 B-class 或延长 settle。源码分析见 §20。
4. **镜像**：使用现有手工 `stretch.qcow2`；v1 不重建、不修改镜像构建脚本。
5. **NFS event 格式**：108-byte wire / 112-byte C struct，HMDFS 复用。
6. **4-VM 内存**：4096MB 起点。
7. **运行参数**：`dfs_setup_params="3 ''"`；client mount `vers=4.2,timeo=1,retrans=1,soft`；server export 默认镜像原样；`MetadataDelayMs=10000`。
8. **restore**：NFS server 本地 rsync 到 `/root/nfs-server/eifuzz_root`；3 clients 等 barrier，之后由 `post_restore` 调 `nfs-remount.sh` remount；NFS client 的 handshake cwd 固定 `/root`，避免父进程 pin 住 mount 导致 `umount -f` EBUSY。

---

## 20. NFS/ext4 一致性模型与 metadata delay 源码分析

### 20.1 结论

- NFS 不是强一致/线性一致协议；它保证的是 **server 权威属性 + close-to-open（默认 cto，不启用 `nocto`）**。因此不能把“任意时刻跨 client 的 nlink/mtime 必须相同”当作协议保证。
- 但本部署是 **单 ext4 server + NFSv4.2 + 默认 mount（cto）+ 无 write delegation**（server export 先用默认镜像的 `async`，可选 `sync`）；在 **quiescence**（所有 client 的 syscall/close/writeback 完成，且 async sillydelete 已收敛）时，nlink/mtime 应当相同。strict 比较是合理 oracle，但必须建立在 10s settle 之后。
- `mtime`：比 `nlink` 更稳。`close_fds` 在 `clt_finish` 前执行；NFSv4 close 会走 `nfs4_file_flush -> nfs_wb_all`（本 server 不支持 write delegation），再 `nfs4_close_sync` 等 CLOSE 完成；因此程序结束时 dirty write 已 flush。`nfs_getattr` 在 stat 请求 mtime/ctime 时还会再 `filemap_write_and_wait` 并 revalidate。
- `nlink`：唯一主要异步源是 **NFS sillyrename/sillydelete**。unlink 仍被打开的文件时，client 在 server 上 rename 成 `.nfsXXXX`，真正的 REMOVE 走 `nfs_async_unlink()` 的 **async RPC**（`nfsiod_workqueue`）。在 REMOVE 完成前，server 的 nlink/目录项可能暂时多一条；完成后一致。CSAN 在比较前过滤 `.nfs` 路径，避免这个 client 侧实现细节污染 file count/nlink。
- `fsync`/`sync` export 影响 **durability**，不影响 GETATTR 的可见性；不要用“是否 sync export”解释 stat 差异。
- `nfsd` 启动后的 90s grace period 只影响 state reclaim/lease，不影响 GETATTR，不能拿它当 metadata delay。

### 20.2 metadata delay 推导

**原版 Monarch**（`Monarch-master-bak/src/executor/executor.cc:1489/2910`）：

```text
execute_one()
  ... program syscalls ...
  close_fds()
  -> reply_execute()
       clt_finish()           // 设置 executionsFinish
       write_metadata()       // 等所有 client executionsFinish
                              // 立刻遍历，没有 sleep
```

**当前 repo（后来补丁）** 才在 `clt_finish()` 后加了 `stop_trace()` 和 `usleep(metadata_delay_ms)`；`defaultMetadataDelayMs()` 也是补丁（glusterfs 10s、else 30s），原版 `Monarch-master-bak` 里没有 `MetadataDelayMs` / `metadata_delay_ms`。所以 NFS 的忠实基线是 **0s**，不是 10s/30s；10s/30s 是我们这个 fork 的行为，不是 Monarch。**但 10s 本身没有正确性问题**：它只是在所有 client 结束后多等，功能上只会更稳、不会更容易不一致；0s 与 10s 的区别主要是吞吐。

0s 是否够，取决于异步源：

- write 数据：`close_fds` 触发 NFS close；`nfs4_file_flush` 在无 write delegation 时调用 `nfs_wb_all` 并等待；`nfs4_close_sync` 等 CLOSE RPC。**mtime/size 在 `clt_finish` 前已稳定。**
- create/unlink/rename/link/symlink/setattr：同步 RPC；若 export 是 `sync`，`nfsd` 还会 `commit_metadata`（`fs/nfsd/vfs.c:350` 的 `commit_inode_metadata`）后才返回；默认 `async` 下元数据在内存中已更新，GETATTR 可见性不受影响。
- 剩余异步：`nfs_complete_unlink -> nfs_do_call_unlink` 的 `RPC_TASK_ASYNC | nfsiod_workqueue`（`fs/nfs/unlink.c:89-118`）。本地 1-3 VM 的 RPC 调度通常是毫秒级；这是 0s 下唯一值得担心的点。
- 0s 不会影响本 client 的 mtime（stat 会 flush 本 client 的 dirty pages），但可能让另一个 client 在 sillydelete 完成前看到 `.nfs`；`write_dir_info()` 在 metadata 遍历前跳过 `.nfs`，CSAN 也会过滤，但父目录 mtime/size 仍可能因 rename/REMOVE 抖动。

取值：

| 阶段 | metadata_delay |
|---|---|
| v1 / D2（用户选择） | **10s** |
| 原版 Monarch 对照 | 0s（只用于定位，不作为 v1 默认） |
| 观察到 `.nfs` 残留时 | 过滤 `.nfs` 路径；不要 nlink B-class |
| 不建议 | 30s 默认；没有原版依据，且明显拖慢每轮 |

3 个 client 不要求把 delay 乘 3：`write_metadata()` 先等所有 client `executionsFinish`，再统一进入遍历；`nfs_complete_unlink -> nfs_do_call_unlink` 是单次 async RPC。v1 按用户选择用 10s；原版 0s 只作为定位对照。10s 不会让一致状态变差，只增加每轮耗时。

### 20.3 CSAN 判定建议

- A 类（type/mode/size/symlink/user xattr）：始终 strict。
- **mtime：strict**。close/writeback 在 `clt_finish` 前完成；默认 cto + 10s settle。若 mtime 仍不同，优先怀疑真实写入/时间戳 bug 或未关闭 fd，而不是 NFS 正常抖动；若大量出现且集中在未访问文件，考虑 attribute cache 陈旧，再试 `noac` fallback。
- **nlink：`write_dir_info()` 先跳过 `.nfs`，CSAN 再在 file count/missing 之前过滤，之后 strict + 10s settle**。过滤必须发生在 file count/missing 之前；否则只跳过字段比较仍会报 “missing from clientX”。只有非 `.nfs` 路径仍有差异，才降 B-class 或进一步延长。
- 如果 strict nlink 在 D2 稳定通过，保留 strict；如果出现非 `.nfs` 的 nlink 差异，那是值得追的 NFS/ext4 一致性问题。
- `.nfs` 过滤只针对 NFS，basename 精确匹配 `^\.nfs[0-9a-f]{24}$`；不要用宽泛后缀或 `Contains`。

### 20.4 关键源码位置

```text
fs/nfs/client.c:799                 noac: acregmin=acregmax=0
fs/nfs/super.c:1275                 noac implies SB_SYNCHRONOUS
include/uapi/linux/nfs_fs.h:24       default attr timeouts: file 3/60s, dir 30/60s
fs/nfs/fs_context.c:642              actimeo=N sets file/dir min/max all to N
fs/nfs/inode.c:160                  attr timeout
fs/nfs/inode.c:843                  nfs_getattr: flush mtime/ctime writes + revalidate
fs/nfs/inode.c:1029                 nocto: skip close_context revalidation (not used; keep default cto)
fs/nfs/dir.c:1391                   nocto: skip LOOKUP_OPEN revalidation (not used; keep default cto)
fs/nfs/nfs4file.c:113               nfs4_file_flush: nfs_wb_all (no write delegation)
fs/nfsd/nfs4state.c:5612            NFSD: no write delegations
fs/nfs/nfs4state.c:831              nfs4_close_sync
fs/nfs/unlink.c:89                  sillydelete async RPC
fs/nfsd/vfs.c:344                   commit_metadata
fs/nfsd/vfs.c:1114                  sync export -> stable write
executor.cc:2610                    close_fds()
executor.cc:2212                    clt_finish()
executor.cc:3706/3719               wait all clients + metadata delay
```

---

## 21. 实现状态（2026-11-27）

已落地代码：

- **Makefile / tracer**：`nfs_trace.bpf.c/.h/.cc`、`nfs-trace-test`、`executor` 目标接线；`NFS_VMLINUX_H` 复用 `tools/glusterfs/vmlinux.h`，`-Itools/glusterfs`。
- **Executor**：`nfs_runtime`、`post_restore`、server 本地 `rm -rf + rsync`、client `nfs-remount.sh`、NFS client handshake/reconfigure cwd 固定 `/root`、`check_dfs_cmd`、`write_metadata` root 检查。
- **脚本**：`nfs-config.sh`、`nfs-node-up.sh`、新增 `nfs-remount.sh`；`ensure_statd` + idempotent start + no nfsd restart。
- **配置**：`fuzz-config/eval-config/non-fault-mode/nfs/nfs-1-3-normal.cfg`。
- **Go**：能力位（`PathFromTracer/ExtendedFuncs/SizeFromTracer`、`V1Planner/DagFeedback/CoverageBoard`）、`nfsProfile`、`nfsconfig`、shared client loader、`proc.go`/generation/mutation/DCT 接线、`defaultMetadataDelayMs=10000`、qemu NFS ipArg。
- **Checker**：NFS full `S_IFMT`、symlink target、`user.*` 双向 xattr、strict nlink/mtime、`.nfs` basename 过滤；metadata 遍历阶段 `write_dir_info()` 先跳 `.nfs`，CSAN 入口再过滤；`getmetadata.h` 过滤 `system.nfs4_acl`/`security.selinux`。
- **symsc**：已核对原版 `monarch-master-bak/src/checker/symsc/checker.py` 与当前 repo；原版是 FS 无关的，NFS 自动走 generic strict（link 由 nlink/inode 计数、xattr 由 `check_meta`/`getxattr`/`listxattr`、symlink 由 `check_symlink` 检查），`system.nfs4_acl` 已在 blacklist。**不需要新增 `is_nfs`**，D2 只做回归确认；python/serialization 错误在 `ConcFSCheck` 里只 log/skip，不是硬 CSAN failure。
- **脚本语义**：`nfs-node-up.sh` 仍是节点启动/崩溃恢复入口；client 分支只 `exec bash /root/nfs-remount.sh`，每轮 restore 的 remount 由 `post_restore` 直接调用同一脚本。没有让 node-up 承担每轮 remount。

已验证（主机/构建）：

- `go build`（linux/amd64）：`prog`、`pkg/ipc`、`pkg/mgrconfig`、`pkg/nfsconfig`、`syz-fuzzer`、`checker`、`syz-manager` 通过。
- `go test ./pkg/nfsconfig` 通过；`go test -c ./prog` 编译通过（Linux 测试二进制未在 Windows 上执行）。
- `nfsconfig`/`nfsProfile` 单元测试已加入。
- `syz-fuzzer`/`checker` 的测试二进制未跑：仓库已有 `vm/gce` 编译错误（与本改动无关）。
- Ubuntu 上 `make executor`、`make nfs-trace-test` 构建成功；`syz-executor` 在 `c090f87` 之后重新构建，内嵌 **22 kprobes + 21 kretprobes** skeleton；VM 里 skeleton load/attach 成功（`nfs_fsync_dir` entry-only）。

已验证（目标 VM，5.15.0++ #5，单 VM loopback NFSv4.2，2026-11-27）：

- Phase 1 正常路径字段矩阵全部通过（明细见 §13.2.1）：MKDIR、CREATE（新文件 / existing O_TRUNC）、FILE_OPEN、READ、WRITE、FSYNC（file+dir）、SETATTR（chmod/truncate）、RENAME、LINK、SYMLINK、READLINK、UNLINK、RMDIR、LOOKUP（negative+positive）、OPENDIR/READDIR/CLOSEDIR、GETATTR、RELEASE、GETXATTR/SETXATTR。
- `ATTR_OPEN` 过滤生效：`open(O_TRUNC)` 只产生一条 CREATE，没有额外 SETATTR。
- `Ino`/`EntryIno`/`Mode`/`Off`/`Size` 与 `stat` 一致；raw syscall 证明 rename/link/symlink 没有目标 negative lookup（之前的 `fid=13 entry=0` 是 coreutils 预检查）。
- xattr：`setxattr(user.k,"v")`/`getxattr` 返回正确，NFS handler 看到的是去掉 `user.` 前缀的 key。
- `nfs_fsync_dir` 改成 entry-only 后 `dmesg` 无 `htab_map_update_elem` lockdep warning。
- 修复后完整 22-call 正常路径矩阵重跑（2026-11-27）：`dmesg` 无 `htab_map_update_elem`/lockdep warning；其它 probe 仍使用 `entry_state`，未再触发。
- `prog_events=0` 是 `nfs-trace-test` 的 `g_prog_end_raw=0` stub 现象，不是事件丢失。

待验证：

- Phase 1 边界：`nfs_lookup` alias dentry、`nfs_mkdir` 目录 alias、`nfs4_file_open`/`nfs_atomic_open` 的 `-EOPENSTALE`、`nfs_get_link` 的 `-ECHILD`；手工 shell 难稳定构造，留合成/字段测试。
- symsc NFS 回归：已核对原版/当前 generic strict 覆盖 link/xattr/symlink，不需要 `is_nfs`；D2 只确认没有实际漏检。
- D2 4-VM：首轮 restore、`umount -f` 无 EBUSY、server coverage >0、CSAN strict/`.nfs` 过滤。
- D2 首轮 dmesg 检查：正常路径已干净；若出现新的 `htab_map_update_elem`/lockdep warning，按 §4.3.4 的 entry-only 或上下文策略处理。
