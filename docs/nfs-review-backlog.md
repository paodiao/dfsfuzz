# NFS v1 Review Backlog

> **历史文档（2026-11-27）**：NFS review backlog 快照，不是当前 runbook。
> 当前 NFS 单机 3-mount 运行见
> [`HorcruxSourceCode/RUN_NFS_48H.md`](../HorcruxSourceCode/RUN_NFS_48H.md)；
> 详细计划见 [`nfs-full-support-plan.md`](nfs-full-support-plan.md)；
> 文档索引见 [`README.md`](README.md)。

> 状态：living backlog。P0 代码已收口；P1 是已接受/需要 D2 确认的限制；P2 只记录，不在 D2 前修。
> 范围：NFSv4.2，1 server + 3 clients，22-call normal 模式。
> 详细原因、源码依据和验证口径见 `docs/nfs-full-support-plan.md`；本文件只维护 review 状态。
> 纯文档过期项（`reconfigure_dfs` cwd、`.nfs` BPF/metadata 两层过滤、`testdirIno` 用途）已直接修进 plan，不占 P0/P1/P2 编号。
> 日期：2026-11-27

## 分类约定

- **P0**：正确性/启动阻塞问题。已经修掉，保留修复记录和 D2 回归点。
- **P1**：已接受但未修的已知限制，或 D2 必须确认的运行时假设。不阻塞 D2。
- **P2**：只记录、不修。包括小概率边界、性能/覆盖缺口、未来 failure 模式，以及已知的 post-execution 近似。

---

## P0 已修

| ID | 状态 | 问题 | 修复 | 验证 |
|---|---|---|---|---|
| P0-1 | fixed | `reconfigure_dfs()` 把 NFS client cwd 切到 `/root/nfs-client`，restart 后父进程/loop pin 住 mount，下一轮 `umount -f` EBUSY | `9280e9a`：NFS 固定 `/root`，与 `receive_handshake()` 一致 | 代码路径已核对；D2 restart/remount 待实测 |
| P0-2 | fixed | `nfs_sillyrename()` 内部 `lookup_one_len(".nfs...")` 被记成用户 LOOKUP，污染 DAG 路径/关系 | `9280e9a`：`nfs_lookup` entry 用 `nfs_lookup_is_silly()` 跳过 `.nfs` 前缀 | D2 做 open+unlink sillyrename，待确认没有 `.nfs` LOOKUP |
| P0-3 | fixed | async sillydelete REMOVE 在 readdir/stat 之间删 `.nfs` 文件，`write_dir_info()` 触发 `fail()` | `9280e9a`：`is_nfs_silly_name()` 在 `file_stat`/递归前跳过精确 `.nfs` + 24 hex | D2 多轮 open+unlink，待确认 metadata 不因 `.nfs` ENOENT `fail()` |
| P0-4 | fixed | NFS `link`/`rename` 的根层首组件、目标中间目录和 negative source 被默认归到 old 路径 | `627738d` + `3f309bb`：`lookupPathFor()` 的 NFS 多路径分支；positive 用 child inode，negative 用父路径 + fsMd 存在性，无法判定则丢弃 | 新单测覆盖 root/destination intermediate/final negative/cross-parent source；Ubuntu `go test ./prog -run NFS` 待跑 |
| P0-5 | fixed | 文档/测试曾按 112-byte wire 理解，实际 ring/C 结构 112-byte、wire 108-byte | `9280e9a`：parser 测试改为 108-byte 并断言无尾部字节；注释统一为“112-byte C struct / 108-byte wire” | `nfs-trace-test` 5 事件 `wire bytes=568`（28+5×108）；`pkg/ipc` cross-compile 通过 |
| P0-6 | fixed | NFS validator 只做固定字符串匹配（`3 ''`/`3 'noac'`），不解析 client count/mount opts；旧 1-1/1-2 config 也不应被自动运行 | `9d721fd`：结构化解析 `dfs_setup_params`，仍要求 1 server + 3 clients + 4 fuzzing VMs；`eval-exec-state.sh` 跳过旧 NFS eval config；README 指向新配置 | `go test ./pkg/nfsconfig` 通过；脚本逻辑人工核对 |
| P0-7 | fixed | legacy fsops fallback 的 append test 会发出 `lseek`；它不在 NFS 22-call/enable_syscalls 列表，`checkDisabledCalls` 会 panic | `8d5a0ad`：V1 profile 改用 22-call 安全的 fsync fallback | 测试编译/逻辑核对 |
| P0-8 | fixed | `nfs_fsync_dir` entry kprobe 更新 `entry_state` 触发 lockdep `IN-NMI` 告警 | `c090f87`：目录 fsync 改 entry-only，不占 `entry_state` | 完整 22-call 矩阵重跑后 `dmesg` 干净 |
| P0-9 | fixed | kprobe entry 重复使用 `PT_REGS_PARMx` 被 verifier 当成 modified ctx 解引用；Ubuntu build host 的旧 libbpf 头缺少 `PT_REGS_PARM6`，bpftool 失败还可能留下空 skeleton header | `db33045`：entry 先把参数读进局部变量；`ca04c9d`：xattr 第六参数直接用 x86_64 r9，并让 skeleton 经临时文件生成 | Ubuntu 编译/VM 字段矩阵已验证 |

补充：`8f7d5d9` 是 NFS v1 主体实现（tracer/runtime/profile/config/checker）；`f431f19`、`60b7b6f` 记录字段矩阵和实现同步。它们不是单独 review 问题，不占 P0 编号。

P0-8 备注：只有 `nfs_fsync_dir` 改成了 entry-only；其它 probe 仍使用 `entry_state`。正常 22-call 路径 `dmesg` 干净，异步/failure 上下文留 D2 观察（plan §15-34）。

---

## P1 已接受 / D2 确认

| ID | 状态 | 问题 | 处理 |
|---|---|---|---|
| P1-1 | accepted | NFS `data.img` 被 legacy QEMU `ImageDevice` 分支 attach；NFS 业务不使用 data.img，但文件不存在会启动失败 | 保留 attach；D2 前确认 `$(dirname(image))/../data.img` 存在。不要因为“不使用”就假设不会 attach；见 plan §15-33 |
| P1-2 | accepted | same-parent directed rename 保守：D2 前不改 planner；DCT/seed 仍可生成跨父 rename | 记录为已知限制；不改 directed/causal planner，D2 通过反馈观察 rename cell；见 plan §6.3 |
| P1-3 | accepted | `TestDirIno` 取最后一个 client 的 `st_ino`；NFS server fileid 应跨 client 一致 | D2 若根层路径异常，再把 testdir ino 改成 per-client IPC 返回；当前不修 |
| P1-4 | d2-watch | 默认 mount 保留 attribute cache（file max 60s），10s settle 后未访问文件的 mtime/nlink 仍可能跨 client 不同 | 先跑默认 mount；只有非 `.nfs` 的 stale-attr 差异才 fallback `dfs_setup_params="3 'noac'"`；见 plan §15-30/§15-32 |
| P1-5 | d2-watch | `.nfs` 过滤只消除 count/nlink 假差异；sillyrename/REMOVE 对父目录 mtime/size 的抖动仍存在 | 10s settle 覆盖；若仍有非 `.nfs` 差异，再考虑 B-class diagnostic 或延长 settle；不要无条件 B-class |
| P1-6 | d2-watch | NFS 的 `-ESTALE` 被 VFS `retry_estale()` 重试，可能产生“失败 + 成功”重复事件 | v1 保留 `-ESTALE` 为 `RetFailure`，不丢弃；D2 观察重复是否稳定；稳定出现再按 `-EOPENSTALE` 策略处理 |
| P1-7 | accepted | symsc 即使 `enable_c2san=false` 也可能跑；python 错误只 log/skip，不是硬 CSAN failure；NFS 走 generic strict，不需要 `is_nfs` | D2 只做回归确认；不要因为 C2SAN off 就认为 symsc 不跑；不要把 symsc skip 当 CSAN 失败；`ConcFSCheck` 只要 SerializeForSymc3 非空就会尝试 |
| P1-8 | accepted | v1 依赖手工准备的默认 `stretch.qcow2`：需有 `rsync`/`sshpass`、`/root/nfs-server`、`/root/nfs-client`、`/home/baseline/nfs`、`/etc/exports` | D2 前一次性检查；缺项手工补；不重建镜像、不改 `nfs-create-image.sh`；见 plan §15-9/§15-18 |
| P1-9 | d2-watch | `timeo=1,retrans=1,soft` 在 3-client 负载下可能假 EIO/ETIMEDOUT | 先沿用 Monarch 值；D2 看 `ErrHist`/EIO/ETIMEDOUT；出现假超时再调大，不预先改 |
| P1-10 | d2-watch | server-side restore + client remount 的时序：server `rm -rf`+rsync，clients barrier 后 remount；restart 走 `node-up`，`post_restore` 不重复 remount | 代码已按此实现；D2 验证第二轮 file count/hash 回 baseline，且 restart 后无 EBUSY |

---

## P2 只记录，不修

### Tracer / parser

| ID | 问题 | 说明 |
|---|---|---|
| P2-1 | `inoKey` 低 32 位 | NFS fileid 协议允许 64-bit；当前 ext4 镜像 inode < 2^32。高 32 位或碰撞会导致 `inoToPath` 串线；v1 不改，记录；plan §15-3 |
| P2-2 | hardlink lookup alias | 同一 inode 多个 hardlink 时，`lookupPath` 可能选到另一个 alias；link path 本身由 call 保证；plan §15-4 |
| P2-3 | readdir/read/fsync 多事件 | NFS probe 在 VFS file-op 层，通常一次 syscall 一次；不做 dedup，避免改变 pair 位空间；plan §15-6 |
| P2-4 | ring drop 静默 | 1MB ring + 8192 事件上限；`dropped>0` 或 `collected==MAX` 时 D2 升 2MB/16384；plan §15-12 |
| P2-5 | `nfs_getattr`/`nfs_setattr` 内部调用被 call-window 误归因 | `ATTR_OPEN` 已过滤；write 的 `ATTR_KILL_SUID/SGID` 和 ~60us tolerance 仍是边界；D2 看 `MFTime`/`MFGap`；plan §15-25 |
| P2-6 | 字段语义边界 | `nfs_lookup` alias、`nfs_mkdir` 目录 alias、`-EOPENSTALE`、`-ECHILD`、`-EIOCBQUEUED` 难手工构造；正常 22-call 字段矩阵已过，边界留合成测试；plan §15-23/§15-26/§15-27 |
| P2-7 | xattr key 前缀 | GlusterFS FUSE 看到完整 `user.xxx`，NFS handler 看到 VFS 剥离后的后缀；NFS 不做 `user.` 前缀过滤，必要时手动拼；plan §15-28 |
| P2-8 | `.nfs` 前缀误过滤 | BPF 跳过所有 `.nfs*` lookup（保留前缀）；用户自建 `.nfs*` 不产生 LOOKUP 事件；接受 |
| P2-9 | `renameat2` / `RENAME_EXCHANGE` | 当前 planner 只生成 `rename(2)`，没有 flags；若未来 mutation 产出 `renameat2`，destination final lookup 会出现，多路径归属需要按 flags 重新处理 |

### DAG / Go

| ID | 问题 | 说明 |
|---|---|---|
| P2-10 | 后置 `nodeType` 启发式 | negative 归属依赖程序结束后的 fsMd；若 lookup 时另一侧存在、之后被删除/重建，可能丢弃或选错侧；正常序列下保守，D2 看 `PathEmpty`/`pathDrop` |
| P2-11 | 父目录在程序内 rename | `parentPath` 与 call 的 oldP/newP 可能对不上，NFS 多路径分支会丢弃 lookup；这是有意的“不猜”，比错误路径安全 |
| P2-12 | offset size 用 baseline 近似 | NFS `SizeFromTracer=false`；程序内先 write/truncate 再 pread/pwrite 时，DAG 与 planner 都用 FileTree baseline，保证同源；真实 entry size 仅诊断 |

### Checker / CSAN

| ID | 问题 | 说明 |
|---|---|---|
| P2-13 | server 未宣称 xattr 时 `listxattr` 返回 0 | `file_xattr` 静默得到空集，CSAN 变成空集对空集：不误报但会漏检；`getxattr`/`setxattr` 返回 `-EOPNOTSUPP`；plan §10.1 |
| P2-14 | server CSAN/coverage 未启用 | 当前 `lfs_based=false`，server 只收集 coverage，不收集 fsMd；未来开 server CSAN 时再补 |

### Config / scripts / QEMU

| ID | 问题 | 说明 |
|---|---|---|
| P2-15 | `nfs-node-down.sh` 缺失 | normal 不需要；failure 模式后续补；plan §15-16 |
| P2-16 | ROOTDIR 占位符 | 现有 NFS eval config 用 `ROOTDIR`；D2 前检查实际路径；plan §15-17 |
| P2-17 | export 可复现性 | 依赖默认镜像的 `/etc/exports`；v1/D2 记录现状，不重建；只有实测可见性问题才临时加 `sync`；plan §15-18 |
| P2-18 | 10s metadata delay 吞吐成本 | 每轮多等 10s；正确性优先；需要提速时用 `-MetadataDelayMs=0` 做对照，不改默认；plan §15-31 |
| P2-19 | `nfs-create-image.sh` 只装 nfs-kernel-server | 不建 export/baseline；v1 不重建；未来重建再补；plan §15-9 |
| P2-20 | nfsd restart panic | 5.15 `svc_destroy BUG_ON`；只做幂等 start，不 restart；plan §15-8 |

### Failure mode / config

| ID | 问题 | 说明 |
|---|---|---|
| P2-21 | net failure / node crash 未实现 | NFS profile `NetFailure=false`、`NodeCrash=false`；v1 只做 normal |
| P2-22 | 旧 1-1/1-2 NFS config | 保留为历史，不删除；`eval-exec-state.sh` 跳过旧 NFS eval config；D2 只跑 1-3 |

### 验证缺口

| ID | 问题 | 说明 |
|---|---|---|
| P2-23 | Windows 只能交叉编译 | `go test ./prog` 在本机因 `syscall.Stat_t` 不能跑；Ubuntu 上跑 `go test ./prog -run NFS -v` |
| P2-24 | 边界合成测试缺失 | alias/ERR_PTR/`-EOPENSTALE`/`-ECHILD`/`-EIOCBQUEUED` 仍待合成或 VM 构造；正常路径不阻塞 D2 |
| P2-25 | `nfs-trace-test` 无 self-test/raw dump | 只有交互式 smoke；字段比对靠手工 syscall + `stat`；plan §13.2 |

---

## 修复记录

- 2026-11-27：`8f7d5d9` NFSv4.2 1-server/3-client 主体实现。
- 2026-11-27：`ca04c9d` xattr set arg 适配旧 libbpf；`db33045` kprobe args 入口一次读。
- 2026-11-27：`c090f87` `nfs_fsync_dir` entry-only，关闭 lockdep 告警。
- 2026-11-27：`f431f19`、`60b7b6f` 记录字段矩阵和实现同步。
- 2026-11-27：`8d5a0ad` fallback append 测试保持在 22-call 内。
- 2026-11-27：`9d721fd` NFS 1+3 结构化 validator + 旧 eval config skip。
- 2026-11-27：`9280e9a` reconfigure cwd、`.nfs` lookup/metadata 过滤、108-byte wire、root seed 等收口。
- 2026-11-27：`627738d` link/rename 多路径 LOOKUP 归属；`3f309bb` 生产入口和跨父 positive source 测试。

P0/P1 不要求一次清空；P2 只作为后续任务和 D2 诊断的索引。
