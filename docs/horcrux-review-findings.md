# Horcrux Feedback / DAG Review Findings (P0–P2)

> **Review snapshot（2026-12-03）**：本文记录当时的 review 状态；很多
> “IMPLEMENTED-NOT-BUILT” 项之后可能已经构建/修复。当前代码和测试是 source
> of truth，当前 runbook 见
> [`HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md`](../HorcruxSourceCode/restore/GLUSTERFS_MANUAL_SETUP.md)，
> feedback 语义见
> [`horcrux-feedback-measurement.md`](horcrux-feedback-measurement.md)，
> 文档索引见 [`README.md`](README.md)。

> Date: 2026-12-03
> Scope: Horcrux feedback collection, GlusterFS/HMDFS/NFS tracing, coverage
> (KCOV/ucov), DAG baseline port, and the GlusterFS single-host setup.
> Sources: three read-only reviews (Python, Go, native), follow-up VM checks,
> and the decisions made in this thread.
>
> Status labels:
> - **FIXED** — code/doc change is in the working tree and verified where
>   possible on Windows.
> - **IMPLEMENTED-NOT-BUILT** — code is in the Horcrux copy but has not been
>   compiled/deployed on the Linux VM.
> - **OPEN** — not fixed.
> - **DEFERRED** — acknowledged, intentionally out of the current batch.
> - **VERIFIED** — checked and found correct; no change needed.

---

## 0. One-line status

**P0-3 code is implemented, but not built/deployed/smoked.** P0-1 (workload
comm + exact HMDFS/NFS BPF filters), P0-2 (NFS remote KCOV 24-byte struct)
and P0-4 (GFS default BPF path) are also implemented; their Linux
rebuild/smoke are pending. P1-4 (`ATTR_SIZE`) is patched in EIFuzz,
baseline Monarch and Horcrux; its BPF rebuild/smoke is also pending. P1-1
adds `gpid` to the GFS ctl/path wire and keys; its tracer/three-mount smoke
is pending. The final P0-3 design
(§3.7) now exists in the Horcrux `libucov` copy, `bootstrap.py`,
`feedback/ucov.py`, `feedback/session.py` and `dfsFuzzer.py`: symmetric
client/server roles, per-client spec FIFOs, short-read/shmat hardening, pool
bootstrap, Python pool reuse, server FIFO2 drain/resend, and the bundled
P1-8/P1-11/P1-14 failure semantics. The first P1 batch — P1-5
(`fd_derived`), P1-6 (root-only generation + dual-path/escape defenses),
P1-7 (ns tolerance/buckets) and P1-16 (`.nfs` regex case) — is implemented;
Python tests pass and the Go packages cross-compile/vet, but Linux `go test`
execution and smoke remain. P1-9/P1-10/P1-13/P1-15 are also implemented:
best-effort session lifecycle with fail-closed metrics, a non-throwing
CallRecorder that aborts incomplete rounds, monarch-back sched metrics, and
feedback-dir validation; Python tests pass, Linux smoke pending. P1-12
adds per-round `trace.ready`/`server_cov.ready` and discards feedback when
a configured collector is not ready; native rebuild/smoke is pending.
P2 batch 1 (KCOV/ucov bounds and CallRecorder paths/returns) is implemented
and Python-tested; P2-2 is verified as already correct. P2 batch 2
(attribution, testdir inode, cumulative coverage totals, summary fields)
is implemented and Python-tested. P2 batch 3 (NFS drop stats, header
symbol, ucov/usp-gcc Makefile targets, GFS xattr JSON) is implemented;
native rebuild/smoke is pending. P2 batch 4 (HMDFS merge_view root
normalization, nil-Meta guards, dead compat removal) is implemented; Go
cross-build/vet/test compile pass, Linux `go test` pending. P2 batch 5
(GlusterFS brick-host docs, P2 status and measurement synchronization) is
implemented; docs-only, no build impact. Post-review hardening (KCOV
availability propagation, native KCOV truncation boundary, Makefile header
dependencies) is implemented; Python tests pass, native rebuild/smoke
pending. GFS minimal `trace.stats.json` (userspace counters only) is also
implemented; BPF ring-drop coverage remains out of scope for this version.

---

## 1. Severity definitions

- **P0** — no usable data, a hang, or a protocol/ABI mismatch. Must be fixed
  before any meaningful run.
- **P1** — silently wrong data, wrong attribution, wrong gating, or a
  correctness bug that can invalidate results.
- **P2** — robustness, diagnostics, small correctness fixes, build/docs, or
  test gaps that do not immediately invalidate a run.

---

## 2. Summary table

| ID | Severity | Area | Finding | Status |
|---|---|---|---|---|
| P0-1 | P0 | HMDFS/NFS trace | BPF comm filter requires `horcrux-cli`; Python never sets it → zero events | IMPLEMENTED-NOT-BUILT (prctl + exact comm; BPF rebuild pending) |
| P0-2 | P0 | NFS KCOV | `kcov_remote_arg` local struct has `handles[1]` (32 bytes); kernel UAPI is 24 → `ENOTTY` | IMPLEMENTED-NOT-BUILT (24-byte struct + static asserts; Linux smoke pending) |
| P0-3 | P0 | GFS ucov | FIFO/area lifecycle: per-round shm, one-time FIFO read, short-read hang, late server pool, no recycle | IMPLEMENTED-NOT-BUILT (§3.7 code; Linux smoke pending) |
| P0-4 | P0 | GFS trace | `tracer.py` passes `--bpf ""`; loader never uses default BPF path | IMPLEMENTED-NOT-BUILT (omit empty --bpf + empty-string fallback; Linux smoke pending) |
| P1-1 | P1 | GFS trace | Single tracer, three mounts: D/R/S keyed only by `unique` → cross-mount collision | IMPLEMENTED-NOT-BUILT (gpid wire + keys; Linux multi-mount smoke pending) |
| P1-2 | P1 | GFS trace | FUSE paths relative to mount root; TOP is one level down → LOOKUP namespace mismatch if trace root empty | FIXED (paths/default) |
| P1-3 | P1 | Feedback window | Trace/server/ucov stop after oracle; oracle traffic contaminates coverage/DAG; `trace_drain_ms` unused | IMPLEMENTED-NOT-BUILT (end_exec + 100ms drain; Linux smoke pending) |
| P1-4 | P1 | HMDFS BPF | `ATTR_SIZE` is `1<<10`; Linux 6.6 VFS is `1<<3` → truncate offset wrong | IMPLEMENTED-NOT-BUILT (EIFuzz + baseline + Horcrux patched; BPF rebuild/smoke pending) |
| P1-5 | P1 | DAG FD paths | FD-derived `read/write/fsync/close` paths skip rename rewrite; recorder fd map not updated | FIXED (fd_derived end-to-end; Python tests + Go test compile; Linux run pending) |
| P1-6 | P1 | DAG paths | `path2`/absolute paths outside mount are coerced; no `PathEscape` diag | FIXED (generation guard + recorder dual-path + DAG escape; Python tests + Go test compile; Linux run pending) |
| P1-7 | P1 | DAG matching | Tolerance is 205200 TSC ticks but Horcrux timestamps are ns → ~3.4× looser | FIXED (60000 ns tolerance + ns buckets; Go test compile; Linux run pending) |
| P1-8 | P1 | Child process | Child exceptions swallowed; parent ignores `exitcode` → false PASS | IMPLEMENTED-NOT-BUILT |
| P1-9 | P1 | Session lifecycle | `begin_round`/`finish_round`/`discard_round` exceptions can kill fuzzing | FIXED (best-effort lifecycle + malformed input tolerance; Python tests) |
| P1-10 | P1 | CallRecorder | Recorder can raise and change syscall behavior; failed fd calls lose path | FIXED (non-throwing wrapper; failed fd path; child abort) |
| P1-11 | P1 | Coverage cleanup | `runTest` exception skips KCOV/ucov stop/read; files lost, shm leaks | IMPLEMENTED-NOT-BUILT |
| P1-12 | P1 | Daemons | No trace/server ready handshake; diagnostics discarded; zero coverage indistinguishable | IMPLEMENTED-NOT-BUILT (native ready files + Python wait; rebuild/smoke pending) |
| P1-13 | P1 | DAG metrics | `sched_new` always 1 on nonzero bit; `sched_total` is pair count; summary hardcodes 0 | FIXED (`sched_seen` distinct bits; monarch-back empty-DAG parity) |
| P1-14 | P1 | UcovServer | `os.write`/startup errors can escape from `FeedbackSession.__init__` | IMPLEMENTED-NOT-BUILT |
| P1-15 | P1 | Config | `--feedback-dir` not checked against mounts | FIXED (run/feedback/tmp root validation; Python tests) |
| P1-16 | P1 | NFS regex | `fs_md` fallback `.nfs` regex differs from oracle (case) | FIXED (all matchers accept upper/lower hex; tests pass) |
| P1-17 | P1 | Node-up | `syz_failure_up` used quoted params for GlusterFS/NFS; only crash-recovery path | FIXED (current + baseline) |
| P2-1 | P2 | KCOV | Truncation flag off by one (`count >= ENTRIES` never true); child failure diag not propagated | FIXED (Python tests; native clamp patched, Linux build pending; sample diag propagated) |
| P2-2 | P2 | ucov | Truncation/offset off by one; server uses total count | VERIFIED (MAX_PCS + per-area OR + tests) |
| P2-3 | P2 | CallRecorder | Bytes/PathLike paths, failed syscall path resolution, fd map after rename | FIXED (path normalization; fd-map item obsolete via P1-5) |
| P2-4 | P2 | CallRecorder | `read`/`listdir` return values uninformative | FIXED (read length; getdents count) |
| P2-5 | P2 | Attribution | PID→client last-wins; `client=0` fallback can collapse clients | FIXED (strict tid; ambiguous pid not attributed) |
| P2-6 | P2 | fsMd | `testdir_ino` does not strictly prefer snapshot 0 | FIXED (snapshot0 + all-mount fallback) |
| P2-7 | P2 | Coverage CSV | CSV `*_total` per-round union vs summary cumulative | FIXED (cumulative totals) |
| P2-8 | P2 | Summary | Missing `dag_semantics`, vertex/pair/CC totals | FIXED (aggregate fields added) |
| P2-9 | P2 | Session close | In-progress temp round not discarded on close | FIXED (close best-effort rmtree) |
| P2-10 | P2 | Tests | Mostly happy-path; no failure/truncation/cleanup tests | PARTIAL (batches 1-4 + post-review tests; dedicated disabled/no-op test still missing) |
| P2-11 | P2 | NFS trace | `nfs_drop_count` not reported | IMPLEMENTED-NOT-BUILT (`trace.stats.json` + availability/missing-file diag; drop is diagnostic-only; Linux smoke pending) |
| P2-12 | P2 | NFS header | `nfs_trace.h` exports `nfs_trace_filter_comm`, BPF defines `nfs_filter_comm` | FIXED (header symbol aligned) |
| P2-13 | P2 | Build | Missing `ucov` target/deps/clean; GCC 14 flag now added in Horcrux copy | IMPLEMENTED-NOT-BUILT (Makefile targets + header deps; Linux build pending) |
| P2-14 | P2 | DAG empty | Empty pair set returns nonzero FNV basis → sched bit; no empty-DAG diag | VERIFIED (monarch-back parity; EIFuzz differs) |
| P2-15 | P2 | HMDFS path | Exact `merge_view` becomes `merge_view/merge_view` | FIXED (defensive; normal generation cannot emit TOP; Linux `go test` pending) |
| P2-16 | P2 | Go compat | Nil `Meta` panic surface; dead/stub compat; gofmt | FIXED (nil-Meta guards, dead `resolveFdToPath` removed, gofmt clean; Linux `go test` pending) |
| P2-17 | P2 | GFS JSON | No `xattr` field despite schema/README | IMPLEMENTED-NOT-BUILT (GFS JSON field; native rebuild/smoke pending) |
| P2-18 | P2 | Docs | GlusterFS brick host must not be `127.0.0.1`; single-host doc uses it | FIXED (docs: non-loopback brick host; mount `127.0.0.1` allowed) |
| P2-19 | P2 | Docs | Old two-level `test_dfs_fuzzer/smf` paths | FIXED (Option A) |
| P2-20 | P2 | Naming | `--glusterfs-bin` was wrong; target is `--glusterfs-fuse-so` (`fuse.so`) | FIXED (design/docs) |
| P2-21 | P2 | Dead code | `dfsFuzzer.py` unused `top = join(tmp_dir, "smf")` and commented set_top/FileTree | FIXED |
| P2-22 | P2 | Trace root | `glusterfs_trace_root` default empty; one-level TOP needs `test_dfs_fuzzer` | FIXED |
| P2-23 | P2 | FileMeta | `FileMeta.ino` added/populated; DAG ignores it | VERIFIED |
| P2-24 | P2 | Go core | `dag.go`/`dag_nfs.go` byte-identical; fsMd/inoKey/pair hash unchanged | VERIFIED |
| P2-25 | P2 | GFS trace | Drop/missing counters only on stderr; no `trace.stats.json` | FIXED (minimal userspace counters; BPF ring drops not covered; Linux build pending) |

---

## 3. P0 findings

### P0-1 — HMDFS/NFS trace comm filter never matches

**Evidence**
- `native/bpf/hmdfs/hmdfs_trace.bpf.c:141-151`
- `native/bpf/glusterfs_nfs/nfs_trace.bpf.c:146-161`
- `dfsFuzzer.py:1946-1977` (workload child)

**Problem**
The BPF programs require `comm == "horcrux-cli"`. The workload runs in a
Python `multiprocessing.Process`; its comm remains `python3`. HMDFS/NFS
`events.jsonl` is empty, so the DAG has no events.

**Fix**
- `Execute_Program.run` calls `_set_workload_comm()` for `hmdfs`/`nfs`
  before `runTest`; it uses `ctypes` + `prctl(PR_SET_NAME,
  b"horcrux-cli")` and raises on failure (child exits 1; round aborts).
- Both BPF filters require `comm[11] == 0` so `horcrux-cliX` does not match.
- `horcrux-trace.c` is unchanged; it loads the rebuilt HMDFS/NFS `.bpf.o`.

**Status** IMPLEMENTED-NOT-BUILT. Python + BPF source changes are in the
working tree; Linux BPF rebuild and events smoke are pending.

---

### P0-2 — NFS remote KCOV ioctl uses the wrong command size

**Evidence**
- `native/cov/horcrux-cov-server.c:32-39,71`
- Kernel UAPI: `struct kcov_remote_arg` has `handles[]`, sizeof 24.

**Problem**
The local struct uses `uint64_t handles[1]`, making sizeof 32. `_IOW('c',102,...)`
is therefore `0x40206366`, while the kernel expects `0x40186366`. Every
`KCOV_REMOTE_ENABLE` returns `ENOTTY`; NFS server coverage is always empty.

**Fix**
- `kcov_remote_arg.handles[1]` → `handles[0]` (sizeof 24; ioctl
  `0x40186366`).
- `_Static_assert` on sizeof == 24 and on the ioctl value.
- Keep `KCOV_HANDLE_BASE 0x30` and `nfssvc.c` handles.
- `enable_one()` closes/unmaps on init/mmap/enable failure.

**Status** IMPLEMENTED-NOT-BUILT. Source change is in the working tree;
Linux build and NFS `server.kcov.jsonl` smoke are pending.

---

### P0-3 — GlusterFS ucov FIFO/area lifecycle (deep dive)

This is the item that expanded into the whole GlusterFS flow discussion. It
has several sub-problems.

#### 3.1 Why shared memory is used

Horcrux and GlusterFS are separate processes on the same host. `libucov`
writes branch PCs inside the GlusterFS process; the Python fuzzer reads them
through SysV shared memory. Same host is what makes SysV shm possible, but it
does not merge address spaces.

Data plane split:

```text
ucov coverage:
  libucov -> /root/shmid-tid, /root/areas, /root/areas-collect
          -> feedback/ucov.py -> clientN.ucov.jsonl / server.ucov.jsonl

BPF events:
  HMDFS/NFS: events ring buffer
  GlusterFS: gf_ctl_events / gf_path_events ring buffers
          -> horcrux-trace / horcrux-trace-gfs -> events.jsonl

Kernel coverage:
  HMDFS/NFS KCOV mmap -> kcov jsonl

Calls/fsMd:
  Python CallRecorder / snapshot -> JSON
```

The ucov shm carries only branch PCs. It never carries BPF events.

#### 3.2 The three fixed FIFOs

`native/ucov/userspace-kcov.h` hardcodes:

```c
#define FIFONAME  "/root/areas"          /* server/unspec free list */
#define FIFONAME2 "/root/areas-collect"  /* returned server shmids */
#define FIFONAME3 "/root/shmid-tid"      /* client spec registration */
```

- `/root/areas`: producer → server worker. Each server thread reads one
  shmid in `__setup_unspec_area` (210 in baseline).
- `/root/areas-collect`: server worker → producer. `destr_fn` returns the
  shmid on thread exit; the executor/collector writes it back to
  `/root/areas`.
- `/root/shmID-tid`: producer → client process. The FUSE process reads up to
  `kMaxThreads` (16) shmids once in `__ucov_start`; `search_area(pid)` picks
  `area[2] == pid`.

All three carry only 4-byte shmids. The actual coverage is in anonymous
SysV shm segments.

#### 3.3 One-time initialization / hang

`userspace-kcov.c:203-218`:

```c
if (!spec_areas_init && CAS(...)) {
    fd = open(FIFONAME3, O_RDONLY | O_NONBLOCK);
    if (fd == -1) return;              /* leaves spec_areas_init = 1 */
    while (1) {
        ret = read(fd, &tmp_shmid, 4);
        if (cnt >= kMaxThreads) break;
        if (ret == 4) { shmat(...); cnt++; }
    }
}
```

- Per process, FIFO3 is read once.
- Fewer than 16 shmids → `read` returns EAGAIN/0 and the loop never exits.
- FIFO3 absent at first request → `spec_areas_init=1` with zero areas;
  client coverage is disabled forever.

The original Horcrux code writes one new shmid per client per round to FIFO3.
Round 2+ is invisible; round 1 can hang if the FIFO is short.

#### 3.4 Single-host client/server mixing

Baseline multi-VM:

- client FUSE on client VM: FIFO3 present, uses 16 client areas;
- server brick on server VM: FIFO3 absent, `__ucov_start` fails, iot falls
  back to the 210 unspec areas.

Horcrux single-host:

- both roles share `/root`, so the brick's `io-threads` can read FIFO3 and
  find the client area by `frame->root->pid`;
- then FUSE and iot write the same client area; `libucov`'s `cpy_mutex` is
  process-local, so there is no cross-process lock.

Two possible semantics:

- **request-path**: client area = FUSE + iot (the old docs' wording);
- **strict separation**: client area = FUSE only; server iot = unspec.

**Final decision: strict separation.** The selected fix is a role switch in
the Horcrux `libucov` copy.

#### 3.5 Partial: `UCOV_ROLE=server` (superseded by 3.7)

Changed only the Horcrux copy:

- `HorcruxSourceCode/native/ucov/userspace-kcov.c`
- `HorcruxSourceCode/native/ucov/Makefile`
- `HorcruxSourceCode/native/ucov/README.md` (new)
- `HorcruxSourceCode/native/README.md` (pointer)

Code:

```c
static int ucov_role_is_server(void)
{
    const char *role = getenv("UCOV_ROLE");
    return role && !strcmp(role, "server");
}

void notrace __ucov_start(unsigned int req_pid) {
    if (!req_pid) return;
    if (ucov_role_is_server()) {
        dst_spec_area = NULL;
        spec_area = NULL;
        return;
    }
    ...
}
```

Effect:

- `UCOV_ROLE=server` (glusterd/brick): never reads `/root/shmID-tid`;
  coverage goes to `/root/areas` unspec.
- unset/`client` (FUSE mount): unchanged, uses 16 client areas.
- `__ucov_stop` sees `dst_spec_area == NULL` and returns.
- `__sanitizer_cov_trace_pc` uses `unspec_area` when `spec_area == NULL`.

Upstream `src/instrument/ucov` was not modified. Before the Horcrux change the
copy was byte-identical:

```text
userspace-kcov.c  ae586c5f...
userspace-kcov.h  0be6e842...
```

**Status** PARTIAL; superseded by §3.7. Do not build/deploy this partial
patch alone; the final design refactors the role code and adds
`UCOV_SPEC_FIFO`/client-side unspec skip.

```bash
make -C HorcruxSourceCode/native/ucov
# stop glusterd/bricks/mounts, replace /root/dfs-fuzzing/libucov.so
# glusterd systemd drop-in: Environment=UCOV_ROLE=server
# mount clients with env -u UCOV_ROLE
```

#### 3.6 Partial: bootstrap/reuse requirements

Even with role separation, the current Python code is still wrong:

- `UcovClient` creates a new shm per client per round and writes one shmid
  to FIFO3;
- `UcovServer` is created in `FeedbackSession.__init__`, after glusterd and
  mount, and has no FIFO2 drain/resend;
- `begin_round` creates `/root/shmID-tid` too late;
- no pool JSON/bootstrap.

Required:

1. `native/ucov/bootstrap.py` (or equivalent):
   - create 210 server + 16 client areas;
   - set `[0]=0`, `[1]=TRACE_PC`, `[2]=0`;
   - write all 210 to `/root/areas`, all 16 to `/root/shmID-tid`;
   - create `/root/areas-collect`;
   - write `/root/horcrux-ucov-pool.json`;
   - idempotent; do not append to an existing pool.
2. `feedback/ucov.py`:
   - `UcovServer` maps the 210 pool, resets/collects, drains FIFO2 and
     resends to FIFO1; no per-round creation;
   - `UcovClient` maps one client area per client, child sets
     `area[2]=pid`, resets `area[0]`, parent collects/resets; no FIFO3
     writes per round.
3. Startup order:

```text
bootstrap -> glusterd (UCOV_ROLE=server) -> volume start
          -> mount clients -> fuzzer
```

Because the server skips FIFO3, both pools can be created before glusterd;
no warm-up is needed.

4. Linux smoke:
   - before mount: `/root/areas` pending 840, `/root/shmID-tid` pending 64,
     226 shms;
   - after mount: client FUSE opens FIFO3, bricks do not;
   - rounds 1/2/3: client `area[2]` switches, server reset/collect works;
   - no `no pipe file`, no `while(1)` spin;
   - `clientN.ucov.jsonl` and `server.ucov.jsonl` non-empty.

**Status** OPEN.

#### 3.7 Final P0-3 design (supersedes 3.5/3.6)

This is the complete Horcrux-specific design. The partial 3.5 patch is not
preserved as-is; the role code is refactored.

##### 3.7.1 Role model

```text
UCOV_ROLE=server:
  - glusterd + brick processes
  - never read /root/shmID-tid
  - use /root/areas + /root/areas-collect (210 unspec areas)

UCOV_ROLE=client (or unset):
  - FUSE mount processes
  - never read /root/areas
  - read UCOV_SPEC_FIFO (default /root/shmID-tid)
  - use the 16 client spec areas
```

This is symmetric: client and server no longer compete for either pool.
Any unknown role is treated as client; server processes MUST set
`UCOV_ROLE=server`, and the setup script verifies `/proc/<pid>/environ`.

##### 3.7.2 Why three client FIFOs, not one

`/root/shmID-tid` is a single-consumer FIFO. In the single-host 3-mount
setup, the first FUSE process would consume all 16 shmids; the second and
third would read zero and hang/disable.

Final design:

```text
/root/shmID-tid-A  -> mount /mnt/gfsA
/root/shmID-tid-B  -> mount /mnt/gfsB
/root/shmID-tid-C  -> mount /mnt/gfsC
```

Each FIFO is filled with the **same** 16 client shmids. The 16 areas are a
shared fan-out pool; client identity is not encoded in the FIFO. It is
encoded by `area[2] = client pid`, set by the fuzzer child.

If a mount accidentally reads another client's FIFO, it still maps the same
16 areas; no client mixing occurs. The per-client FIFO exists only to avoid
the single-consumer FIFO race.

##### 3.7.3 libucov changes

Files (Horcrux copy only):

```text
HorcruxSourceCode/native/ucov/userspace-kcov.c
HorcruxSourceCode/native/ucov/Makefile
HorcruxSourceCode/native/ucov/README.md
```

Helpers:

```c
static int ucov_role_is_server(void)
{
    const char *role = getenv("UCOV_ROLE");
    return role && !strcmp(role, "server");
}

static int ucov_role_is_client(void)
{
    return !ucov_role_is_server();
}

static const char *ucov_spec_fifo(void)
{
    const char *p = getenv("UCOV_SPEC_FIFO");
    return (p && *p) ? p : FIFONAME3;
}
```

`__ucov_start`:

```c
if (!req_pid)
    return;
if (ucov_role_is_server()) {
    dst_spec_area = NULL;
    spec_area = NULL;
    return;
}
if (!spec_areas_init && CAS(...)) {
    int read_any = 0;
    int fd = open(ucov_spec_fifo(), O_RDONLY | O_NONBLOCK);
    if (fd == -1)
        return;                 /* spec_areas_init stays 1; bootstrap bug */
    while (cnt < kMaxThreads) {
        ret = read(fd, &tmp_shmid, sizeof(tmp_shmid));
        if (ret != sizeof(tmp_shmid))
            break;              /* short read/EOF/EAGAIN: no infinite loop */
        read_any = 1;
        tmp_area = shmat(tmp_shmid, NULL, 0);
        if (tmp_area == (void *)-1)
            continue;           /* skip invalid shmid */
        spec_areas[cnt++] = tmp_area;
    }
    close(fd);
    if (!read_any)
        spec_areas_init = 0;    /* empty FIFO: retry next request */
}
```

`__setup_unspec_area`:

```c
if (unspec_init)
    return;
unspec_init = 1;
if (ucov_role_is_client())
    return;                     /* client never consumes /root/areas */
```

Server role continues to read `/root/areas`; client role uses spec only.
`__sanitizer_cov_trace_pc`/`write_comp_data` already fall back to
`unspec_area` only when `spec_area` is NULL.

If the read loop reads zero entries, `spec_areas_init` is cleared so the next
request retries; an `open` failure or a non-empty FIFO with invalid entries
stays latched to avoid logging on every request.

Build: keep `-Wno-implicit-function-declaration`.

No in-band registration and no FIFO entry format change.

##### 3.7.4 Bootstrap

New helper: `HorcruxSourceCode/native/ucov/bootstrap.py`.

It runs before any GlusterFS process:

```text
1. create 210 server areas, init [0]=0 [1]=TRACE_PC [2]=0
2. create 16 client areas, same init
3. write all 210 shmids to /root/areas
4. create /root/areas-collect
5. write the same 16 shmids to /root/shmID-tid-A/B/C
6. write /root/horcrux-ucov-pool.json:
   {
     "version": 1,
     "area_bytes": 262144,
     "trace_mode": 0,
     "server": [210 shmids],
     "client": [16 shmids],
     "spec_fifos": ["/root/shmID-tid-A", "...B", "...C"]
   }
```

- Idempotent: if the JSON exists and all shmids/FIFOs are valid, reuse.
- Pool sizes are fixed by libucov: 210 server, 16 client, 256 KiB;
  `--spec-fifos` requires at least three unique paths.
- `--reset`: detach/remove the old shms and unlink the FIFOs.
- Bootstrap owns the shms; the fuzzer only attaches/detaches.
- A spec FIFO is consumed once by its FUSE process; after remounting any
  client, unmount all three and re-run bootstrap to re-seed the FIFOs.

Startup order:

```text
bootstrap
  -> systemctl start glusterd       (UCOV_ROLE=server)
  -> gluster volume start test-volume
  -> mount A/B/C with UCOV_SPEC_FIFO=/root/shmID-tid-A/B/C
  -> fuzzer
```

Mount command:

```bash
env -u UCOV_ROLE UCOV_SPEC_FIFO=/root/shmID-tid-A \
  mount -t glusterfs 127.0.0.1:/test-volume /mnt/gfsA
```

(Use the real server IP/hostname for volume create; `127.0.0.1` is only
acceptable for the client mount, not for brick hosts.)

##### 3.7.5 Python adoption

`feedback/ucov.py`:

- `UcovServer`:
  - load pool JSON, `shmat` all 210 server areas;
  - `reset()` clears `[0]`;
  - `collect()` unions all areas, clamps count, writes `server.ucov.jsonl`;
  - background drain thread reads `/root/areas-collect` and writes the
    shmid back to `/root/areas`;
  - never `IPC_RMID`; bootstrap owns the pool.
- `UcovClient`:
  - parent loads the pool, maps the 16 client areas, resets
    `[0]=0`/`[2]=0` for all at `begin_round` (prevents stale pid reuse);
  - child maps `pool.client[client]`, sets `[2]=os.getpid()`, clears
    `[0]`; no FIFO3 write;
  - child reads the area after `runTest`, writes `clientN.ucov.jsonl`,
    detaches; no `IPC_RMID`.

`feedback/session.py` / `dfsFuzzer.py`:

- `FeedbackSession.__init__` loads/validates the pool; missing pool is a
  hard diagnostic/failure for a configured GlusterFS feedback run.
- remove `_ensure_ucov_fifo` and per-round `UcovClient.start` creation;
- keep the bootstrap-owned FIFOs untouched;
- ensure client children know their client index (already derived from
  `tid`, e.g. `client0`);
- `end_exec()` stops trace/server and collects ucov server **before** the
  oracle; `trace_drain_ms` defaults to 100ms, client areas are reset, and
  `finish_round` only gates/commits.  A passing round that reaches
  `finish_round` without `end_exec` is discarded with an
  `end_exec missing` diagnostic, never collected after the oracle.

##### 3.7.6 Intra-pool safety

- **3 FUSE processes / 16 areas**: all map the same 16 areas; each area is
  selected by a distinct client pid. Within one FUSE process, the
  process-local `cpy_mutex` serializes the thread-local copy. No two
  mounts write the same area for different clients.
- **Stale pid reuse**: parent clears `[2]` for all client areas at round
  start and in `end_exec`; child sets its own pid.
- **3 bricks / 210 unspec areas**: `/root/areas` is a free list; each
  thread reads a distinct shmid. `areas-collect` + drain/resend recycle
  them. If the three bricks have more than 210 total threads, extra
  threads lose coverage; monitor `ls /proc/<brick>/task | wc -l`.
- **Mount-time/oracle requests**: no matching client pid, client role
  skips unspec, so their coverage is dropped rather than polluting the
  server pool.
- **glusterd**: `UCOV_ROLE=server`; it uses unspec only.

##### 3.7.7 Verification

```bash
# build
make -C HorcruxSourceCode/native/ucov
strings libucov.so | grep -E 'UCOV_ROLE|UCOV_SPEC_FIFO'

# role env
tr '\0' '\n' < /proc/<glusterd>/environ | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<brick>/environ   | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<fuse>/environ    | grep UCOV_SPEC_FIFO
tr '\0' '\n' < /proc/<fuse>/environ    | grep UCOV_ROLE=server  # no output

# pool
python3 -m json.tool /root/horcrux-ucov-pool.json
ls -l /root/areas /root/areas-collect /root/shmID-tid-A/B/C
ipcs -m | grep 262144 | wc -l          # 226 areas
grep -c SYSV /proc/<fuzzer>/maps       # 226 (210 server + 16 client)
grep -c SYSV /proc/<fuse>/maps         # 16 client areas

# after a consistency-passing round
clientN.ucov.jsonl / server.ucov.jsonl # non-empty
```

No `no pipe file`, no `while(1)` spin, no client/server cross-pool
consumption.

##### 3.7.8 Failure semantics (bundled P1-8 / P1-11 / P1-14)

**Child failure propagation (P1-8)**

- `UcovClient.start()` and `stop()` return bool; the child raises on false.
- All child cleanup (ucov detach, KCOV read/close) runs in `finally`.
- After cleanup, an unexpected exception or collector failure ends with
  `os._exit(1)`; success ends normally.
- `_run_processes`:
  - serial: after `join`, `exitcode != 0` marks the round aborted and stops
    starting further clients;
  - parallel: after all joins, any `exitcode != 0` marks the round aborted;
  - timeout/kill behavior is unchanged.
- The existing aborted path discards the round and writes `ABORTED`; the
  oracle is never consulted, so a broken child cannot become PASS.

**runTest exception cleanup (P1-11)**

- Do not rely on `with KcovSampler()` alone. Use explicit enter/exit:
  1. enter KCOV;
  2. run `CallRecorder` + `runTest` under `try/except`, preserving the first
     exception;
  3. `finally`: `kcov.stop()`, `kcov.read()` while the mapping is still open,
     write `clientN.kcov.jsonl`, `ucov.stop()` in its own try/finally,
     `kcov.__exit__()` to close the mapping/fd;
  4. if the operation/recorder raised, exit 1 after cleanup.
- `UcovClient.stop()` must detach in `finally` even if writing
  `clientN.ucov.jsonl` fails, and return false on write failure.
- Never call `kcov.read()` after `KcovSampler.__exit__()` has closed the
  mapping.

**Pool/server startup (P1-14)**

- `UcovServer.start()`:
  - load `/root/horcrux-ucov-pool.json`;
  - `load_pool` normalizes malformed types to `ValueError` and validates
    version, `area_bytes`, 210 server shmids, 16 client shmids, non-negative
    IDs, no duplicates/overlap, and at least three unique `spec_fifos`;
  - verify `/root/areas`, `/root/areas-collect` and every `spec_fifos`
    entry is a FIFO; missing/wrong type is a startup failure;
  - `shmat` all 210 server areas; on any failure detach what was mapped and
    return false with a diagnostic;
  - start the FIFO2→FIFO1 drain thread; failure returns false;
  - never create FIFOs/shms and never `IPC_RMID`.
- `FeedbackSession.__init__` when `dfs_type=glusterfs` and feedback enabled:
  if `UcovServer.start()` is false, raise `RuntimeError` with a clear
  "run native/ucov/bootstrap.py before glusterd" message. Do not continue
  with silent zero coverage.
- `UcovClient.start()` loads the same pool; missing/invalid JSON or `shmat`
  failure returns false; the child exits 1 and the parent aborts.
- Missing pool is fatal only for GlusterFS + feedback; HMDFS/NFS/Ceph and
  non-feedback runs are unaffected.
- `close()` only detaches; the bootstrap owns the shms.

**Status** IMPLEMENTED-NOT-BUILT. The final P0-3 code is in the working tree;
Linux compile, deploy and smoke are pending.

---

### P0-4 — GlusterFS tracer bypasses its default BPF path

**Evidence**
- `feedback/tracer.py:36-38` always passes `--bpf` for GlusterFS.
- `horcrux-trace-gfs.cc:877-878` checks only `!g_bpf_path`.

**Problem**
When `--trace-bpf` is empty, the command passes `--bpf ""`, so
`g_bpf_path` is non-NULL empty and `default_bpf_path()` is never used.
GlusterFS trace fails unless the user supplies `--trace-bpf`.

**Fix**
- `tracer.py` only appends `--bpf` when `bpf_path` is non-empty.
- `horcrux-trace-gfs.cc` treats `!g_bpf_path || !*g_bpf_path` as missing
  and falls back to `default_bpf_path()`; `init_glusterfs_trace()` uses the
  same check.

**Status** IMPLEMENTED-NOT-BUILT. Python + C++ source changes are in the
working tree; Linux `make gfs` and default-path smoke are pending.

---

## 4. P1 findings

### P1-1 — GFS D/R/S crosses mounts

- Evidence: `glusterfs_trace.h` ctl/path events had no mount identity;
  `horcrux-trace-gfs.cc` keyed pending by `unique` and the nodeid map by
  `nodeid` only.
- Problem: one tracer attaches to three `glusterfs` mount processes
  (`attach_uprobe(..., -1, ...)`); each mount's `unique` starts low;
  records merge/overwrite across mounts.
- Fix: add `gpid` (FUSE process tgid) at the end of ctl/path wire events
  (ctl 48, path 1208); BPF sets `bpf_get_current_pid_tgid() >> 32`; userspace
  keys pending by `(gpid, unique)` and the nodeid map by `(gpid, nodeid)`.
  Final JSON keeps client `pid` and adds `gpid` for diagnostics.
- Status: IMPLEMENTED-NOT-BUILT (source patched; BPF/tracer rebuild and
  three-mount smoke pending).

### P1-2 — GFS trace-root namespace

- Evidence: `horcrux-trace-gfs.cc:172-195`; TOP is now
  `/mnt/gfsX/test_dfs_fuzzer`, mount root `/mnt/gfsX`.
- Problem: FUSE paths include `test_dfs_fuzzer/`; call/fsMd paths are
  TOP-relative. Empty trace root leaves LOOKUP vertices in a different
  namespace.
- Decision: one-level TOP (Option A); `--glusterfs-trace-root` default
  `test_dfs_fuzzer`; tracer strips it before DAG.
- Status: FIXED for paths/config/docs. Tracer gpid work still open.

### P1-3 — Collection window includes oracle

- Evidence: `session.py:139-156` stops trace/server/ucov in
  `finish_round`; `dfsFuzzer.py:2869` calls it after `check_round`.
- Problem: oracle/metadata traversal is captured; server coverage and GFS
  trace include non-execution traffic. `trace_drain_ms` and
  `exec_start/exec_end` are unused.
- Fix: add `end_exec` after `_run_processes`, before oracle; drain
  `trace_drain_ms` (default 100ms), stop/collect trace/server/ucov into the
  temp round, reset client areas; `finish_round` only gates/commits, and a
  passing round without `end_exec` is discarded (`end_exec missing`).
- Status: IMPLEMENTED-NOT-BUILT (end_exec + unit test; Linux smoke pending).

### P1-4 — HMDFS `ATTR_SIZE` wrong

- Evidence: `native/bpf/hmdfs/hmdfs_trace.bpf.c:34` uses `(1 << 10)`;
  Linux 6.6 `include/linux/fs.h` defines `ATTR_SIZE` as `(1 << 3)`.
- EIFuzz `src/executor/hmdfs_trace.bpf.c` and baseline
  `Monarch-master-back/src/executor/hmdfs_trace.bpf.c` had the same
  `1 << 10`; all three arms are patched to `(1u << 3)`.
- Effect: HMDFS `SETATTR` truncate `off` was always 0; now it is `ia_size`.
- Status: IMPLEMENTED-NOT-BUILT (source patched in all arms; BPF
  object/skeleton rebuild and `truncate` smoke pending).

### P1-5 — FD-derived paths not rename-rewritten

- Evidence: `dag_baseline/dag.go:507-516` skips `renamePathAt` when
  `call.Path` is non-empty; `callrecorder.py` resolves fd at record time and
  does not update `fd_path` after rename.
- Problem: cross-client rename leaves stale path; baseline resolves fd to
  open-time path then applies rename timeline.
- Fix: `CallRecorder` marks `read/write/fsync/close` with
  `fd_derived=true`; the Go call parser carries `Call.FdDerived`; the DAG
  applies `renamePathAt` unconditionally for FD-derived calls at event time.
  Explicit-path calls keep the old behavior. No `fd_path` update is needed,
  so cross-client renames are covered by the global rename timeline.
- Tests: Python `test_fd_derived_flag_on_write`; Go
  `TestFdDerivedRenameTimeline` and `TestExplicitPathNotRenameRewritten`
  (explicit paths keep their original path).
- Status: FIXED (Python tests pass; Go cross-build/vet + test compile; Linux
  `go test` execution pending).

### P1-6 — Path2 escape / absolute coercion

- Evidence: `callrecorder.py:224-238` checks only primary path;
  `horcrux-dag/main.go:226-251` strips one `/` from outside absolute paths.
- Problem: `/etc/passwd` becomes `etc/passwd`; link/rename destination can
  fabricate a tree vertex. `PathEscape` diag missing.
- Fix (three layers):
  1. Generation: `_valid_test_path` rejects TOP itself and paths outside
     TOP; `select_para`/`select_para_under_guidance` return `[]` if any
     generated parameter escapes. Existing `_father_below_root` /
     `forbid_father` semantics are preserved; normal `TOP/...` paths pass.
  2. Recorder: `rename`/`link` require both paths under the mount; `symlink`
     requires only the linkpath (targets may be external).
  3. DAG: TOP itself (`root`, `root/`, `root/.`), an absolute path outside
     root, or a `..` escape returns `("", true)` instead of stripping `/`;
     `run` counts `PathEscape` and drops the call. Symlink targets use
     `normalizeSymlinkTarget`, so an explicit external target is not treated
     as a tree path.
- Tests: Python `_valid_test_path` positive/negative, `select_para`
  root-child preservation, rename path2 rejection, hardlink source
  rejection; Go `TestNormalizeInputPath`, `TestNormalizeSymlinkTarget`,
  `TestRunCountsPathEscapesAndKeepsSymlinkCall`.
- Status: FIXED (Python tests pass; Go cross-build/vet + test compile).

### P1-7 — TSC tolerance units

- Evidence: `dag.go:944-967`; `main.go:192` passes zero `tscoffs`.
- Problem: 205200 ticks (~60µs at 3.42GHz) but timestamps are ns; actual
  tolerance ~205µs; distance buckets mislabeled.
- Fix: store the tolerance as `mfTolNs` with the semantic default `60000`
  ns; keep `SetMfTolTicksFromRatio` as a compatibility alias, but the legacy
  ns-per-tick ratio no longer rescales the ns value. `matchDistBucket` now
  uses ns thresholds (`7000/21000/52000/140000/350000/1000000`) so the
  labels match the data.
- Tests: Go `TestMfToleranceNsAndBuckets` (boundary values).
- Status: FIXED (Go cross-build/vet + test compile; Linux `go test`
  execution pending).

### P1-8 — Child exceptions swallowed

- Evidence: `dfsFuzzer.py:1992-1995`; `_run_processes:2382-2417` checks
  only `is_alive()`.
- Problem: `CallRecorder`/KCOV/ucov/runTest failure exits 0; oracle can
  still PASS with no operations.
- Fix: child exits nonzero after cleanup; parent treats `exitcode != 0` as
  aborted.
- Status: IMPLEMENTED-NOT-BUILT (code + Windows unit test; Linux pending).

### P1-9 — Session lifecycle exceptions

- Evidence: `session.py:89-108,123-159`; calls at `dfsFuzzer.py:2732,2869`.
- Problem: `makedirs`, partial JSONL, `int(v)`, DAG non-object, stop
  timeout can terminate fuzzing.
- Fix: startup directory failures remain fail-fast; per-round lifecycle is
  best-effort. `begin_round`/`end_exec`/`discard_round`/`close` isolate
  mkdir, daemon stop, ucov collect/reset and environment failures as
  diagnostics. `finish_round` isolates move/raw/coverage/DAG stages;
  malformed JSONL, non-object rows, invalid `pcs`, non-dict DAG output and
  helper failures skip the affected input without killing the loop.
  Coverage is per-sample tolerant like EIFuzz/Monarch: a bad client/sample
  contributes nothing, but valid peers still commit; a zero coverage row
  can therefore mean true zero coverage or missing/corrupt samples and must
  be read together with `dag.json.diag.collector`. `close()` also removes
  a residual temp round. `TraceDaemon`/`ServerCovDaemon` stop handles both
  timeout waits.
- Tests: malformed JSONL/events, invalid pcs with a valid peer, non-object
  DAG, mkdir/environment failure, raising daemon stop, move-failure diag,
  close cleanup.
- Status: FIXED (Python tests pass; Linux session smoke pending).

### P1-10 — CallRecorder can change syscall behavior

- Evidence: `callrecorder.py:40-46,95-118`.
- Problem: setup/record write errors escape; wrapped syscall can raise after
  success; exception path can mask original `OSError`.
- Fix: `__enter__`/`_record`/`__exit__` are non-throwing and disable the
  recorder on failure. Wrapped syscalls always return/raise their original
  result. Failed `read/write/fsync/close` calls now resolve `fd_path` and
  set `fd_derived`. The child checks `recorder.failed` in the with-block
  and exits non-zero, so the parent discards the round instead of
  committing incomplete DAG data.
- Tests: recorder write failure preserves `os.stat`; failed fd write keeps
  path; setup failure does not raise.
- Status: FIXED (Python tests pass; Linux child smoke pending).

### P1-11 — Coverage lost on `runTest` exception

- Evidence: `dfsFuzzer.py:1969-1991`.
- Problem: `kcov.stop/read`, `ucov.stop`, file writes are after the
  `CallRecorder` block; exception loses coverage and may leak shm.
- Fix: `try/finally`; stop/read/write in finally.
- Status: IMPLEMENTED-NOT-BUILT (explicit KCOV/ucov cleanup; Linux pending).

### P1-12 — Daemon readiness/diagnostics

- Evidence: `tracer.py:44-49`, `servercov.py:21-25`; diag fields not read.
- Problem: attach/setup can take longer than first operations; failure
  looks like zero coverage; `trace_drain_ms` unused.
- Fix: each round uses `round_dir/trace.ready` and
  `round_dir/server_cov.ready`. Native `horcrux-trace`,
  `horcrux-trace-gfs` and `horcrux-cov-server` write status after
  attach/handle setup; Python waits with a 5s timeout. Timeout, early exit,
  attach failure or zero handles marks the collector unavailable and the
  feedback round is discarded instead of writing a fake zero. `end_exec`
  also checks liveness before stop, so a daemon that dies after ready
  invalidates the round. Failure details are appended to
  `<feedback_root>/collector_failures.jsonl` before the temp round is
  discarded. Summary carries `trace_ready_failures` /
  `server_cov_ready_failures`.
- Tests: Python fake ready/timeout/early-exit, liveness death, failure-log
  persistence and session discard.
- Status: IMPLEMENTED-NOT-BUILT (native rebuild + Linux smoke pending).

### P1-13 — DAG sched metrics wrong

- Evidence: `session.py:300-318,176`.
- Problem: `sched_new` is 1 for any nonzero bit every round; `sched_total`
  is pair count; summary `dag_sched_total=0`.
- Fix: add `sched_seen`; `sched_new=1` only on first appearance of a
  non-zero bit; `sched_total` is the distinct-bit count; update
  `pair_seen`/`sched_seen` only after the `dag.csv` row is written;
  summary reads `len(sched_seen)`. Empty DAG keeps the monarch-back FNV
  basis bit, so it counts once like the baseline (EIFuzz differs and only
  sets `DagScheduleBit` when `pairBits>0`).
- Tests: repeated same bit, two distinct bits, empty-DAG parity.
- Status: FIXED (Python tests pass; Linux smoke pending).

### P1-14 — UcovServer startup exceptions

- Evidence: `ucov.py` `os.write` not guarded; `FeedbackSession.__init__`
  calls start before the fuzzer try block.
- Problem: full FIFO/OSError aborts startup; 210 shms leak on `SystemExit`.
- Fix: catch per-area/write errors, return diag; close session on startup
  exit.
- Status: IMPLEMENTED-NOT-BUILT (pool validation + hard abort; Linux pending).

### P1-15 — `--feedback-dir` not validated

- Evidence: `config.py:282-290` checks only `run_dir`.
- Problem: feedback dir under a mount pollutes the tree/ oracle.
- Fix: shared `commonpath` helper validates `run_dir`, non-empty
  `feedback_dir`, and the derived `feedback_tmp` root against every mount
  before fuzzing. `--dry-run` keeps the existing skip.
- Tests: feedback dir equal to/inside mount rejected; outside accepted.
- Status: FIXED (Python tests pass).

### P1-16 — NFS `.nfs` regex mismatch

- Evidence: `fs_md.py:12-19` accepts uppercase hex; `oracle_generic.py:21`
  accepts lowercase only.
- Fix: `oracle_generic.is_nfs_silly_name` is the canonical helper and accepts
  `[0-9a-fA-F]`; `tree_state` imports it, and `fs_md` reuses it (with a
  case-insensitive fallback when import is unavailable).
- Tests: Python `test_nfs_silly_regex_is_case_insensitive` covers all
  exposed helpers.
- Status: FIXED (Python tests pass).

### P1-17 — `syz_failure_up` node-up params

- Evidence: `common_linux.h:374-381` (current) and
  `Monarch-master-back/src/executor/common_linux.h:322-329`;
  `executor.cc:1260` (back).
- Problem: GlusterFS/NFS scripts expect separate argv, but params were quoted
  as one argument. Only the `is_restarting`/crash path; normal setup uses
  `glusterfs-config.sh` with unquoted params.
- Fix: `hmdfs` quoted, others unquoted; current and back both changed. Back
  `reconfigure_dfs` also changed.
- Status: FIXED (working tree; commit pending).

---

## 5. P2 findings

### P2-1 — KCOV truncation off by one
`feedback/kcov.py:87-89`: kernel caps count at `KCOV_ENTRIES - 1`; use
`count >= KCOV_ENTRIES - 1`, clamp before unpack. Fixed; test covers a
full buffer. The native `horcrux-cov-server` had the same boundary with
`KCOV_AREA_SIZE`; fixed to `KCOV_AREA_SIZE - 1`. Client KCOV failure diags
are now carried in `clientN.kcov.jsonl` as `available`/`error`, and the
session records them instead of treating the sample as a real zero.
**FIXED (Python tests); native rebuild pending**

### P2-2 — ucov truncation/offset
`feedback/ucov.py:135-138,229-243`: max count is `AREA_WORDS - 3`; clamp;
per-area saturation for server `any(...)`. Current code already implements
`MAX_PCS`, clamp and per-area OR; client/server fake-area tests pass.
**VERIFIED**

### P2-3 — CallRecorder path handling
Bytes/PathLike paths; failed syscalls resolve path from fd; fd map not
updated after rename. Fixed path normalization with `os.fspath`/`fsdecode`;
failed fd calls were already covered by P1-10. The fd-map-after-rename
subitem is intentionally **obsolete**: P1-5 uses `fd_derived` plus the DAG
rename timeline instead. **FIXED**

### P2-4 — CallRecorder return values
`read` returns 0 instead of length; `listdir` synthetic records use
`ret=0`. Fixed: reads report byte length; synthetic `getdents64` reports
entry count. **FIXED**

### P2-5 — PID→client attribution
`session.py:210-226` last-wins; `client=0` fallback. Fixed: child requires
strict `^client[0-9]+$` tid; session uses first-wins pid mapping, marks
conflicting pids ambiguous and leaves their events unattributed; call
client indices are range-checked. **FIXED**

### P2-6 — `testdir_ino` preference
`fs_md.py:75-84` first snapshot with `"."`, not necessarily snapshot 0;
stat all mounts when falling back. Fixed: snapshot 0 preferred, fallback
diagnostic, all-mount stat fallback with mismatch reporting. **FIXED**

### P2-7 — Coverage CSV totals
`session.py:270-281` per-round union vs summary cumulative; align or
document. Fixed: `cli_total/srv_total` are cumulative distinct PCS;
`*_new` remain per-round. **FIXED**

### P2-8 — Summary fields
Missing `dag_semantics`, `dag_vertices_total`, `dag_hb_total`,
`dag_cc_total`. Fixed: fields added and updated only after a successful
dag.csv append. **FIXED**

### P2-9 — Close temp round
`session.py:161-166` does not discard `round_dir`; Ctrl-C leaves
`feedback_tmp/round-*`. Fixed: `close()` now best-effort removes a residual
`round_dir` after stopping daemons. **FIXED**

### P2-10 — Tests
Add disabled/no-op, KCOV/ucov failure, listdir, bytes paths, rename fd map,
path2 escape, child exceptions, malformed JSONL, temp cleanup. Batches 1-4
plus post-review tests added KCOV/ucov bounds,
bytes/PathLike/failed-fd/listdir, rename timeline, path2 escape, child exit
codes, malformed JSONL, session cleanup/readiness/
liveness, DAG nil-Meta and merge-view normalization tests. KCOV unavailable
and truncated samples now have session diag tests. A dedicated
disabled-session/no-op test is still missing. **PARTIAL**

### P2-11 — NFS drops
`nfs_drop_count` not read/emitted. Fixed: `horcrux-trace` accepts `--stats`,
sums the per-CPU `nfs_drop_count` map at exit and writes
`round_dir/trace.stats.json`. The reader uses the same fixed 256-slot
possible-CPU buffer as EIFuzz/Monarch, with no guessed CPU-count fallback;
`available:false` plus an error string is emitted when the map, CPU count,
or lookup fails, so a failed read is not mistaken for a true zero. Python
adds a diag for `available:false`, for nonzero drops, and for a missing stats
file after the NFS tracer reached ready; before ready it stays quiet to avoid
startup-failure noise. Drop accounting is diagnostic-only, matching
EIFuzz/Monarch: it does not invalidate an otherwise consistent round.
**IMPLEMENTED-NOT-BUILT (native rebuild/smoke pending)**

### P2-12 — `nfs_trace.h` symbol
Header declares `nfs_trace_filter_comm`; BPF defines `nfs_filter_comm`.
Fixed: header now declares `nfs_filter_comm`. **FIXED**

### P2-13 — Build gaps
`native/Makefile` lacks `ucov` target/deps/clean; Horcrux ucov Makefile now
has GCC 14 flag; `dfs-usp-gcc` not built. Fixed: top-level `ucov` target
delegates to the ucov Makefile, `clean` delegates/removes it, and
`usp-gcc` is an explicit target (not forced into default `all`). BPF
objects now also depend on their local `*_trace.h` and `vmlinux.h`, and
`horcrux-trace-gfs` depends on `glusterfs_trace.h`, so header-only wire
changes trigger a rebuild. **IMPLEMENTED-NOT-BUILT (Linux build pending)**

### P2-14 — Empty DAG/sched bit
`ComputeFeedback` returns the FNV basis for empty pairs and the session
counts it once as a monarch-back schedule bit. This matches
`Monarch-master-back`; EIFuzz differs (it only sets `DagScheduleBit` when
`pairBits>0`). Horcrux keeps monarch-back semantics; no code change.
**VERIFIED (baseline parity)**

### P2-15 — HMDFS `merge_view` double prefix
`compat.go:53-59`: exact `merge_view` becomes `merge_view/merge_view`.
Fixed defensively: leading `./` and `/` are removed before the root/prefix
check, so the exact `merge_view` root stays `merge_view` and ordinary paths
still receive exactly one `merge_view/` prefix. Normal FileTree generation
cannot emit the TOP itself (`_valid_test_path` rejects it), so this is a
helper-contract fix for external/handcrafted DAG input, not a normal fuzz
path. A direct unit test covers the normalization table; no synthetic
root-vertex integration test is added. **FIXED (defensive; Linux `go test`
pending)**

### P2-16 — Go compat
`matchEventToCall` derefs `call.Meta.Name` without nil check; dead/stub
`resolveFdToPath`; `gofmt` not run. Fixed: `callName()` treats nil call/Meta
as `""` and is used by `matchEventToCall`, `nearestWindowOfFunc` and vertex
naming. The dead `resolveFdToPath` stub and its unreachable `v.Path == ""`
branch are removed; the recorder already resolves fd paths and `FdDerived`
still drives the rename timeline, so behavior is unchanged. Tests cover nil
call/Meta, nearest-window fallback, and `BuildVertices` diagnostics; `gofmt`
is clean. **FIXED (Linux `go test` pending)**

### P2-17 — GFS JSON xattr
`horcrux-trace-gfs.cc` writes path/path2 but not `xattr`; README/CLI
schema lists it. Fixed: `write_events()` now emits the already-collected
`xattr_name` using the existing JSON escaper. The Go parser already
accepts `xattr`. **IMPLEMENTED-NOT-BUILT (native rebuild/smoke pending)**

### P2-18 — GlusterFS brick host `127.0.0.1`
VM check: `gluster volume create ... 127.0.0.1:/bricks/...` is rejected by
the CLI (`cli-cmd-parser.c:131`). Use the hostname or a non-loopback IP;
`force` does not bypass. Fixed: `single-host-multi-client.md` §3.2 now sets
`BRICK_HOST` from the primary non-loopback address and uses it for all three
bricks. FUSE mount examples keep `127.0.0.1`, which is valid for the client
mount.
**FIXED (docs only)**

### P2-19 — Old two-level paths
`test_dfs_fuzzer/smf` changed to `test_dfs_fuzzer` for NFS/GFS; HMDFS stays
`merge_view`. Historical Ceph note in `docs/glusterfs-nfs-adaptation-plan.md`
left as-is. **FIXED**

### P2-20 — `--glusterfs-bin` naming
Baseline target is `GLUSTERFS_FUSE_SO` = `.../mount/fuse.so`, not the
`glusterfs` executable. Horcrux flag is `--glusterfs-fuse-so`.
**FIXED (design/config/docs)**

### P2-21 — Dead code
Removed `top = join(self.tmp_dir, "smf")` and commented `set_top`/`FileTree`
from `dfsFuzzer.py`. `tmp_dir` kept; it drives `invoke_logs-*.log` and
thread-ready files, set to `config.run_dir` in `setUp`. **FIXED**

### P2-22 — Trace root default
`config.py` now defaults `glusterfs_trace_root="test_dfs_fuzzer"`; README
updated. **FIXED**

### P2-23 — FileMeta.ino
Added defaulted last field; `_make_meta` fills `st_ino` (lstat for
symlinks); `compare_meta` ignores it. **VERIFIED**

### P2-24 — Go core parity
`dag.go`/`dag_nfs.go` byte-identical to back (package only);
`dag_glusterfs.go` only symlink helper changes; fsMd/inoKey/NFS root seed/
GFS pathSize/symlink IsDir/pair hash unchanged. **VERIFIED**

### P2-25 — GFS trace stats
`horcrux-trace-gfs` printed `merged/final_events/missing_*/dropped` counters
only to stderr, which Python discards. Fixed minimally: `--stats` writes the
existing userspace counters (`merged`, `final_events`, `dropped`,
`missing_d/r/s`, `drop_xattr/drop_lookup`, `out_of_root`,
`path2_out_of_root`, `unmapped_opcode`) to `trace.stats.json`, and
`feedback/tracer.py` records `dropped`/`missing_*` as diag. The minimal
schema intentionally does **not** cover BPF ring-reserve failures; those
still need a per-CPU GFS drop map. **IMPLEMENTED-NOT-BUILT (native rebuild/
smoke pending)**

---

## 6. Decisions recorded in this review

1. **GlusterFS ucov separation** — strict separation is the goal. The
   final design (§3.7) uses symmetric roles in the Horcrux `libucov` copy:
   `UCOV_ROLE=server` skips the client spec FIFO and uses the 210 unspec
   areas; `UCOV_ROLE=client` skips `/root/areas` and uses the client spec
   areas. Each mount gets its own `UCOV_SPEC_FIFO`; no warm-up and no
   in-band registry.
2. **GlusterFS topology** — 1 glusterd + 3 local bricks + one replica-3
   volume + 3 FUSE mounts of the same volume.
3. **Story paths** — one level: `/mnt/gfsA|B|C/test_dfs_fuzzer`;
   NFS `/mnt/nfsA|B|C/test_dfs_fuzzer`; HMDFS `<mount>/merge_view`.
4. **GFS tracer** — single tracer + `gpid` for mount isolation (still to
   implement).
5. **GFS trace root** — `test_dfs_fuzzer` default; tracer strips it before
   DAG; Go helper does not hardcode it.
6. **HMDFS node-up** — quoted params are required (cids + `;`).
7. **GlusterFS/NFS node-up** — unquoted params; fixed in current and back.
8. **Copy principle** — upstream EIFuzz/Monarch code is read-only; changes
   go into a Horcrux copy with provenance (`native/ucov/README.md`).

---

## 7. Fixed in this pass (working tree)

- `syz_failure_up` DFS-specific quoting (current + baseline).
- Baseline `reconfigure_dfs` DFS-specific quoting.
- P0-1 workload comm (`prctl(PR_SET_NAME, "horcrux-cli")`) and exact
  HMDFS/NFS BPF comm filters.
- P0-2 NFS remote KCOV 24-byte `kcov_remote_arg` + static asserts and
  failure-path cleanup.
- P0-4 optional `--bpf`: Python omits empty flag; GFS tracer falls back to
  `default_bpf_path()` for null/empty paths.
- P1-4 HMDFS `ATTR_SIZE` `1<<10` → `1u<<3` in EIFuzz, baseline Monarch and
  Horcrux (deliberate upstream fix; BPF rebuild pending).
- P1-1 GFS `gpid` wire fields and `(gpid, unique)`/`(gpid, nodeid)` keys;
  ctl/path wire sizes 48/1208; final JSON adds `gpid`.
- One-level TOP for NFS/GFS; docs/restore examples/RUN_NFS.
- `glusterfs_trace_root` default `test_dfs_fuzzer`.
- Removed dead `top`/`smf` defaults from `dfsFuzzer.py`.
- Horcrux `libucov` final role/spec-FIFO/short-read changes (`native/ucov`).
- `native/ucov/bootstrap.py` and rewritten `native/ucov/README.md`.
- P0-3 Python adoption in `feedback/ucov.py`, `feedback/session.py`,
  `dfsFuzzer.py`; P1-8/P1-11/P1-14 failure semantics.
- Windows tests: 115 tests OK, 1 skipped; Linux build/deploy/smoke pending.

---

## 8. Verification status

- Python: 115 tests OK, 1 skipped (symlink on Windows); py_compile pass.
- Go: `GOOS=linux go build ./...`, `go vet ./...` pass.
- C/C++: not compiled on Windows; P0-1 BPF objects, P0-2 cov server,
  P0-3 `libucov`, P0-4/P1-1 `horcrux-trace-gfs` + GFS BPF and P1-4 HMDFS
  BPF (EIFuzz/baseline/Horcrux) need a Linux rebuild.
- Linux smoke: pending for P0-1..P0-4 and all P1/P2 runtime items.
- Git: changes are uncommitted; several new docs/config files are
  untracked. Stage by explicit file, not `git add -A`.

---

## 9. Recommended next order

1. **P0-1** comm/prctl + BPF exact comm — implemented; Linux BPF
   rebuild/events smoke pending.
2. **P0-2** NFS KCOV struct — implemented; Linux `horcrux-cov-server`
   build/ioctl smoke pending.
3. **P0-4** GFS default BPF — implemented; Linux `make gfs`/default-path
   smoke pending. **P1-4** HMDFS `ATTR_SIZE` — patched in EIFuzz,
   baseline and Horcrux; BPF rebuild/`truncate` smoke pending. **P1-1** GFS
   `gpid` — implemented; GFS BPF/tracer rebuild and three-mount smoke pending.
   **P1-2** trace root is fixed.
4. **P0-3** final §3.7: symmetric `UCOV_ROLE`, `UCOV_SPEC_FIFO`,
   bootstrap, Python pool adoption, build/deploy, Linux smoke.
5. **P1-3** collection window; **P1-8/9/10/11** session/recorder robustness.
6. **P1-5/6/7** DAG path/tolerance; **P1-13** sched metrics.
7. P2 cleanup/tests.
8. Linux smoke after each native/session batch.
