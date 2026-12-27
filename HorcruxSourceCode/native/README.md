# Native trace daemon contract

> Status: current native reference. Last reviewed: 2026-12-13.
> Documentation map: [`../../docs/README.md`](../../docs/README.md).

`feedback/tracer.py` can launch a standalone daemon through `--trace-bin`.
The daemon receives:

```text
horcrux-trace --out <round-dir>/events.jsonl --dfs <hmdfs|nfs> \
  --ready <round-dir>/trace.ready [--stats <round-dir>/trace.stats.json]
```

`--ready` is optional but required by the Python readiness handshake; the
daemon writes the status file after the BPF programs are attached.  NFS
`--stats` writes the summed per-CPU `nfs_drop_count` on exit:

```json
{"nfs_drop_count":0,"available":true}
```

If the drop map, CPU count, or lookup is unavailable, the file carries
`"available":false` and an `"error"` string instead of silently reporting
zero.  Drop counts are diagnostic only; they do not invalidate a round.

The bundled HMDFS/NFS loader writes the JSONL file directly.  GlusterFS uses:

```text
horcrux-trace-gfs --fuse-so <fuse.so> --bpf <glusterfs_trace.bpf.o> \
  --out <events.jsonl> [--trace-root <root>] [--ready <trace.ready>] \
  [--stats <trace.stats.json>]
```

and attaches uprobes to `fuse_dispatch`, `fuse_fop_resume`, `send_fuse_iov`
inside `fuse.so`.  OrangeFS uses:

```text
horcrux-trace-ofs --pvfs2fuse <pvfs2fuse> [--ucov-so <libucov.so>] \
  [--libfuse-so <libfuse.so.2>] [--bpf <orangefs_trace.bpf.o>] \
  --out <events.jsonl> [--trace-root <root>] [--ready <trace.ready>] \
  [--stats <trace.stats.json>]
```

and attaches uprobes/uretprobes to OrangeFS's 19 internal `pvfs_fuse_*`
handlers inside `pvfs2fuse` plus `__ucov_start`/`__ucov_stop` (caller PID)
and optional `fuse_lib_lookup` (`LOOKUP`/`GETATTR` split).  OrangeFS `--stats`
reports `raw_events`, `final_events`, `dropped`, `bpf_drop_count`,
`out_of_root`, `path2_out_of_root`, `drop_lookup`, `missing_pid`,
`kernel_release_zero_pid`, and `lookup_split`.

GlusterFS `--stats` writes the existing userspace
counters (minimal schema):

```json
{"available":true,"merged":0,"final_events":0,"dropped":0,
 "missing_d":0,"missing_r":0,"missing_s":0,"drop_xattr":0,
 "drop_lookup":0,"out_of_root":0,"path2_out_of_root":0,
 "unmapped_opcode":0}
```

This minimal schema does not include BPF ring-reserve failures; those still
need a separate BPF drop map.  The NFS server collector has two modes.  One-shot mode is kept for
manual smoke/backward compatibility:

```text
horcrux-cov-server --out <round-dir>/server.kcov.jsonl \
  --ready <round-dir>/server_cov.ready
```

Persistent mode (used by `run_nfs_campaign.py` across fuzzer segments) owns
one Unix-domain socket and keeps all 100 remote KCOV handles enabled:

```text
horcrux-cov-server --daemon --socket <sock> --ready <ready.json> \
  [--pid-file <pid>]
```

Each handle `0x30+i` is enabled and later disabled by its own pthread owner;
Linux KCOV allows only one remote KCOV per task.  Readiness is valid only
when `ready` is true, `protocol == 1`, and `enabled_handles == 100`; partial
enable is an error.  The socket line protocol is:

```text
RESET
  -> {"ok":true,"cmd":"reset","protocol":1,"enabled_handles":100}
COLLECT <round_id> <out_path>
  -> {"ok":true,"cmd":"collect","protocol":1,"round_id":N,"handles":100}
STOP
  -> {"ok":true,"cmd":"stop","protocol":1}
```

`out_path` is the remainder of the line after the second space (spaces are
supported).  `RESET` clears all handle areas; `COLLECT` snapshots raw PCs,
clears the areas, and atomically writes JSONL rows with real `round_id`.
One client connection is served at a time; EOF disconnects that client while
the daemon stays alive.  On `STOP`/signal/parent death the owner threads call
`KCOV_DISABLE` before the socket and pid files are removed.

Each line uses the fields consumed by `dag_baseline`:

```text
pid, prog_idx, func_id, ts_ns, entry_ts_ns, ret, ino, entry_ino,
off, size, mode, path, path2, xattr, truncated, nodeid
```

The Python side also exports `HORCRUX_TRACE_OUT` and `HORCRUX_TRACE_DFS` for
daemons that prefer environment configuration.  If no daemon is provided,
the DAG stage sees an empty event stream and records only the call/fsMd
diagnostics.

The GlusterFS userspace coverage runtime is the Horcrux copy under
`ucov/`; see `ucov/README.md` for provenance, the symmetric
`UCOV_ROLE`/`UCOV_SPEC_SHMS` separation, the server broker, bootstrap,
build and deploy steps.  Do not edit `src/instrument/ucov/` directly.
