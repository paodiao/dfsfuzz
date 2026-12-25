# Horcrux 基线：分支覆盖与 DAG 反馈采集设计

> **Current**：feedback 设计、输出和 resume 语义的当前文档；最后核对
> 2026-12-13。
> 状态：设计已实现（Python/Go + native source）；native rebuild 与 Linux
> smoke pending
> 日期：2026-12-02
> 更新：2026-12-04（P2 状态同步）；2026-12-13（resume/CSV 状态）
> 范围：`HorcruxSourceCode` 单机 3-mount 配置，覆盖 HMDFS、GlusterFS、NFS。
> 目标：**measurement only**。Horcrux 继续使用原有的
> `confirm_period`/command-map 引导，不把分支覆盖或 DAG 反馈接入选择逻辑；
> 只采集两类指标，用于和 EIFuzz/Monarch 基线对比。
> 当前操作入口：
> [`HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md`](../HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md)
> 11.3（standalone resume）；72h GlusterFS campaign 见
> [`HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md)，
> NFS campaign 见
> [`HorcruxSourceCode/restore/NFS_CAMPAIGN.md`](../HorcruxSourceCode/restore/NFS_CAMPAIGN.md)；
> 文档索引：[`README.md`](README.md)。
> 相关：`docs/single-host-multi-client.md`、
> `HorcruxSourceCode/README.md`、
> `HorcruxSourceCode/nfssvc.c`、
> `docs/nfs-full-support-plan.md` §10.2。

## 1. 边界与定稿

- 不修改 `dfsFuzzer.py` 的 `should_update_guidance()`、`command_map.update()`
  和 `confirm_period` 语义。
- 不改变 oracle、restore、mount/agent 生命周期。
- 采集器只旁路运行；collector 失败只记录，不终止 fuzzer。
- 分支覆盖使用 Monarch 的 KCOV/ucov 口径，不复用 syzkaller 的完整
  executor 控制流。
- DAG 使用 **event-level** 语义：BPF trace event → `DAGVertex` → pair。
- 不做 coverage board、DCT、directed feedback。
- **Horcrux 的一个逻辑 op 不是一一对应的 syscall**：`append`/`read` 等会发出
  多个 `os.*` 调用。DAG 归属使用 **os.* CallRecorder + HorcruxCallMatcher**，
  不构造 syzkaller `Prog`，不强行复用 `BuildVertices` 的
  `call.Meta.Name` 匹配。
- DAG 主口径固定为 **`Monarch-master-back` 的 stats-only 计算**：
  - `ExtractPairsFor(dfsName, vertices, diag)`；
  - HMDFS 走 legacy `ExtractPairs`；
  - GlusterFS/NFS 走 `extractPairsGlusterFS`；
  - `ComputeFeedback(hb, cc, diag)`，不传 `hmcfg`；
  - persistence 固定 false；
  - 不做 coverage board / DCT / directed。
- 只复用 `DAGVertex` 和 baseline pair/hash 语义；不调用当前
  EIFuzz/`Monarch-master` 的 `ExtractPairsFor(profile)` /
  `ComputeFeedback(hmcfg)`。
- 第一版只收同步 client 事件；HMDFS writepage、NFS writeback 直接排除，
  只记 diag。
- comm：HMDFS/NFS 的 BPF filter 目标为 `horcrux-cli`；GlusterFS 不用
  comm。
- Horcrux 独立拷贝不依赖 Monarch `src/prog`、`src/tools`、`src/executor`；
  baseline DAG 和 native tracer 都放在 `HorcruxSourceCode` 内。
- **一致性检查与 DAG 分离**：Horcrux 已有 `oracle_generic` 的一致性逻辑，
  Go helper 不实现 `MdCmp`/`CanonicalizeFsMd`，也不做 canonical 判断；
  DAG 只消费 Horcrux raw snapshot 投影出的 baseline-like `fsMd`。
- **统计门控**：只有一致性检查通过的 round 才提交 coverage 和 DAG；
  发现不一致的 round 只保存 bug 复现材料，不保留 coverage/DAG/trace，
  也不计入任何分母。

### 1.1 文件系统环境 vs Horcrux 实现

以下边界必须分清：文件系统环境已经就绪的项目，不再作为 Horcrux
待实现任务。

| 项目 | 归属 | 状态 |
|---|---|---|
| HMDFS/NFS 内核代码 + KCOV | 文件系统环境 | 已就绪（built-in 或 module） |
| NFS nfsd remote KCOV hooks（`nfssvc.c`） | 文件系统环境 | 已编译 |
| GlusterFS ucov 插桩 + `libucov.so` preload | 文件系统环境 | 已就绪 |
| mounts / TOP / restore | 文件系统环境 | 已就绪 |
| Python `feedback/` + Go `dag_baseline` | Horcrux 代码 | 已实现（Python tests；Go cross-build/vet；Linux `go test` pending） |
| `horcrux-trace` BPF loader/daemon | Horcrux 代码 | 已实现（HMDFS/NFS/GFS；ready/stats；target VM rebuild/smoke pending） |
| `horcrux-cov-server` | Horcrux 代码 | 已实现（100 owner threads + campaign socket daemon；target VM rebuild/smoke pending） |
| Python ucov shm/FIFO 对端 | Horcrux 代码 | 已实现（bootstrap/pool/reuse；GFS VM 实测正常） |
| server/client 覆盖归类 | Horcrux 代码 | 已实现（per-sample merge；GlusterFS client ucov-only；Python tests） |
| Linux 端到端 smoke | 验证 | NFS/GFS 运行中 VM 观测已完成；修复后新 collector 待 VM 重建验收 |

说明：

- `nfssvc.c` 是 NFS server 内核侧源码，不是 Horcrux 用户态 collector；
  已经编译进内核，不迁移、不重写成 Horcrux 代码；
- `libucov.so` 是 GlusterFS 侧运行时，Horcrux fuzzer 不链接它；
- HMDFS/NFS 可能是 built-in，也可能是 module；KCOV 采集逻辑相同，
  只是符号化分别使用 `vmlinux` 或模块；
- `horcrux-trace`、`horcrux-cov-server`、Python ucov 对端均已有 Horcrux
  实现；本次修改后仍需在目标 VM 重建 native collector 并执行新的
  NFS 100-handle/跨 segment smoke。

## 2. 现有反馈来源

| 反馈 | EIFuzz / 改版 Monarch | HorcruxSourceCode 当前 |
|---|---|---|
| 分支覆盖 | KCOV（NFS/HMDFS 内核）+ ucov（GlusterFS 用户态） | NFS/HMDFS client KCOV + GlusterFS client ucov-only + server collector 已落 |
| DAG | BPF trace event → `prog/dag.go` → pair bits/coverage board | Go `dag_baseline` + `horcrux-trace` 已落；Linux smoke pending |
| 时序引导 | — | `confirm_period` 高水位 → command-map 权重 |

> Horcrux 的 DAG **主口径是 `Monarch-master-back` 的 stats-only 计算**；
> EIFuzz/当前 `Monarch-master` 的 coverage board/DCT 只作为参考，不进入
> Horcrux 选择逻辑。

### 2.1 NFS server 覆盖

Monarch 的 server 覆盖复用 nfsd 的 remote KCOV：

- `HorcruxSourceCode/nfssvc.c` 的 `nfsd()` 中，每个 nfsd 线程分配
  `kcov_handle = 0x30 + thread_index`（最多 100 个，`0x30..0x93`）；
- 主循环在 `svc_recv` 前 `kcov_remote_start_common(handle)`，
  `svc_process` 后 `kcov_remote_stop()`；
- collector 侧 `KCOV_REMOTE_ENABLE` 注册 100 个
  `KCOV_SUBSYSTEM_COMMON | (0x30 + i)` handle；
- 轮末 disable + collect，得到本轮 server 覆盖。

> 这是 NFS server 内核侧环境，已经编译好；Horcrux 不迁移或重写
> `nfssvc.c`，只实现用户态 `horcrux-cov-server` collector。

因此：

- `srv_new` 可以按轮统计；
- handle 对应 nfsd 线程，不是 client/请求，因此不能按 Horcrux client
  归属；
- `srv_new` 是本轮窗口内所有 nfsd 请求的覆盖增量，后台 RPC、mount/
  健康检查也会计入；
- `nfsd_kcov_idx` 单调递增、不回收；nfsd 线程反复重启累计超过 100 后
  `kcov_handle=0`，server 覆盖会静默变 0。

### 2.2 HMDFS

HMDFS 的 profile 是 `ServerPrograms:false`，没有独立 server program。
三个节点既 client 又 server，因此不单独拆 `srv` 流：

- `cli` = child task 的 KCOV；
- 只有确认 server 路径在同一个 task 内执行时，才在报告中写 `combined`；
- 不要默认把 `cli` 当成 `combined`，也不要在没有 remote/agent 采集器时
  伪造 `srv`。

### 2.3 GlusterFS

- client 覆盖使用 ucov，`__ucov_start(finh->pid)`（FUSE dispatch）和
  `__ucov_start(stub->frame->root->pid)`（iot_worker）按请求 pid 归属；
- server 覆盖使用 ucov server collector，按 server 进程/轮收集；
- 不能按 client 归属 server 覆盖时，只报 `srv_new/srv_total`，不伪造
  per-client。

## 3. 总体架构

```text
Python child（选择逻辑不变）
  ├─ OpRecord：一个逻辑 op（append/read/rename/...）
  ├─ CallRecorder：os.* 调用 → CallRecord[]
  ├─ KCOV：包住逻辑 op
  └─ 写 calls.jsonl / kcov.jsonl

trace daemon
  ├─ HMDFS/NFS BPF event（comm = horcrux-cli）
  ├─ GlusterFS FUSE uprobe（ctl.pid + unique）
  └─ 每轮 drain；async 事件丢弃并计数

Go helper
  ├─ HorcruxCallMatcher：event + CallRecord → DAGVertex
  ├─ ExtractPairsBaseline
  └─ ComputeFeedbackBaseline

report
  ├─ coverage.csv
  ├─ dag.csv
  ├─ feedback_state.jsonl
  └─ summary.json
```

### 3.1 独立目录结构

HorcruxSourceCode 拷走后必须能独立构建/运行，不依赖 Monarch 的
`src/prog`、`src/tools`、`src/executor`：

```text
HorcruxSourceCode/
  feedback/                  # Python：session/calls/kcov/ucov/tracer/report
  dag_baseline/              # 独立 Go module
    go.mod
    baseline_dag.go
    baseline_glusterfs.go
    cmd/horcrux-dag/
  native/
    bpf/
      hmdfs/
        vmlinux.h
        hmdfs_trace.bpf.c
      glusterfs_nfs/
        vmlinux.h
        glusterfs_trace.bpf.c
        glusterfs_trace.h
        nfs_trace.bpf.c
        nfs_trace.h
    trace/                   # standalone tracer daemon + loader
    cov/                     # Horcrux 用户态 remote KCOV collector
    ucov/                    # GlusterFS 侧 libucov.so（已就绪则只校验）
    Makefile
  bin/                       # 可选预编译 horcrux-dag / horcrux-trace
```

两个 `vmlinux.h` **必须分别搬、不能合并**：

```text
src/tools/vmlinux.h              -> native/bpf/hmdfs/vmlinux.h
src/tools/glusterfs/vmlinux.h    -> native/bpf/glusterfs_nfs/vmlinux.h
```

- HMDFS 用第一个；
- GlusterFS/NFS 共用第二个；
- 两个头文件来自不同内核 BTF，混用会读错结构体布局；
- 编译时分别使用 `-Inative/bpf/hmdfs` 和
  `-Inative/bpf/glusterfs_nfs`；
- `vmlinux.h` 是编译期；BPF 加载时仍需要目标机的
  `/sys/kernel/btf/vmlinux`。

`horcrux-trace` 第一版保持和现有 tracer 一致的动态链接：

```text
libbpf.so
libelf.so
libz.so
```

当前测试机已验证可用，不列为阻塞风险；换机器时用 `ldd` 和
`/sys/kernel/btf/vmlinux` 检查。`horcrux-dag` 用
`CGO_ENABLED=0` 静态 Go 二进制。

`src/prog/dag_baseline.go`、`src/tools/horcrux-*` 不再作为运行时方案；
`Monarch-master-back` 只作为 baseline parity 的开发期 reference。

### 3.2 覆盖采集的独立边界

分支覆盖也不能依赖 Monarch `src/executor`：

| 覆盖来源 | 实现 | 独立位置 |
|---|---|---|
| HMDFS/NFS client KCOV | Python ioctl/mmap | `feedback/kcov.py` |
| NFS server remote KCOV | 自带 C helper | `native/cov/horcrux-cov-server` |
| GlusterFS client/server ucov | Python shm/FIFO + `libucov.so` | `feedback/ucov.py`、`native/ucov/` |

NFS server 的 `nfssvc.c` remote hooks 和 GlusterFS 的 `libucov.so` 属于文件
系统环境，已经具备；Horcrux 侧的 `horcrux-cov-server` 和 Python ucov
shm/FIFO 对端均已实现，Linux build/smoke pending。

#### Client KCOV

纯 Python，不链接 libbpf/libelf/zlib：

```text
KCOV_INIT_TRACE
mmap
KCOV_ENABLE(TRACE_PC)
  actual op
KCOV_DISABLE
read PCs
```

只依赖：

```text
CONFIG_KCOV=y
/sys/kernel/debug/kcov
root 权限
已插桩的 HMDFS/NFS 内核代码（built-in 或 module）
```

#### NFS server remote KCOV

`native/cov/horcrux-cov-server` 只使用 kcov ioctl/mmap，不依赖 libbpf；
可以用 `gcc -static` 构建：

```text
100 个 kcov fd
KCOV_REMOTE_ENABLE(0x30 + i)
轮开始：enable + zero
轮末：disable + collect
```

#### GlusterFS ucov

这是唯一需要外部二进制/库的覆盖链路：

- `libucov.so` 随包提供或要求预装；
- GlusterFS client/brick 必须已经用
  `-fsanitize-coverage=trace-pc` 和 `__ucov_start` 插桩；
- `native/ucov/bootstrap.py` 在 GlusterFS 启动前创建 210 个 server area、
  16 个 client area、`/root/areas`、`/root/areas-collect` 和
  `/root/horcrux-ucov-pool.json`；
- `native/ucov/broker.py` 在 glusterd 前启动，持有 `/root/areas` 和
  `/root/areas-collect` 的 fd，并写入 210 个 server shmid；
- `feedback/ucov.py` 只 attach 池、清零/collect，并维护
  `/root/areas-collect` 回到 `/root/areas` 的回收线程；
- server 进程设 `UCOV_ROLE=server`；每个 FUSE mount 用
  `UCOV_SPEC_SHMS` 接收 16 个 client shmid，`UCOV_SPEC_FIFO` 只保留为
  兼容身份/fallback；
- `libucov.so` 必须 preload 到 `glusterfs`/`glusterfsd`。

只拷 Horcrux 不能给未插桩的 GlusterFS 产生 ucov 覆盖；这一点必须在
报告中写清楚。

## 4. Horcrux 操作模型

当前 Horcrux 不是 shell 命令：

```text
Execute_Program.run()
  -> Fuzzer.runTest()
     -> Eris.do_workload()
        -> Eris.workloads[op]
           -> do_create/do_write/do_read/do_rename/...
              -> os.open / os.write / os.read / os.rename / os.unlink ...
```

日志里的 `COMMAND: os.open(...)` 只是日志文本，不是 `subprocess`。
但一个逻辑 op 通常对应多个 syscall：

| 逻辑 op | 实际 os.* 调用 | HMDFS 事件（典型） |
|---|---|---|
| `create` | `open(O_CREAT)` + `close` | CREATE、FILE_OPEN、LOOKUP、RELEASE |
| `append` / `overwrite` / `truncate-overwrite` | `open` + 可选 `lseek` + `write*` + 可选 `fsync` + `close` | LOOKUP、FILE_OPEN、WRITE、FSYNC、RELEASE |
| `read` | `open` + `read*` + `close` | LOOKUP、FILE_OPEN、READ、RELEASE |
| `readdir` | `os.listdir`（内部 `openat` + `getdents64` + `close`） | LOOKUP、DIR_OPEN、ITERATE、RELEASE |
| `rename` | `os.rename` | RENAME、LOOKUP |
| `delete` | `os.unlink` | UNLINK、LOOKUP |
| `mkdir` / `rmdir` | `os.mkdir` / `os.rmdir` | MKDIR/RMDIR、LOOKUP |
| `chmod` | `os.chmod` | SETATTR、LOOKUP |
| `symlink` / `hardlink` | `os.symlink` / `os.link` | SYMLINK/LINK、LOOKUP |

> HMDFS profile 不包含 `symlink`/`hardlink`；表中这一行只对
> NFS/GlusterFS 生效。

因此：

- `OpRecord.start/end` 只用于覆盖率和逻辑分组；
- DAG 必须使用 **CallRecord** 的时间窗；
- 不能把 `append` 当成一个 syscall 名去匹配事件。

## 5. 数据结构

```python
@dataclass(frozen=True)
class OpRecord:
    schema_version: int
    op_id: int
    round_id: int
    client: int
    op: str                 # append/read/rename/readdir/...
    start_ns: int
    end_ns: int
    calls: tuple["CallRecord", ...]


@dataclass(frozen=True)
class CallRecord:
    seq: int
    op_id: int
    client: int
    pid: int
    api_name: str           # os.open / os.write / os.listdir
    call_name: str          # canonical: open/write/getdents64
    path: str
    path2: str              # rename new、link target/linkpath
    fd: int                 # open 返回；read/write/close 用它反查 path
    flags: int              # os.open 的 flags；非 open 为 0
    start_ns: int
    end_ns: int
    ret: int
    fd_derived: bool = False  # read/write/fsync/close 的 path 来自 fd


@dataclass
class CoverageSample:
    round_id: int
    client: int             # -1 for server
    source: str             # kcov | ucov-client | ucov-server | kcov-server
    pcs: tuple[int, ...]
    truncated: bool = False


@dataclass(frozen=True)
class FsMdEntry:
    """DAG 只需要这三项；一致性检查仍用完整的 FileMeta。"""
    ino: int
    mode: int
    size: int


@dataclass
class TraceEvent:
    pid: int
    prog_idx: int
    func_id: int
    ts_ns: int
    entry_ts_ns: int
    ret: int
    ino: int
    entry_ino: int
    off: int
    size: int
    mode: int
    path: str | None = None
    path2: str | None = None
    xattr: str | None = None
    truncated: int = 0
    nodeid: int = 0         # GlusterFS 诊断字段


@dataclass
class DAGVertexRecord:
    func_id: int
    call_name: str          # canonical，不是 os.*
    path: str               # 已归一化
    old_path: str
    ret_bucket: int
    stime_ns: int
    etime_ns: int
    ino: int
    prog_idx: int
    is_dir: bool
    off: int
    size: int
```

### 5.1 canonical 名字

`api_name` 用于采集/匹配/调试；`call_name` 是填给 `DAGVertex` 的
canonical 名：

| os.* | canonical |
|---|---|
| `os.open` | `open` |
| `os.write` | `write` |
| `os.read` | `read` |
| `os.close` | `close` |
| `os.fsync` | `fsync` |
| `os.rename` / `os.replace` | `rename` |
| `os.unlink` / `os.remove` | `unlink` |
| `os.mkdir` | `mkdir` |
| `os.rmdir` | `rmdir` |
| `os.chmod` | `chmod` |
| `os.stat` | `stat` |
| `os.symlink` | `symlink` |
| `os.link` | `link` |
| `os.readlink` | `readlink` |
| `os.getxattr` | `getxattr` |
| `os.setxattr` | `setxattr` |
| `os.listdir` | `open` + `getdents64` + `close` |

`call_name` 不是为了强行套 `BuildVertices`，而是因为
`DAGVertex.CallName` 会被 `isOffsetCall`、`DagPairToVariant` 等下游使用；
`api_name` 可以保留 `os.*`，方便调试。

## 6. os.* CallRecorder

### 6.1 采集方式

第一版在 child 里用 wrapper / monkey-patch 包住实际使用的 `os.*`：

```text
os.open, os.write, os.read, os.close, os.fsync,
os.rename, os.unlink, os.mkdir, os.rmdir, os.chmod,
os.stat, os.symlink, os.link, os.readlink, os.listdir,
os.getxattr, os.setxattr（可选，record_ctime_size 时）
```

记录内容：

- `api_name`、`call_name`、`path/path2`、`fd`、`flags`；
- `start_ns`、`end_ns`、`ret`；
- `op_id`、`client`、`pid`；
- path 接受 `str`/`bytes`/PathLike，统一转成 filesystem 文字路径。

### 6.2 过滤规则

- 只在 `OpRecord` 活跃期间记录；
- 只记录 path 在 mount/TOP 下的调用；
- `logging` 的 `os.open/os.write` 不在 mount 下，必须过滤；
- `os.urandom` 不产生文件事件，忽略。

### 6.3 fd 与路径

- `os.open` 记录返回 fd，并建立 `fd -> path`；
- `os.write/read/fsync/close` 用 fd 反查 path；
- `close` 后从 fd map 删除；
- `os.rename` 记录 `path`（old）和 `path2`（new）；
- `os.link/symlink` 记录 linkpath/target；
- `os.stat` 记录 path。

### 6.4 特殊 API

- `os.listdir`：合成三条 CallRecord：
  `open(path=dir)`、`getdents64(path=dir)`、`close(path=dir)`，
  三条都标 `api_name=os.listdir`，共用同一个 start/end；`getdents64`
  的 `ret` 记录返回条目数；如果目录路径解析产生 LOOKUP，允许归到
  `open` 这条合成 call；
- `os.scandir` / `os.walk`：第一版不纳入 DAG，或给 iterator 加代理；
  不要只记录外层调用；
- `os.path.getsize/exists/isdir`：内部走 `os.stat`，由 `os.stat`
  wrapper 覆盖；
- 多个 `os.write/read`：每次调用一条 CallRecord，不能合并；`read`
  的 `ret` 记录返回字节数；
- `os.open` flags：
  - `O_CREAT` → 可产生 CREATE + FILE_OPEN；
  - `O_DIRECTORY` → DIR_OPEN；
  - 普通 open → FILE_OPEN；
  - 所有 path-resolving call 都可能额外产生 LOOKUP；
  - `open(O_TRUNC)` 触发的 SETATTR **不映射到 open**，按 EIFuzz 的
    `funcMatchesCall` 规则会被丢弃；如果要纳入，需要把 truncate 作为
    独立 CallRecord。

### 6.5 失败处理

- syscall/`os.*` 抛异常也要记录 `ret=-errno`；
- `prctl` 失败要报错或禁用该轮反馈采集；
- CallRecorder 自身失败不能静默吞掉：写入 diag，子进程在该轮边界以
  非零退出，父进程按 aborted 丢弃该轮，不能提交缺 call 的 DAG。

### 6.6 为什么不做 syscall 层

当前 Horcrux 的文件操作都走 Python `os.*`，os.* 层足够，且能直接拿到
路径和 fd。syscall tracer 只作为后续备选：如果发现 `os.listdir`、
`os.scandir`、`shutil` 或子进程内部的 hidden syscall 漏得多，再上
`raw_syscalls` BPF。

## 7. 事件源与 comm

### 7.1 HMDFS

- BPF kprobe/kretprobe，func 0–14；
- `hmdfs_trace_comm_ok()` 参数化，目标 `horcrux-cli`；
- child 在第一次 op 前 `prctl(PR_SET_NAME, "horcrux-cli")`；
- setattr 的 `ATTR_SIZE` 使用 Linux 6.6 的 `1u << 3`；EIFuzz、Monarch
  和 Horcrux 三臂统一修正（旧 `1 << 10` 会让 truncate `off` 恒为 0）；
- `args[3] = bpf_get_current_pid_tgid()`；
- `writepage`（func 15）第一版排除；
- 每轮 start 前 drain 上一轮残留。

### 7.2 NFS

- client BPF kprobe/kretprobe，func 0–14 + 16–20；
- `nfs_filter_comm` 目标 `horcrux-cli`；
- `args[0] = bpf_get_current_pid_tgid()`；
- NFS server 只做 remote KCOV，不进入 DAG。

### 7.3 GlusterFS

- 不使用 comm：uprobe 在 `glusterfs` 进程，所有 mount 的 comm 都是
  `glusterfs`，没有区分度；
- ctl event 的 `finh->pid` 是原始 FUSE 请求者 pid；
- ctl/path event 都带 `gpid`（FUSE 进程 tgid）；path event 没有 client
  pid，用 `(gpid, unique)` 关联 ctl；nodeid 映射用 `(gpid, nodeid)`；
- wire size：ctl 48B、path 1208B（`gpid` 追加在末尾）；
- final JSON 保留 client `pid`，并额外输出 `gpid` 便于诊断；
- 归属链：

```text
ctl.pid = finh->pid -> Horcrux client pid
(gpid, unique) -> ctl
(gpid, nodeid) -> path fallback
round 时间窗 -> 轮次
```

### 7.4 哪些事件需要 child comm

| 事件源 | 要 child 设 comm? | 说明 |
|---|---|---|
| HMDFS BPF kprobe/kretprobe（func 0–14） | 是 | 过滤目标 `horcrux-cli` |
| HMDFS writepage（func 15，perf） | 否（第一版排除） | perf tracepoint 无 comm 过滤，事件在 kworker |
| NFS client BPF kprobe/kretprobe | 是 | 过滤目标 `horcrux-cli` |
| NFS server remote KCOV | 否 | 没有 trace event |
| GlusterFS FUSE uprobe | 否 | uprobe 在 `glusterfs` 进程，pid 来自 `finh->pid` |
| HMDFS agent | 否 | 只做连接/socket/sysfs，不跑数据路径；启动时最多少量 getattr |
| mount traversal / restore / 其他后台进程 | 否 | 保持非匹配，继续被过滤 |
| oracle / recheck | 否 | trace 已停或 comm 不匹配 |

`horcrux-cli` 为 11 字节，低于 `TASK_COMM_LEN` 的 15 字节上限。
过滤条件同时要求 `comm[11] == 0`，避免 `horcrux-cliX` 被误接收。
`prctl` 失败要报错或禁用该轮反馈采集。

### 7.5 异步事件

- HMDFS writepage、NFS writeback 可能在 kworker 中执行，pid 不是 client；
- 第一版不尝试归属，也不让它们进入 `hb/cc/pairBits`；
- 在 event → vertex 之前按 `func_id` 和/或 pid 过滤；
- 过滤数量写到 `dag.json.diag.async_events`；
- 后续如果要和 EIFuzz raw pairBits 严格对齐，再单独开
  “include async” 口径。

### 7.6 agent 与 ring buffer

- local3 agent 只做连接、socket 传递、sysfs cmd 读写；
- 它不跑 HMDFS 数据路径，启动/恢复时 `stat(mountpoint)` 最多少量
  `getattr`；
- 真正会进 ring buffer 的噪声是 mount-time traversal、restore/rsync、
  其他非 client 进程；
- comm 过滤是第一层，round 边界 drain 是第二层；
- 记录 ring buffer drop 计数；drop > 0 只记 diag/单独统计，不使一致性
  通过的轮次失效（与 EIFuzz/Monarch 一致）。

## 8. HorcruxCallMatcher

### 8.1 为什么单独做

`BuildVertices` 的 `call.Meta.Name` 是 syzkaller 的“一个 Call 一个
syscall”模型；Horcrux 的 `os.*` 是上层 API，一个 op 可能多 syscall。
强行映射会脆，而且 `os.listdir` 这种内部 `openat/getdents64/close`
根本无法用单个 `Call.Meta.Name` 表达。

因此：

- 不构造 syzkaller `Prog`；
- 不直接用 `BuildVertices` 做 Horcrux 匹配；
- 用 Horcrux 自己的 API/事件映射表；
- 只复用 `DAGVertex` 和 baseline pair/hash 语义（见 §9）。

### 8.2 API → event 映射

| Horcrux API | 允许的 DFS 事件（HMDFS/NFS/GlusterFS 同名 func） |
|---|---|
| `open`（O_CREAT） | CREATE、FILE_OPEN、LOOKUP |
| `open`（O_DIRECTORY） | DIR_OPEN、LOOKUP |
| `open`（普通） | FILE_OPEN、LOOKUP |
| `write` | WRITE |
| `read` | READ |
| `fsync` | FSYNC |
| `close` | RELEASE |
| `rename` | RENAME、LOOKUP |
| `unlink` | UNLINK、LOOKUP |
| `mkdir` | MKDIR、LOOKUP |
| `rmdir` | RMDIR、LOOKUP |
| `chmod` | SETATTR、LOOKUP |
| `stat` | GETATTR、LOOKUP |
| `symlink` | SYMLINK、LOOKUP |
| `link` | LINK、LOOKUP |
| `readlink` | READLINK、LOOKUP |
| `getxattr` | GETXATTR、LOOKUP |
| `setxattr` | SETXATTR、LOOKUP |
| `listdir.open` | DIR_OPEN、LOOKUP |
| `listdir.getdents64` | ITERATE |
| `listdir.close` | RELEASE |

> HMDFS profile 不包含 `symlink`/`link`；表中 `symlink`/`link` 两行只对
> NFS/GlusterFS 生效。

`LOOKUP` 是路径解析产生的通用事件，所以大多数 path-resolving 操作都要
允许它。

### 8.3 匹配步骤

对每个 HMDFS/NFS/GlusterFS 事件：

```text
1. 找同 client/pid 的 CallRecord
2. API/event 映射表必须允许该 func_id
3. event 窗口 [entry_ts, timestamp] 在 call 窗口 ± mfTolNs 内（默认 60000 ns）
4. 多个候选选距离最近、start 更晚的 call
5. 失败记 diag
```

diag：

```text
MatchFailNoCall
MatchFailNoFunc
MatchFailTime
PathEmpty
PathTruncated
PathEscape
async_events
```

### 8.4 路径解析

- `open/mkdir/rmdir/unlink/stat/listdir`：call.path；
- `write/read/fsync/close`：fd → 之前 open 的 path，标记
  `fd_derived=true`；DAG 按事件时刻的 rename timeline 重写到当时路径；
- `rename`：path / path2；
- `link/symlink`：按 baseline `glusterfsLinkVertexPaths` /
  `glusterfsSymlinkVertexPaths` 的角色填，不能只填 linkpath：
  - `link(old, new)`：`Path = new`（linkpath），`OldPath = old`（source）；
  - `symlink(target, linkpath)`：`Path = linkpath`，
    `OldPath = canonical target`；
  - `ExtractPairsBaseline` 的 GlusterFS/NFS role path 依赖这两个字段；
- `lookup`：先把 `call.path` 当作完整路径，再用 `parent ino/child ino`
  在 `fsMd[client]` 里反查这次 lookup 实际看到的分量；只有反查结果能和
  `call.path` 对上才采用，对不上就回退整段 `call.path`。
  - HMDFS：ino 只在同一 client 内有效；远程视图和 owning node 的 ino
    不同，不能跨 client 合并。
  - NFS：顶层 lookup 的 parent 是 `testdir_ino`；根目录不在 fsMd。
  - GlusterFS：直接使用事件 `Path/Path2`，不靠 ino。
- `listdir`：path=dir；
- GlusterFS：优先使用事件自带 `Path/Path2`（FUSE 已经做过路径归一化），
  `CallRecord.path` 只用于时间窗和参数校验；
- writepage：第一版排除。

### 8.5 DAGVertex 字段

- `FuncID`：event.func_id；
- `CallName`：canonical；
- `Path/OldPath`：上面的路径规则；
- `RetBucket`：`bucketizeRet` 规则；
- `Stime/Etime`：event 自己的窗口；entry 状态丢失时回退 call 窗口；
- `Ino`：entry-inode 函数用 `EntryIno`，其他用 `event.ino`；HMDFS/NFS
  的 ino 是 node-local，GlusterFS 为 0；
- `ProgIdx`：pid → client；
- `IsDir`：分两步。
  1. 普通事件先算
     `v.IsDir = eventIsDir(ev, nodeType[v.Path])`；`eventIsDir` 的顺序是：
     `ev.Mode != 0` 时用 `S_IFMT == S_IFDIR`；`ev.Mode == 0` 时用
     `funcDefaultIsDir(ev.FuncID)`；仍未知才用 `nodeType[v.Path]`；路径不在
     表里为 false。
  2. GlusterFS/NFS 的 `FuncSymlink` 再覆盖：
     `if d, ok := nodeType[v.OldPath]; ok { v.IsDir = d } else { v.IsDir = false }`。
     `v.Path` 是 linkpath，`v.OldPath` 是 canonical target；target 为空、
     缺失、或逃出 test root 时为 false。`nodeType` 对 symlink 目标项使用
     `lstat` 的 `S_IFMT`，所以 symlink-to-directory 仍然是 false；target
     在本轮结束前被删除也按 post-exec 缺失处理。HMDFS profile 没有
     symlink，不适用。
- `Off/Size`：event 值；GlusterFS offset 调用用全局 post-exec fsMd 的
  `pathSize[path]`，缺失为 0。

`fsMd` 建表语义必须和 baseline 一致：

- `inoToPathByNode[client][ino]`：per-client first-wins，每个 ino 只保留
  第一次见到的路径；
- `inoToPath[ino]`：全局 first-wins，仅作 node-local 查不到时的兜底；
- `nodeType[path]`：全局 last-wins，后面的 client 会覆盖前面的值；
- `pathSize[path]`：全局 last-wins，只有一张表，不是每 client 一张。

`FsMdEntry.ino` 建表时使用 baseline 的 `inoKey`：

```go
inoKey(ino) = ino & 0xFFFFFFFF
```

lookup 的 parent 用 `event.ino`，child 用 `event.entry_ino`，查表前同样
mask；`DAGVertex.Ino` 仍按上面的 entry-inode 规则取，`inoKey` 只用于
fsMd 反查表。

NFS root seed 也必须走 `inoKey`，对应 baseline `dag.go:281-290`：

```go
if nfs && testdirIno != 0 {
    rootIno := inoKey(testdirIno)
    for idx := range ps {
        if inoToPathByNode[idx] == nil {
            inoToPathByNode[idx] = make(map[uint64]string)
        }
        inoToPathByNode[idx][rootIno] = "."
    }
    inoToPath[rootIno] = "."
    nodeType["."] = true
}
```

- `testdir_ino` 不能直接用完整值建表；
- 每个 client 的 `inoToPathByNode` 都要 seed `"."`；
- 全局 `inoToPath` 和 `nodeType["."]` 也要 seed。

GFS offset 的 `Size` 按 baseline 这样实现：

```go
pathSize := make(map[string]uint64)
for _, idx := range clientOrder { // client 0..n
    for path, entry := range fsMd[idx] {
        pathSize[path] = entry.size // 同一个 path 后写覆盖先写
    }
}

...

if glusterfs && isOffsetFunc(v.FuncID) && isOffsetCall(v.CallName) {
    v.Size = pathSize[v.Path] // 缺失时零值 0
}
```

- 不要为每个 client 单独建 size 表；
- 不要用事件所属 client 的 snapshot 作为 `Size` 的主语义；
- 只统计一致性通过的 round 时，GFS regular file 的 size 已经跨 client
  比较过，所以 per-client 取值与全局表等价；但代码按全局表实现；
- baseline 的遍历范围是全部 `fsMds`（server 先、client 后）；GFS 默认
  `LFSBased=false`，server fsMd 为空。如果以后采集服务端 fsMd，要按同样
  顺序并入全局表，不要只建 client 表。

Horcrux builder 放在 `HorcruxSourceCode/dag_baseline` 的 Go 包中；需要把
`bucketizeRet`、`eventIsDir`、`vertexIno` 等规则作为 baseline-compatible
helper 一起移植，不能依赖 Monarch 未导出函数。

### 8.6 Path Canonicalization

Python `CallRecorder` 只记录原始绝对路径；路径归一化统一放在 Go
`HorcruxCallMatcher`，输入里带每个 client 的 `mount_root`：

```json
{
  "dfs": "hmdfs",
  "mount_roots": {
    "0": "/mnt/hmdfs/100/non_account",
    "1": "/mnt/hmdfs/101/non_account",
    "2": "/mnt/hmdfs/102/non_account"
  },
  "calls": [],
  "events": []
}
```

完整输入还包含 §8.7 的 `fs_md` / `testdir_ino`。

**HMDFS 的 root 不是 TOP**：

```text
--mounts /mnt/hmdfs/100/non_account/merge_view
mount_root = /mnt/hmdfs/100/non_account
相对路径 = merge_view/...
```

NFS/GlusterFS 的 root 是 fuzzer 的 TOP，不是 OS 挂载根：

```text
# OS mount root: /mnt/nfsA
--mounts /mnt/nfsA/test_dfs_fuzzer
mount_root = /mnt/nfsA/test_dfs_fuzzer
相对路径 = ...

# OS mount root: /mnt/gfsA
--mounts /mnt/gfsA/test_dfs_fuzzer
mount_root = /mnt/gfsA/test_dfs_fuzzer
相对路径 = ...
```

规则：

1. 按 `client/prog_idx` 选对应 `mount_root`；
2. 绝对路径在 root 下才 strip；root 本身、`root/`、root 外绝对路径
   都直接丢弃并记 `PathEscape`，不能把开头的 `/` 去掉后伪造树内路径；
3. 相对路径用 POSIX 规则处理 `/`、`.`、`..`；归一化后为 `.` 也视为
   root 本身，丢弃并记 `PathEscape`；
4. `..` 归一化后如果逃出 root，丢弃并记 `PathEscape`；
5. HMDFS 确保结果带 `merge_view/`，但不要重复加；
6. NFS/GlusterFS 保持相对路径，不补 `merge_view`；
7. rename 后维护 timeline；fd 类调用（read/write/fsync/close）带
   `fd_derived=true`，按事件时刻的 rename timeline 重写到当时路径；
8. link/symlink：linkpath 必须 strip；
   - `link` 的 `OldPath` 是 existing source，按普通路径 strip；
   - `symlink` 的 `OldPath` 是 target：relative target 以 linkpath 父目录
     为基准解析；absolute target 在当前/已知 mount root 下 strip 成相对
     路径；无法归一化、逃出 root、或 canonical 为空时 `OldPath=""`，
     不要保留绝对字符串；
9. lookup：`call.path` 为主；fsMd ino 只做分量消歧；失败回退
   `call.path`；
10. GlusterFS 事件自带 `Path/Path2` 时优先使用，但仍要做同样的
    root/normalize 检查；
11. fsMd 的 key 也走同一套 normalize（namespace 映射见 §8.7）；建表前
    跳过 `"."`；HMDFS 根用 `hmdfsRootMergeIno = 6`，NFS 根用
    `testdir_ino`，GlusterFS 不需要根 inode；
12. fsMd 是每 client 的 raw snapshot 投影，不能先做一致性 canonical；
    HMDFS 保留 raw conflict 名，NFS 过滤 `.nfs*`。

**禁止**：

```text
DAGVertex.Path / OldPath 出现 /mnt/...
HMDFS 路径缺少 merge_view/
NFS/GlusterFS 路径多出 merge_view/
```

baseline DAG 不使用 `Persistence_dir`/persist bit，但路径归一化仍然必须
做；`DepthBucketOf`、`DepthBucketOfGlusterFS` 都依赖相对路径。

### 8.7 fsMd（snapshot）输入与三个 FS 的用法

Horcrux 的 `snapshots` 就是 baseline 的 `fsMd`：每轮结束后每个 client 的
post-exec 文件树。它首先服务 Horcrux 自己的一致性检查；DAG 是第二个消费者，
只取 `{ino, mode, size}` 投影，不重复实现一致性策略。

命名和职责：

- `oracle_generic.check_round()` 返回 raw snapshots；`compare_all()` 在比较时
  临时 canonicalize HMDFS、filter NFS `.nfs*`，不回写 raw；
- DAG 输入是 raw snapshot 的投影：HMDFS 保留 conflict 名，NFS 过滤
  `.nfs*`，GlusterFS 原样；
- Go helper 不调用 `CanonicalizeFsMd`、不做 `MdCmp`，也不参与一致性判断。

每个条目只需要：

```python
FsMdEntry(ino, mode, size)
```

`oracle_generic.FileMeta` 增加 `ino: int = 0`，`_make_meta()` 填
`st.st_ino`；symlink 用 `lstat` 的 inode。DAG 投影的 `size` 对普通文件取
`st.st_size`；Horcrux 目前把 symlink 的 size 归一化成 target 长度，这只是
一致性口径，GFS offset `Size` 只对普通文件生效，不影响 DAG。

| | HMDFS | NFS | GlusterFS |
|---|---|---|---|
| fsMd 来源 | merge_view post-exec raw | test root post-exec raw | per-run cwd post-exec raw |
| 路径主来源 | `call.path` + ino 消歧 | `call.path` + ino 消歧 | 事件 `Path/Path2` |
| `ino` | `lookup` parent/child；`writepage`（v1 排除） | `lookup` parent/child | 不用（事件 ino 为 0） |
| `mode` | `nodeType` 的 `IsDir` fallback | `nodeType` 的 `IsDir` fallback；rename/link 的 negative lookup 判 old/new 侧；symlink 目标类型 | `nodeType` 的 `IsDir` fallback；symlink 目标类型 |
| `size` | 不用，`v.Size = event.Size` | 不用，`v.Size = event.Size` | offset 调用查全局 `pathSize[path]`（§8.5），缺失 0 |
| 根 | 不在 fsMd；`hmdfsRootMergeIno = 6` sentinel | 不在 fsMd；`testdir_ino` seed `"."` | 不需要 |
| 特殊 | raw conflict 名 | 过滤 `.nfs*` | 原样 |

**snapshot 路径 namespace**：

`oracle_generic.snapshot(mount=TOP)` 返回的 key 都相对 TOP，不带 mount
root。DAG 建表前统一用 `normalizeDagPath` 转成 baseline 路径：

| DFS | call `mount_root` | snapshot TOP | raw snapshot key | DAG fsMd key |
|---|---|---|---|---|
| HMDFS | `merge_view` 的父目录 | `merge_view` | `a/b` | `merge_view/a/b` |
| NFS | fuzzer `--mounts`（TOP） | fuzzer `--mounts`（TOP） | `a/b` | `a/b` |
| GlusterFS | fuzzer `--mounts`（TOP） | fuzzer `--mounts`（TOP） | `a/b` | `a/b` |

NFS/GlusterFS 的 OS 挂载根可能是 `/mnt/nfsA`、`/mnt/gfsA`，但 fuzzer 的
`--mounts` 和 snapshot TOP 是 `/mnt/nfsA/test_dfs_fuzzer`、
`/mnt/gfsA/test_dfs_fuzzer`；不能用 OS 挂载根当 TOP。

- HMDFS：`NormalizeMergeViewPath` 加 `merge_view/`，不要重复加；
- NFS：`normalizeNfsPath` 去 `./`、`/`；
- GlusterFS：`normalizeGlusterfsPath` 去 `./`、`/`、`eifuzz_root/`、
  `dfs-<pid>-<iter>/`；FUSE 事件里的 TOP 前缀（默认 `test_dfs_fuzzer/`）
  由 tracer 的 `--glusterfs-trace-root` 在进入 DAG 前剥掉，Go helper
  不重复处理。

这里的 key 必须来自 `check_round()` 返回的 raw `snaps`；`compare_all()` 内的
`canonicalize_hmdfs()` / `filter_nfs()` 只是临时比较副本，不回写 raw，也不能
作为 DAG 输入。HMDFS conflict 名在 DAG 里保持 raw。

**根和 `"."`**：baseline 的 `write_dir_info` 不写根目录，Horcrux 的
`snapshot()` 默认带 `"."`。DAG 建表前必须跳过 `"."`，否则 HMDFS 的根会
变成 `merge_view/.`，破坏 `hmdfsRootMergeIno = 6` 的判断。

NFS 的根用单独的 `testdir_ino`，入表/seed 规则见 §8.5；来源是：

- 优先 `snapshot[0]["."].ino`（TOP 的 inode）；
- `skip_root=True` 或 `"."` 缺失时，用 `os.stat(TOP).st_ino`；
- 当前三个 NFS mount 共享同一个 export/TOP，root inode 相同，单个
  `testdir_ino` 足够；可以断言三个 client 的根 inode 一致，不一致记 diag；
- 如果以后每个 client 的 TOP 不同，再改成 per-client map。

不要把 snapshot 的 `"."` 拿去建 DAG 路径；它只作为 `testdir_ino` 的来源之一。

**输入投影**：

```json
{
  "fs_md": {
    "0": {"a/b": {"ino": 123, "mode": 33188, "size": 4096}}
  },
  "testdir_ino": 456
}
```

- `fs_md` 每个 client 一份，key 相对 TOP；Go 里仍用 `normalizeDagPath`
  转成 baseline 路径；
- Python finalize 负责投影：去掉 `"."`，NFS 过滤 `.nfs*`，HMDFS 保留
  conflict 名，GlusterFS 原样；
- `testdir_ino` 只给 NFS：优先 `snapshot[0]["."].ino`，没有 `"."` 时用
  `os.stat(TOP).st_ino`；当前三个 mount 共享同一 export/TOP，单个值足够。
  如果以后每个 client 的 TOP 不同，改成 per-client map。HMDFS/GlusterFS
  传 0。

**为什么 HMDFS DAG 用 raw conflict 名**：

- `_conflict_devN` / `_remote_directory` 是 merge_view 里内核可见的真实条目；
- canonical 是一致性比较的逻辑视图，而且有损（原文件优先、否则最小 dev，
  其他副本会丢）；
- DAG 用 canonical 会丢冲突副本的 `ino -> path` 映射，甚至把不同物理条目
  折成同一路径；
- DAG 路径不回流生成器，不需要逻辑 namespace；这一点和
  `Monarch-master/src/syz-fuzzer/proc.go` 里“DAG intentionally use RAW
  fsMds”的注释一致，`Monarch-master-back` 的行为相同。

## 9. baseline DAG pair 语义

Horcrux 是统计基线，主口径固定为 **`Monarch-master-back`**，不是当前
EIFuzz/`Monarch-master` 的 feedback 版本。Go helper 的输入是：

```json
{
  "schema_version": 1,
  "dfs": "hmdfs",
  "mount_roots": {"0": "...", "1": "...", "2": "..."},
  "fs_md": {
    "0": {"a/b": {"ino": 123, "mode": 33188, "size": 4096}}
  },
  "testdir_ino": 0,
  "calls": [],
  "events": []
}
```

`fs_md` 是 §8.7 的 DAG 投影，不是一致性检查的 canonical 副本；
`testdir_ino` 仅 NFS 非 0。先做 Path Canonicalization（包括 `fs_md` 的
key），再构造 `DAGVertex`，最后调用：

```go
hb, cc := dagbaseline.ExtractPairsBaseline(dfs, vertices, diag)
bits, sched := dagbaseline.ComputeFeedbackBaseline(hb, cc, diag)
```

输出：

```json
{
  "vertices": 10,
  "hb_pairs": 5,
  "cc_pairs": 3,
  "pair_hashes": [],
  "sched_bit": 0,
  "diag": {}
}
```

baseline 具体规则：

- `ExtractPairsBaseline(dfsName string, ...)`：
  - HMDFS：legacy `ExtractPairs`（`determinePathRel`，不使用
    profile role-path）；
  - GlusterFS/NFS：`extractPairsGlusterFS`（role paths +
    `DepthBucketOfGlusterFS`）。
- `ComputeFeedbackBaseline`：
  - 不接收 `hmcfg`；
  - `hashPair` 不读取 `Persistence_dir`；
  - persistence 固定 false；
  - 返回 `pairBits []uint32` 和 `schedBit uint32`。
- 不使用 `ExtractPairsFor(profile)` / `ComputeFeedback(hmcfg)`；
- 不建 coverage board、不生成 DCT、不做 directed。

### 9.1 baseline 与 EIFuzz/current 的区别

| 项目 | `Monarch-master-back`（Horcrux 主口径） | `Monarch-master`/EIFuzz |
|---|---|---|
| DAG 用途 | 只算统计，不反馈 | corpus/triage/board/DCT |
| 入口 | `ExtractPairsFor(dfsName)` | `ExtractPairsFor(profile)` |
| HMDFS 配对 | legacy `ExtractPairs` | profile/role-path |
| GlusterFS/NFS | `extractPairsGlusterFS` | profile-aware |
| `ComputeFeedback` | `(hb, cc, diag)` | `(hb, cc, hmcfg, diag)` |
| persist 特征 | false | HMDFS 读取 `Persistence_dir` |
| GlusterFS depth | `DepthBucketOfGlusterFS` | 当前 profile 逻辑 |
| GFS offset `Size` | post-exec `fsMds` 的 `pathSize` | `hmcfg.FileTree` 的 size |
| symlink `IsDir` | `eventIsDir` + `nodeType[OldPath]` | `pathTypeBefore`/FileTree + `nodeType` fallback |

所以同一个 `DAGVertex` 在两版下可能得到不同的 `pair_hash`。Horcrux 的
`dag.csv`/`summary.json` 必须记录：

```text
dag_semantics = monarch-back
```

禁止把 `Monarch-master`/EIFuzz 的 pair hash 和 Horcrux 的混合比较。

### 9.2 实现位置

baseline 代码放在 Horcrux 自带 Go module：

```text
HorcruxSourceCode/dag_baseline/
  baseline_dag.go
  baseline_glusterfs.go
  cmd/horcrux-dag/
```

不依赖 Monarch `src/prog`。`Monarch-master-back` 只作为 parity reference：

- 同一批 `DAGVertex` 分别喂给 back 的
  `ExtractPairsFor`/`ComputeFeedback` 和 Horcrux 的 baseline helper；
- 比较 `hb_pairs/cc_pairs/pair_hashes/sched_bit`、`RelHist`、
  `RetHist`、`PairBitsUnique`；
- 全部一致才算 baseline 兼容。

`pair_hashes` 是每个 pair 的 32-bit hash，不是 bitmap；
`pair_hashes_new/total` 用全局 unique hash set；`sched_new` 表示
`sched_bit` 首次出现，`sched_total` 是 distinct `sched_bit` 数。空 DAG
按 monarch-back 语义仍返回 FNV basis，因此第一次空 DAG 也会产生一个
`sched_new=1`；EIFuzz 只在 `pairBits>0` 时设置 schedule bit，二者不要
混用。`pair_bits`/`dag_pos` 这类未定义指标不要写进 CSV。

baseline pair 级过滤仍生效：

- 无路径关系不产生 pair；
- CC 至少一侧是 modifier；
- HB 的 A 侧必须是成功的 modifier；
- GlusterFS/NFS 的 rename/link/symlink 使用 baseline role paths。

## 10. 分支覆盖

实现不依赖 `src/executor`：KCOV 直接使用 ioctl/mmap；ucov 使用
`native/ucov/bootstrap.py` 创建的池，shm/FIFO 协议来自 `userspace-kcov.c`。

### 10.1 Client KCOV

实现：`HorcruxSourceCode/feedback/kcov.py`。纯 Python，无 native
依赖。每个 child 在逻辑 op 内：

```text
KCOV_INIT_TRACE
KCOV_ENABLE(TRACE_PC)
  Eris.do_workload 的实际 func(self, opRands)
KCOV_DISABLE（finally）
read PCs
```

前置条件：

- `CONFIG_KCOV=y`，`/sys/kernel/debug/kcov` 可访问；
- HMDFS/NFS 内核代码已插桩（built-in 或 module）；
- 至少一个 PC 能符号化到对应镜像/模块。

如果内核代码没有插桩，`cli` 只能代表 VFS 覆盖，报告中标记
`coverage_scope=vfs`，不能和 EIFuzz 的 DFS 覆盖直接比较。

如果 KCOV 打开/enable/read 失败，`clientN.kcov.jsonl` 会写
`available:false` 和 `error`；session 记 diag 并跳过该样本，不会把它
当成真实零覆盖。buffer 满时 `truncated:true` 也记 diag；native NFS
collector 使用同样的 `max_pcs = area_size - 1` 边界。

NFS/HMDFS 的 client KCOV 窗口只统计 workload 的 DFS 路径：在本地
bookkeeping/噪声操作周围用可重入的 `KCOV_DISABLE`/`KCOV_ENABLE`
暂停采样（不改变原 syscall、日志或调用记录内容），包括：

- `invoke_logs-clientN.log` 的打开/写入/flush（KCOV-aware logging handler）；
- `clientN.calls.jsonl` 的打开、记录写入和 flush/close（CallRecorder）；
- `do_create`/`do_write` 内的 `os.urandom()`；
- workload 内的 `time.sleep()`（op delay）；
- CallRecorder wrapper 的路径解析/JSON/getpid 等后置 bookkeeping。

挂载点上的 `os.open/write/close/stat/unlink/mkdir/rmdir/rename/symlink/link/chmod`
以及 `shutil.rmtree/scandir` 等仍处于 KCOV 启用窗口。GlusterFS 没有
active `KcovSampler`，这些 suspend 调用为 no-op；因口径改变，旧的
NFS/HMDFS run-dir 不应与新口径结果混用。

### 10.2 NFS server remote KCOV

实现：`HorcruxSourceCode/native/cov/horcrux-cov-server`，只使用
kcov ioctl/mmap，不依赖 libbpf；`native/Makefile` 的 `cov` target 带
`-pthread`。内核侧的 `nfssvc.c` remote hooks 已经就绪。

`struct kcov_remote_arg` 必须是 24 字节（`handles[0]`），
`KCOV_REMOTE_ENABLE` 为 `0x40186366`；写成 `handles[1]` 会变成 32 字节
`0x40206366`，内核返回 `ENOTTY`。collector 里有 static assert 固定这两点。

**每个 handle 一个 owner 线程（关键约束）**：Linux KCOV 要求同一 task
同一时刻只能启用一个 remote kcov（`t->kcov != NULL` 返回 `EBUSY`），
`KCOV_DISABLE` 也必须由 enable 它的同一线程调用。因此 100 个 handle
`0x30..0x93` 分别由 100 个 pthread 各自 `KCOV_REMOTE_ENABLE`/`KCOV_DISABLE`，
不能在一个线程里循环 enable 100 个 fd。`ready` 只有 `ready:true,
protocol:1, enabled_handles:100` 才有效，partial enable 是失败而不是 warning。

模式与生命周期：

```text
单次/调试：horcrux-cov-server --out <server.kcov.jsonl> [--ready <file>]
常驻：    horcrux-cov-server --daemon --socket <path> --ready <file>
             [--pid-file <file>]
```

- 常驻 daemon 由 `run_nfs_campaign.py` 在第一个 segment 之前启动，跨所有
  segment/fuzzer 重启/recovery 保持运行，直到 campaign 退出才 `STOP`；
  fuzzer 通过 `--server-cov-socket` 连接，每轮发送 `RESET`，`end_exec`
  发送 `COLLECT <round_id> <out_path>` 后由 daemon 原子写
  `server.kcov.jsonl` 并清零，期间不关闭/重建 KCOV fd；这样 8 个 nfsd
  线程在 oracle 结束后进入 `svc_recv()` 时始终处于已注册 handle 的状态。
- socket 行协议：`RESET`、`COLLECT <round_id> <path>`（第二个空格后的
  整行剩余部分作为路径，支持空格）、`STOP`；一个连接 EOF 只断开客户端，
  daemon 继续 accept。连接断开/信号/父进程死亡时 owner 线程先
  `KCOV_DISABLE`，再移除 socket/pid 文件。
- 独立运行 `dfsFuzzer.py` 时由 `FeedbackSession` 拥有一个 session 级
  daemon（在 startup check 之前启动，close 时停止）；它没有 campaign 级
  跨 segment 生命周期，首次预热可能仍漏极少量开头 RPC，不能和 campaign
  模式混为一谈。
- 本轮 `COLLECT` 输出 100 行（无数据时 `pcs:[]`），保留 raw PCs、真实
  `round_id`；不在 C 侧做 dedup，`srv_pcs` 语义不变。`RESET` 是两遍清零
  的 best-effort 窗口边界，不是与内核 `kcov_move_area` 的原子同步。

注意：

- handle 是 per nfsd thread，不是 per client；
- `srv_new` 是本轮所有 nfsd 请求增量；
- 100 个 handle 只覆盖前 100 个 nfsd 线程；
- KCOV buffer 满时 `count` 饱和，`CoverageSample.truncated=true`；
- `nfsd_kcov_idx` 单调递增，重启后可能耗尽；
- collector enable 完 100 个 handle 后才写 `round_dir/server_cov.ready`
  （JSON 带 `enabled_handles:100`、`protocol:1`）；Python 未等到 ready
  或 `enabled_handles != 100` 时不能把 `srv_new/srv_total=0` 当成真实零覆盖；
- 2026-12-22 实测旧单线程 collector 只启用了 1 个 handle（`0x30`），
  其余 7 个 nfsd 线程完全未采集；旧 NFS run-dir 不可作为修复后的基线
  续跑，必须使用新 run-dir；
- NFS tracer 退出前汇总 per-CPU `nfs_drop_count`，写
  `trace.stats.json`；读取失败时写 `available:false` 和错误原因，Python
  记 diag，不能把读取失败当成真的零 drop；tracer 已 ready 但 stats 文件
  缺失时也记 diag，未 ready 时保持安静，避免启动失败噪声；drop>0 也记
  diag，但 drop 只是观测信号，不使一致性通过的轮次失效（与
  EIFuzz/Monarch 一致）。
- GlusterFS tracer 最小 stats：`horcrux-trace-gfs --stats` 写
  `merged/final_events/dropped/missing_d/r/s/drop_*/out_of_root/...`；
  Python 只对 `dropped` 和 `missing_*` 记 diag。该最小版不包含 BPF ring
  reserve 失败；需要完整覆盖时再增加 per-CPU ring drop map。

### 10.3 GlusterFS ucov

实现：`HorcruxSourceCode/native/ucov/`（Horcrux copy + `bootstrap.py` +
`broker.py`）+ `HorcruxSourceCode/feedback/ucov.py`。池在 GlusterFS 启动前
由 bootstrap 创建；broker 在 glusterd 前持有 server FIFO；fuzzer 只 attach，
不再每轮 `shmget` 或写 FIFO。

角色（`UCOV_ROLE`）：

```text
server（glusterd/brick）: /root/areas + /root/areas-collect，210 个 unspec area
client（FUSE，unset/其他）: UCOV_SPEC_SHMS 的 16 个 spec area
```

Client 侧：

1. `bootstrap.py` 创建 16 个 client area；
2. `setup_glusterfs.py` 从 pool JSON 取 16 个 shmid，mount 时传入
   `UCOV_SPEC_SHMS`；
3. libucov 在 `__ucov_start` 里优先解析这个环境变量，直接 `shmat` 16 个
   area；没有该变量时回退 `UCOV_SPEC_FIFO`；
4. child 从 pool JSON 取 `pool.client[client]`，把 `[2]` 设成自己的 pid；
5. `__ucov_start(finh->pid)` 按 `[2]` 找到 area，`__ucov_stop` 把
   thread-local 覆盖并入；
6. child 在 `finally` 读取 area、写 `clientN.ucov.jsonl`、detach。

GlusterFS 口径说明：client 只计上述 userspace ucov，不把 client 子进程
自己的内核 KCOV 混入对应 EIFuzz/Monarch 的 `in_userspace=1` 口径；
NFS/HMDFS 仍保留 client KCOV。旧 GFS run-dir 的 `feedback_state.jsonl`
不能在新口径下续跑。

Server 侧：

- bootstrap 创建 210 个 unspec area；
- `broker.py` 在 glusterd 前打开 `/root/areas` 和 `/root/areas-collect`，
  向 `/root/areas` 写入 210 个 shmid，并保持 fd 打开；
- brick 线程通过 `__setup_unspec_area` 领取，退出时把 shmid 写回
  `/root/areas-collect`；
- `UcovServer` 的 drain 线程把 collect 队列中的 shmid 重新写回
  `/root/areas`；
- 轮开始清零；`end_exec` 在 oracle 之前先做 100ms drain，再 union 为
  `server.ucov.jsonl`；
- 不能按 client 归属时只报 `srv_new/srv_total`。

FIFO 是 pipe，不是持久文件；所有 fd 关闭后未读数据会丢。因此 server
必须由 broker 持有，client 不再依赖预填 FIFO。池缺失/损坏时 GlusterFS
feedback 直接失败（`RuntimeError`），不会以 0 覆盖
继续。完整设计、部署和 verify 见 `docs/horcrux-review-findings.md` §3.7 和
`HorcruxSourceCode/native/ucov/README.md`。

### 10.4 指标口径

```text
coverage.csv:
iteration, cli_new, cli_total, srv_new, srv_total, cli_pcs, srv_pcs
```

- `cli_*`：NFS/HMDFS 为 child task 的内核 KCOV；GlusterFS 为 userspace
  ucov（`in_userspace=1` 口径，client 子进程不启用 KCOV，session 忽略
  任何 `*.kcov.jsonl`）；
- `srv_*`：NFS remote KCOV / GlusterFS ucov server；
- HMDFS 没有独立 server 流时 `srv_*` 为空，使用 `cli/combined`；
- 报告注明 `c`、`s` 或 `cs` 口径，不能混用；
- 所有 coverage 指标只统计一致性通过的 round；bug round 不写
  `coverage.csv`，也不进 `summary.json`。

## 11. 每轮生命周期

```text
begin_round:
  drain 上一轮残留
  GlusterFS ucov client/server area zero（只清零，不重建）
  启动 trace collector，等 round_dir/trace.ready
  NFS campaign daemon（跨 segment 常驻）RESET，等 round_dir/server_cov.ready
  collector 未 ready 或 enabled_handles != 100：记 diag，本轮 feedback 不提交
  记录 round_id / client pid / comm

child:
  prctl(horcrux-cli)
  OpRecord + CallRecorder
  NFS/HMDFS：KCOV_ENABLE（child 自己执行，parent 不能代做）
  GlusterFS：不启用 KCOV，只用 UcovClient（userspace ucov）
  os.* 操作
  NFS/HMDFS：KCOV_DISABLE（finally）
  写临时 calls/kcov 或 ucov 数据（finalize 才提交）

end_exec:
  join children
  sleep(trace_drain_ms)                 # 默认 100ms，只等 workload 尾部
  检查 trace/server collector 是否已提前退出  # 退出则本轮 unavailable
  停止/排空 trace
  NFS daemon COLLECT（读 raw PCs、清零、写临时文件） # 不停止 daemon
  GlusterFS ucov collect               # 先放临时区，不提交
  GlusterFS ucov client area reset

oracle:
  Horcrux 一致性检查（check_round，含 retry/settle）
  if inconsistent:
    保存 bug artifact（种子、snapshot/diff、executor 输出、日志）
    丢弃本轮所有临时 calls / coverage samples / trace events
    不调用 DAG helper
    return

finalize_round:
  提交 coverage samples
  构造 fs_md 投影（跳过 "."，NFS 过滤 .nfs*）
  HorcruxCallMatcher → DAGVertex
  ExtractPairsBaseline / ComputeFeedbackBaseline
  写 coverage.csv / dag.csv / raw
```

`restore/recheck` 不采集。下一轮 `begin_round` 必须先 drain 上一轮
metadata/restore 残留，否则会污染当前轮或占满 ring buffer。

**统计门控**：

- coverage 在 `end_exec` 只进临时区，必须等一致性检查通过再 commit；
  Python KCOV、native NFS remote KCOV、ucov client/server 全部走同一 gate；
- `finish_round(passed=True)` 若发现 `exec_ended=False`（调用方漏了
  `end_exec`），直接丢弃该轮并记 `end_exec missing`；不在 oracle 之后补采，
  避免把 oracle 覆盖提交；
- 不一致 round 不写 `coverage.csv`/`dag.csv`，不保留临时 calls /
  `events.jsonl` / `vertices.jsonl` / `dag.json`，也不计入任何分母；
- bug artifact 只保存复现材料（种子、snapshot/diff、executor 原始输出、
  agent log/dmesg），和 Monarch/EIFuzz 的 `saveCsanBug` 对齐；
- `check_round` 重试按最终结果算：最终 pass 正常统计，最终 fail 整轮按
  bug 处理，不把中间重试的 coverage 混进来；
- 单轮生命周期错误不能杀主循环：`begin_round`/`end_exec`/`discard_round`/
  `finish_round` 的目录、daemon、ucov 和报告阶段都 best-effort 记 diag；
- 输入不完整时按输入粒度容错：损坏的 calls/events JSONL 跳过 DAG；
  单个非法 `pcs` 只跳过该样本，其他 client/server 样本仍可提交
  coverage（与 EIFuzz/Monarch 的 per-client merge 一致）；DAG helper
  非对象/失败跳过 dag.csv；启动阶段的反馈根目录不可用仍然 fail-fast；
- trace/server collector 启动未 ready，或 `end_exec` 发现它在 workload
  中提前退出时，该轮 feedback 整体丢弃；ready 状态和 diag 追加到
  `<feedback_root>/collector_failures.jsonl`，避免“0 覆盖但现场丢失”。

## 12. 输出

```text
coverage.csv:
iteration, cli_new, cli_total, srv_new, srv_total, cli_pcs, srv_pcs

dag.csv:
iteration, dag_semantics, events, vertices, hb_pairs, cc_pairs,
pair_hashes, pair_hashes_new, pair_hashes_total,
sched_new, sched_total

summary.json:
dag_semantics, coverage_cli_total, coverage_srv_total,
dag_vertices_total, dag_hb_total, dag_cc_total,
dag_pair_hashes_total, dag_sched_total,
trace_ready_failures, server_cov_ready_failures,
iterations, rounds_executed

feedback_state.jsonl:
meta / round / progress / coverage / dag records; append-only state used by
--resume-feedback and close-time CSV reconcile

manager.log（feedback 根目录；默认与 run_dir 相同）:
2026/12/11 13:00:10 executed 123, cliCover 1234, srvCover 0,
dagPairs 4567, dagSched 89, dagVertices 456, dagHB 789, dagCC 321, bugs 4
```

### Resume 前提：run-dir 和 feedback root

| 目录 | 内容 | 作用 |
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
- 最省事：两个目录都用上次的值；上次没单独设 `--feedback-dir` 时，只传
  原来的 `--run-dir` 即可。

`--resume-feedback` 的 CLI 前提：

- 必须同时有 `--collect-feedback`；
- 必须显式给 `--run-dir` 或 `--feedback-dir`；
- 上次用 `--feedback-keep summary` 时，继续带 `--feedback-keep summary` 和
  `--dag-bin`。

resume 前确认 `feedback_state.jsonl` 存在且非空。同一个 run-dir resume 会覆盖
`config.json`/`seed_tree.json`/`summary.json`；run-dir 下的 `driver.log` 和
`consistency.csv`/`diagnostics.csv`（文件非空时）会追加，feedback root 下的
`manager.log`、`coverage.csv`/`dag.csv`、`feedback_state.jsonl`、
`feedback_diags.jsonl`（有诊断时）也会追加。旧 config/seed_tree/summary 先备份。

state 会校验 `--dfs-type` 和 `--mounts` 列表（顺序和 TOP 字符串都一致；
不一致会直接失败）。build/volume 不会自动校验，需人工保证。

`feedback_state.jsonl` 记录成功反馈轮的**新增** PC / pair hash / sched bit、
round/progress 计数、DAG 累计值，以及重建 `coverage.csv`/`dag.csv` 所需的
每轮样本数（`cli_pcs`/`srv_pcs`/`events`）和该轮完整 DAG hash 列表
（`row_pair_hashes`）。它独立于 raw round，所以 `--feedback-keep summary`
删除 raw 后仍然可以 resume。

提交顺序是 **state -> CSV**：state 先落盘，CSV 后写。正常 `close()` 会用
journal 对 `coverage.csv`/`dag.csv` 做一次 reconcile；如果崩溃发生在两者
之间，下次 resume 会根据 journal 中比 CSV 新的行自动补写缺失的 CSV 行。
缺失行位于 CSV 中间时按 iteration 排序原子重写 CSV。CSV 中出现 state 还没
有的更高 iteration 时，resume 直接报错，不会静默混入无法由累计状态解释的
行。损坏或被截断的 UTF-8 尾行按 partial append 处理，不会让 resume 变成
traceback。

崩溃重启时，要完整接续就复用同一个 `--run-dir` 和 `--feedback-dir`；只续
反馈统计至少要复用同一个 feedback root。加 `--resume-feedback` 后，fuzzer
从 `next_round` 继续，`coverage.csv`/`dag.csv` 的 iteration 继续，
`manager.log` 的 `executed`/`bugs` 也继续累计。feedback 根目录已有 state、
CSV、日志或 raw round 时，未传 `--resume-feedback` 会拒绝启动，避免新旧 run
混写；新 campaign 请换新目录。resume 后 `--max-iterations` 从最后一个已
journal 的 round 继续；该 round 之后、崩溃之前的纯 pre-execution skip 不会
记录，所以边界可能略有偏差。`--duration` 是本次进程的时长，不累计；
不传 `--seed` 会按当前时间生成新 seed。resume 只恢复反馈统计，不恢复
command map、RNG、corpus 或搜索轨迹；崩溃后仍需先恢复 mount/TOP/ucov。

### Resume 约束

- **同一套插桩 build / volume（人工保证）**：coverage PC 是地址空间相关的。
  resume 必须使用同一套 DFS / `libucov` / FUSE / `horcrux-dag` build，以及
  同一个 GlusterFS volume。重建或换 volume 后请使用新的 feedback root；DAG
  pair hash 是语义 hash，但生成它的 helper 版本也应对应。
- **feedback 采集参数**：resume 时保留原来的 `--dag-bin`、trace/FUSE 等参数；
  否则新轮次的 coverage/DAG 会缺，累计统计却看起来还在增长。
- **state append 失败**：如果 `feedback_state.jsonl` 停止增长，feedback 会
  降级，coverage/DAG CSV 可能也不再写。检查 `driver.log` 和
  `feedback_diags.jsonl`，修复磁盘/权限后重启并 `--resume-feedback`。
- **in-flight round**：crash 正好发生在某轮 state append 期间时，该轮可能
  没有 coverage/DAG 记录；raw round 可能保留在 `feedback/round-*`，当前
  resume 不会自动 re-ingest。
- **旧 journal**：d5f4ea9 格式缺 `cli_pcs`/`srv_pcs`/`events`，d46d0e3
  格式缺 `row_pair_hashes`；累计统计可以恢复。d46d0e3 的 coverage 行可以补，
  DAG 行不会补；d5f4ea9 两类都不补。
- **单写者**：同一个 feedback root 不要同时跑两个 fuzzer；当前没有锁文件。

完整操作步骤和 Resume Checklist 见
`HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md` 的 11.3 节；
72h 自动分段/恢复 campaign 见
`HorcruxSourceCode/restore/GLUSTERFS_CAMPAIGN.md`。

新 journal 的 DAG 记录同时保存该轮完整 `row_pair_hashes`，重放 `dag.csv` 时
`pair_hashes` 列与原始 helper 输出一致；旧格式记录没有该字段，不会补对应
CSV 行。journal 因此会额外保存每轮 DAG hash 列表，1 万轮规模通常可接受。

`feedback_state.jsonl` 是 append-only journal，没有 compaction；长时间运行会
持续增长，归档时连同 feedback 根目录一起保留即可。

`manager.log` 由 `FeedbackSession` 的后台线程按
`--feedback-stats-interval-sec`（默认 10 秒）追加累计统计，是 EIFuzz
`syz-manager.log` 周期 stats 的对应物；`dag.csv` 则是 EIFuzz `dag.log`
中逐轮 DAG 明细的结构化版本。`executed` 表示跑到 `end_exec` 的 workload
轮次，包含 aborted/oracle-error 轮，但不包含执行前的 skip；`summary.json`
的 `rounds_executed` 与它一致，`iterations` 则是循环尝试次数（包含 skip）。
日志线程只读内存计数，写失败会停止、立即在 `driver.log` 打警告，并在
`close()` 时把诊断写入 feedback 根目录的 `feedback_diags.jsonl`；
`close()` 还会停线程并补写最后一行。`--feedback-stats-interval-sec` 默认
10 秒，0 关闭周期输出，正数最小 0.1 秒。`dag.csv` 只在配置了 `--dag-bin`
时产生；`--dag-bin` 会在启动时解析并校验可执行性。

`cli_total/srv_total` 是历史累计 distinct PCS，`cli_new/srv_new` 是本轮
新增，`cli_pcs/srv_pcs` 是本轮样本数。summary 的 `dag_vertices_total`/
`dag_hb_total`/`dag_cc_total` 是成功提交 DAG 行的轮次累加。

`dag_semantics` 固定为 `monarch-back`；如果以后增加 EIFuzz 兼容模式，
必须单独标记，不能和历史数据混在同一列。

`coverage.csv` 中某轮的 `cli_new/cli_total` 或 `srv_new/srv_total` 为 0
时，可能表示该轮确实没有新覆盖/覆盖样本为空，也可能表示该
client/server 的 JSONL 全部缺失或损坏。后一种情况需查看
`dag.json.diag.collector`；coverage 按 per-sample 容错，坏样本不会
阻断其他 client/server 的合法样本。

raw：

```text
feedback/<round>/
  client0.calls.jsonl
  client0.kcov.jsonl
  client0.ucov.jsonl        # GlusterFS
  client1.calls.jsonl
  client1.kcov.jsonl
  client1.ucov.jsonl        # GlusterFS
  client2.calls.jsonl
  client2.kcov.jsonl
  client2.ucov.jsonl        # GlusterFS
  server.ucov.jsonl
  server.kcov.jsonl
  trace.ready
  server_cov.ready
  trace.stats.json
  fs_md.json
  events.jsonl
  vertices.jsonl
  dag.json
```

`<feedback_root>/collector_failures.jsonl` 另外保存 trace/server collector
未 ready 或运行中提前退出的 round 状态与 diag。
`<feedback_root>/feedback_diags.jsonl` 保存 close 阶段未能写入
`dag.json` 的诊断（例如 manager.log 写失败、线程停止失败）。

`--feedback-keep summary` 在 `coverage.csv`、`dag.csv` 和 DAG helper 全部
成功提交后删除对应的 `feedback/round-*`，只保留 CSV、`manager.log`、
`collector_failures.jsonl`、`feedback_diags.jsonl`；统计提交阶段任一步
失败（例如 DAG helper 失败）都保留该轮 raw 并在
`dag.json.diag.collector` / diag 中说明原因（summary 模式在 CLI 层会直接
拒绝缺少 `--dag-bin`）。该保留规则适用于通过一致性检查并进入反馈处理的
轮次；collector 未 ready、`end_exec` 缺失、不一致或 bug 轮次仍按原有
逻辑丢弃/保存复现材料，并记录在 `collector_failures.jsonl` /
`diagnostics.csv`。默认 `--feedback-keep raw`。
`--feedback-stats-interval-sec 0` 关闭 `manager.log` 周期输出。

`clientN.kcov.jsonl` 每个 op 一条记录，不能只存 round union。
`fs_md.json` 是 DAG 投影输入（每 client `{ino, mode, size}`）。
async 事件不进入 `dag.csv`/`summary.json` 的 pair 统计，只在
`dag.json.diag.async_events` 记录数量。

只有一致性通过的 round 才写 `feedback/<round>/` 和这些 CSV；不一致 round
只写 `bugs/<bug_id>/` 的复现材料，不生成 coverage/DAG/trace raw。

## 13. 实施清单

> 本节保留为设计时的实施清单；代码已落，Linux 端到端 smoke 前不逐项勾选。
> 当前实现状态以 §1.1 和 §2 为准。

### P0：模型和 no-op session

- [ ] `feedback/model.py`：`OpRecord`、`CallRecord`、`TraceEvent`、
  `CoverageSample`、`FsMdEntry`、`DAGVertexRecord` + `schema_version`。
- [ ] `feedback/session.py`：begin/end/finalize/close，默认 no-op。
- [ ] CLI/config：`--collect-feedback`、`--feedback-dir`、
  `--trace-bin`、`--dag-bin`、`--trace-drain-ms`。
- [ ] `dfsFuzzer.py` 接入 session；关闭时行为不变。
- [ ] 单测：no-op、JSON round-trip、空 CSV。

### P1：os.* CallRecorder

- [ ] wrapper/monkey-patch `os.*`，只在 active op 记录。
- [ ] canonical 映射、fd→path、listdir 展开。
- [ ] mount/TOP path 过滤，排除 logging。
- [ ] `prctl(horcrux-cli)`，失败处理。
- [ ] `oracle_generic.FileMeta` 加 `ino: int = 0`，`_make_meta()` 填
  `st.st_ino`（symlink 用 lstat）；一致性比较忽略 `ino`。
- [ ] 单测：create/append/read/rename/listdir、logging 不污染、snapshot
  ino 正确。

### P2：分支覆盖

- [ ] 验证 `/sys/kernel/debug/kcov`、`CONFIG_KCOV`。
- [ ] 验证 HMDFS/NFS 内核代码已插桩（built-in 或 module）；至少一个 PC
  能符号化到对应镜像/模块。
- [ ] `feedback/kcov.py`：open/init/mmap/enable/disable/read。
- [ ] `Eris.do_workload()` 只包住实际 op，`finally` disable。
- [ ] `native/cov/horcrux-cov-server`：NFS 100 个 remote handle；
  轮开始 enable+zero，轮末 disable+collect；不依赖 libbpf，可静态构建。
  `nfssvc.c` 内核侧已就绪，这里只做用户态 collector。
- [ ] `feedback/ucov.py`：读取 bootstrap pool JSON、复用 16 个 client area、
  server collect + FIFO2 drain；不再每轮创建 shm/FIFO。
- [ ] `native/ucov/bootstrap.py`：210 server + 16 client area、三条 spec FIFO、
  pool JSON；在 glusterd/mount 之前运行。
- [ ] `native/ucov/broker.py`：持有 `/root/areas` 和 `/root/areas-collect`，
  在 glusterd 前启动；否则 server area 会因 FIFO close 而丢失。
- [ ] `UCOV_ROLE=server` 配置到 glusterd/brick；每个 FUSE mount 使用
  `UCOV_SPEC_SHMS`（`UCOV_SPEC_FIFO` 兼容）；见 `native/ucov/README.md`。
- [ ] 校验 `libucov.so` 已 preload 到 `glusterfs`/`glusterfsd`；
  镜像已插桩时只做运行时确认，不在 Horcrux 内重建。
- [ ] 确认 GlusterFS client/brick 已用 `-fsanitize-coverage` 和
  `__ucov_start` 插桩；未插桩时不能产生 ucov 覆盖。
- [ ] `coverage.csv`。
- [ ] smoke：HMDFS/NFS/GlusterFS 均能得到非空覆盖；内核代码未插桩时标记
  `coverage_scope=vfs`。
- [ ] 验证覆盖链路不依赖 `src/executor` 的运行时文件。

### P3：event tracer

- [ ] HMDFS 普通 BPF 事件用 `args[3]` 写 pid；writepage 第一版过滤。
- [ ] NFS 用 `args[0]` 写 pid。
- [ ] HMDFS/NFS filter 目标 `horcrux-cli`。
- [ ] GlusterFS ctl pid + path unique；final event 合并 ctl pid。
- [ ] `native/trace/horcrux-trace` daemon（HMDFS/NFS/GlusterFS）。
- [ ] `feedback/tracer.py`：pid + 时间窗过滤。
- [ ] async 事件过滤，diag 记 `async_events`。
- [ ] `trace-drain-ms` 排空同步事件。
- [ ] smoke：`/proc/<child>/comm` 为 `horcrux-cli`，事件带 pid，
  agent/mount traversal 不出现。

### P4：HorcruxCallMatcher / DAG

- [ ] `HorcruxCallMatcher`：API→event 表、时间窗、路径解析。
- [ ] `mount_roots` 输入，按 client 做 Path Canonicalization：
  strip root、POSIX normalize、HMDFS `merge_view/`、NFS/GlusterFS
  相对路径、拒绝 `..` escape。NFS/GFS 的 `mount_root` 是 fuzzer
  `--mounts`（`.../test_dfs_fuzzer`），不是 OS 挂载根。
- [ ] rename timeline + fd→path 更新；symlink/hardlink target 规则。
- [ ] `fs_md` 投影：每 client `{ino, mode, size}`，跳过 `"."`；
  HMDFS raw conflict、NFS 过滤 `.nfs*`、GlusterFS 原样。
- [ ] snapshot namespace：HMDFS `a/b` -> `merge_view/a/b`；NFS/GFS 保持
  `a/b`。输入必须是 `check_round()` 的 raw `snaps`，不是
  `canonicalize_hmdfs()` / `filter_nfs()` 的临时副本。
- [ ] `testdir_ino`：仅 NFS；优先 `snapshot[0]["."].ino`，没有时用
  `os.stat(TOP).st_ino`。三个 mount 共享 TOP 时单值即可，并断言三个根
  inode 一致；HMDFS/GFS 为 0。
- [ ] NFS root seed：`inoKey(testdir_ino)` 后写入每个 client 的
  `inoToPathByNode["."]`、全局 `inoToPath["."]`，并设置
  `nodeType["."] = true`。
- [ ] `fsMd` 建表：`inoToPathByNode` first-wins、全局 `inoToPath` first-wins
  兜底、`nodeType/pathSize` last-wins；HMDFS 根 sentinel 6。
- [ ] `inoKey(ino) = ino & 0xFFFFFFFF`：fsMd 建表和 lookup parent/child
  查表统一 mask。
- [ ] 单测：两个 client 同一 path 不同 size，确认全局 `pathSize` 后写覆盖
  先写；path 缺失时 GFS offset `Size = 0`。
- [ ] `DAGVertex` 字段：`CallName/RetBucket/IsDir/Ino/Off/Size`；
  GFS offset `Size` 查按 client 顺序构建的全局 `pathSize[path]`（缺失 0），
  GFS/NFS symlink `IsDir` 用 `nodeType[OldPath]`。
- [ ] `dag_baseline`：`ExtractPairsBaseline` /
  `ComputeFeedbackBaseline`。
- [ ] `dag.csv` 与 `pair_hashes` raw，记录
  `dag_semantics=monarch-back`。
- [ ] 单测：CREATE/WRITE/RENAME/LOOKUP、fd path、rename old/new、
  symlink target、跨 client 路径一致。
- [ ] 单测：GFS/NFS symlink target 为目录/文件/缺失/逃出 root，确认
  `IsDir` 和 pair target role type；linkpath role 恒为 file。
- [ ] matcher parity：和 `BuildVertices` 的简单合成 case 对比
  路径/ret/type/ino。
- [ ] baseline parity：和 `Monarch-master-back` 对比
  `hb/cc/pair_hashes/sched_bit/RelHist/RetHist`。
- [ ] 回放：已知 event 流验证 pair hashes/关系分布。

### P5：报告和长跑

- [ ] `feedback/report.py`：coverage/dag/summary/raw。
- [ ] `summary.json` 字段。
- [ ] 统计门控：一致性通过才 commit coverage + DAG；bug round 只写
  bug artifact，丢弃临时 calls/coverage/trace，不调用 DAG helper。
- [ ] 5 分钟 smoke：三个 DFS 各一次。
- [ ] 主口径与 `Monarch-master-back` 同树、同时长对比覆盖/DAG 曲线；
  EIFuzz/current 仅作参考口径。
- [ ] 测 instrumentation overhead；确认 Horcrux 时序未被明显改变。
- [ ] 现有 Python 测试保持通过（当前 115 tests，1 skipped）。

## 14. 验证重点

- `/proc/<child>/comm` 为 `horcrux-cli`；
- HMDFS/NFS 事件非空，agent/mount traversal 不出现；
- `os.listdir` 产生 `open/getdents64/close` 三条 CallRecord；
- 多次 `os.write/read` 每次都有独立 CallRecord；
- `os.rename` old/new 路径正确；
- 三个 client 的同一路径归一化后一致；HMDFS 带 `merge_view/`，
  NFS/GlusterFS 不带；
- `open -> rename -> write/read/stat` 使用 rename 后的路径；
- symlink 相对/绝对 target 处理一致，不逃出 mount root；无法归一化时
  `OldPath=""`；
- GFS/NFS symlink target 是目录 → `IsDir=true`；目标为文件、缺失、或
  逃出 root → false；
- symlink pair 的 target role type 与 `IsDir` 一致，linkpath role 恒为 file；
- `open` 的 flags 正确映射 CREATE/FILE_OPEN/DIR_OPEN；
- `lookup` 以 `call.path` 为主，ino 能消歧则采用，失败回退完整路径；
- `fs_md` 每 client 的 ino→path 正确；HMDFS 同一文件不同 client 的 ino
  不相等但不互相污染；snapshot ino 和 event parent/child ino 都按
  `ino & 0xFFFFFFFF` 建表/查表；
- HMDFS snapshot key `a/b` 归一化为 `merge_view/a/b`；NFS/GlusterFS 保持
  `a/b`；
- DAG 的 `fs_md` 来自 raw `snaps`，不是 `canonicalize_hmdfs()` /
  `filter_nfs()` 的临时副本；
- 建表跳过 `"."`；HMDFS 根 sentinel 6、NFS 根 testdir、GFS 不用根；
- NFS root seed 用 `inoKey(testdir_ino)`，写入每个 client 的
  `inoToPathByNode`、全局 `inoToPath`，并设置 `nodeType["."] = true`；
- NFS `testdir_ino` 来自 `snapshot[0]["."].ino` 或 `os.stat(TOP)`；
  三个 client 的 TOP root inode 一致；
- HMDFS raw conflict 名保留；NFS `.nfs*` 已过滤；
- `RetBucket`/`IsDir`/`Ino`/`Off/Size` 与规则一致；GFS offset `Size`
  来自全局 post-exec `pathSize`（缺失 0），GFS/NFS symlink `IsDir`
  来自 `nodeType[OldPath]`；
- 一致性失败的 round 不产生 coverage.csv/dag.csv，也不调用 DAG helper；
- ring buffer drop 计数为 0 或只记 diag（不使轮次失效）；
- KCOV 能符号化到对应 `vmlinux` 或内核模块；
- NFS server coverage 非空且按轮统计；`horcrux-cov-server` 可独立构建；
  `nfssvc.c` 内核侧已就绪；
- GlusterFS ucov client/server 非空；`libucov.so` 已 preload，已插桩
  GlusterFS 依赖已确认；
- `dag_semantics=monarch-back`，`hb/cc/pair_hashes/sched_bit` 与
  `Monarch-master-back` 的同一批 `DAGVertex` 结果一致；
- HMDFS 与 GlusterFS/NFS 分别使用正确的 `vmlinux.h` 构建。

## 15. 风险与待确认

- **KCOV 内核代码插桩**：HMDFS/NFS 可能是 built-in 或 module；
  `/sys/kernel/debug/kcov` 只能采到已插桩代码。当前环境已插桩；
  换内核/换镜像时需确认对应配置。未插桩时 `cli` 只是 VFS 覆盖。
- **NFS server 覆盖归属**：handle 是 per nfsd thread；`srv_new` 是本轮
  server 增量，不是 per-client。
- **nfsd handle 耗尽**：`nfsd_kcov_idx` 单调递增；nfsd 重启累计超过
  100 后 handle=0。
- **HMDFS server 覆盖**：没有独立 server program；只报 `cli/combined`，
  且 `combined` 要有同 task 证据。
- **GlusterFS server 覆盖**：ucov 能否按请求/client 归属取决于
  collector；不能归因时只报 `srv_total`。
- **GlusterFS ucov 接入**：`libucov.so` 和已插桩 GlusterFS 属于文件
  系统环境，已经就绪；Horcrux 侧负责 shm/FIFO、设置 `[2]=pid`、轮末
  collect。final event 没有 pid，tracer 要合并 ctl pid。
- **os.listdir/scandir**：`os.listdir` 第一版合成三条 CallRecord；
  `os.scandir/os.walk` 第一版不纳入 DAG，或加 iterator 代理。
- **logging 污染**：`self.log.info` 的 `os.write` 可能在 recorder 活跃
  期间发生；必须用 mount/TOP path 过滤。
- **xattr 调用**：如果启用 `record_ctime_size`，`os.getxattr/setxattr`
  也要记录；否则 GETXATTR/SETXATTR 事件会丢。
- **异步事件**：HMDFS writepage、NFS writeback 第一版直接过滤，不进入
  pairs；raw pairBits 与 EIFuzz include-async 口径不同，报告要注明。
- **DAG 版本混用**：当前 `Monarch-master` 的 `src/prog` 是
  EIFuzz/feedback 版本；Horcrux 主口径必须用 `dag_baseline` 的
  `Monarch-master-back` 语义。不要把两边的 `pair_hash` 混在一起。
- **HMDFS ino 是 node-local**：同一文件在 client 本地和远程视图的 ino
  不同；`fsMd` 必须按 client 查，不能合并成全局身份。远程视图的
  mode/nlink/symlink 类型也可能和 owning node 不一致。
- **fsMd 缺失/删除**：fsMd 是 post-exec；本轮删除的路径不在快照里，
  `nodeType` fallback 为 false，GlusterFS offset `Size` 为 0。这是
  baseline 行为，不能用当前值回填。
- **fsMd 全局映射**：`nodeType/pathSize` 是 last-wins，多个 client 的
  同名路径会互相覆盖；`pathSize` 只有一张表，不能按 client 单独建。
  `inoToPathByNode` 才是 per-client，不能把 `nodeType` 当成每个 client
  的视图。
- **`FileMeta.size` 的 symlink 口径**：Horcrux 对 symlink 存的是归一化
  target 长度，不是 `st_size`；DAG 的 GFS offset `Size` 只对普通文件
  生效，所以目前不冲突，但不能把它当成 baseline `StatMd.Size` 的严格
  等价。
- **fsMd 根和 conflict**：baseline fsMd 不含根；Horcrux snapshot 默认
  带 `"."`，DAG 建表要跳过。HMDFS DAG 用 raw conflict 名，一致性检查
  才 canonical；NFS `.nfs*` 在 DAG 视图里要过滤。
- **NFS `testdir_ino`**：必须是 fuzzer TOP（`/mnt/nfsA/test_dfs_fuzzer`）
  的 root inode，不是 OS 挂载根 `/mnt/nfsA` 的 inode；优先
  `snapshot[0]["."].ino`，缺失时 `os.stat(TOP)`。当前三个 mount 共享
  同一 export/TOP，单值即可。
- **symlink target 类型**：GFS/NFS 的 `IsDir` 用 post-exec fsMd 的
  `nodeType[OldPath]`，不是 event-time；target 在本轮结束前删除、
  symlink-to-directory、或逃出 root 都会得到 false。`OldPath` 无法
  归一化时必须置空，不能保留绝对路径，否则 target role path 和 type
  bit 都会偏。
- **统计门控**：只有一致 round 才提交 coverage/DAG；bug round 的
  coverage/trace 不落盘、不计数。Horcrux 不会像 Monarch 那样 `os.Exit`，
  所以这个 gate 必须显式实现，不能依赖进程退出。
- **路径解析**：`DAGVertex.Path` 必须是相对 namespace；绝对路径会让
  `DepthBucketOf` 全部偏掉。baseline 不使用 persist bit，但仍需要
  HMDFS `merge_view/...`、NFS/GlusterFS 相对路径。
- **mount root 选择**：HMDFS 的 root 是 `--mounts` 的父目录
  （`/mnt/hmdfs/100/non_account`），不是 TOP `merge_view`；
  NFS/GlusterFS 的 root 是 fuzzer `--mounts`，即 TOP
  （`/mnt/nfsA/test_dfs_fuzzer`、`/mnt/gfsA/test_dfs_fuzzer`），
  不是 OS 挂载根 `/mnt/nfsA`、`/mnt/gfsA`。root 本身、root 外绝对路径
  和 `..` escape 都要记 `PathEscape` 并丢弃事件。
- **两个 vmlinux.h**：HMDFS 用 `native/bpf/hmdfs/vmlinux.h`，
  GlusterFS/NFS 用 `native/bpf/glusterfs_nfs/vmlinux.h`；两者来自不同
  内核 BTF，不能合并或互换。
- **tracer 动态依赖**：`horcrux-trace` 默认动态链接
  `libbpf.so`/`libelf.so`/`libz.so`；当前测试机已验证可用，不阻塞；
  换机器需 `ldd` + `/sys/kernel/btf/vmlinux` 检查。
- **独立目录**：Horcrux 运行时不依赖 `src/prog`、`src/tools`、
  `src/executor`；这些只作为开发期 reference。
- **时间窗**：单机同 host 下 event/command 使用同一 monotonic clock，
  `tscoffs` 可全 0；不同时钟域必须校准。
- **GlusterFS 时间戳**：final event 的 `timestamp/entry_ts` 来自 tracer，
  必须和 CallRecord 的 monotonic 对齐；否则 FUSE 事件会整体偏移。
- **ring buffer**：drop 静默丢事件；必须记录 drop，drop > 0 只记
  diag/单独统计，不使一致性通过的轮次失效。
- **matcher 偏差**：HorcruxCallMatcher 不是 `BuildVertices`，路径/ret/
  type 规则要做 parity 和回放校准。
- **时序扰动**：KCOV/BPF 会改变 `confirm_period`；必须测 overhead，
  必要时 coverage 和 DAG 分两次跑。
- **内核镜像**：NFS server remote KCOV 依赖 nfsd hook；换镜像后先确认
  `kcov_remote_start` 命中 0x30..0x93。

## 16. 参考

- `docs/nfs-full-support-plan.md` §10.2（server feedback）
- `src/executor/executor_linux.h`（remote KCOV）
- `src/executor/executor.cc`（`write_server_output`）
- `src/executor/hmdfs_trace.bpf.c` / `nfs_trace.bpf.c` /
  `glusterfs_trace.bpf.c`
- `src/executor/hmdfs_trace.cc`（writepage args）
- `src/executor/glusterfs_trace.h`（ctl/final event 字段）
- `Monarch-master-back/src/prog/dag.go`（baseline `ExtractPairs` /
  `ExtractPairsFor` / `ComputeFeedback` / `hashPair`）
- `Monarch-master-back/src/prog/dag_glusterfs.go`（GlusterFS/NFS
  `extractPairsGlusterFS` / `DepthBucketOfGlusterFS`）
- `Monarch-master-back/src/prog/dag_nfs.go`（`lookupPathNFS` /
  `testdir_ino` / `nodeType` 存在性判断）
- `Monarch-master-back/src/prog/hmdfs_conflict.go`（`CanonicalizeFsMd`，
  仅一致性检查；DAG 不用）
- `Monarch-master-back/src/checker/conc-fs.go`（HMDFS canonical / NFS
  silly filter）
- `Monarch-master-back/src/syz-fuzzer/proc.go`（stats-only DAG）
- `src/prog/dag.go`（当前 EIFuzz/feedback 版本，仅参考，不作 Horcrux
  主口径）
- `src/syz-fuzzer/proc.go`（DAG 使用 raw fsMd 的注释）
- `src/tools/vmlinux.h`（HMDFS 用）
- `src/tools/glusterfs/vmlinux.h`（GlusterFS/NFS 用）
- `src/Makefile`（两个 `vmlinux.h` 与 `-lbpf -lz -lelf` 链接方式）
- `src/instrument/ucov/userspace-kcov.c`（`search_area(req_pid)`）
- `HorcruxSourceCode/dfsFuzzer.py`（`Eris.do_*` 的 os.* 调用）
- `HorcruxSourceCode/oracle_generic.py`（`FileMeta` / `_make_meta` /
  `snapshot` / `compare_all`）
- `HorcruxSourceCode/nfssvc.c`（NFS server 内核侧 remote KCOV hooks，
  已编译；不是 Horcrux 用户态 collector）
- `src/dfs-config/glusterfs/readme.md`（`__ucov_start(finh->pid)`）
