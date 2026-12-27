# Horcrux: single-host DFS metadata fuzzer

> Status: current entry point. Last reviewed: 2026-12-19.
> Documentation map: [`../docs/README.md`](../docs/README.md).

This directory is a port of the Horcrux command engine to a single host
with one local mount per fuzzing client.  `dfs_type` selects the
metadata comparison rules and DFS-specific command pool; mount/process
handling is shared across HMDFS, GlusterFS, NFS, and OrangeFS.

Single-host multi-client/multi-peer setups for all three DFS types are
documented in
[`../docs/single-host-multi-client.md`](../docs/single-host-multi-client.md).

## Documentation

- GlusterFS single-host manual preparation / standalone fuzzer resume:
  [`restore/GLUSTERFS_MANUAL_SETUP.md`](restore/GLUSTERFS_MANUAL_SETUP.md)
- GlusterFS 72h segmented campaign / recovery / state:
  [`restore/GLUSTERFS_CAMPAIGN.md`](restore/GLUSTERFS_CAMPAIGN.md)
- NFS single-host 3-mount 48h standalone runbook:
  [`RUN_NFS_48H.md`](RUN_NFS_48H.md)
- NFS 72h segmented campaign / recovery / state:
  [`restore/NFS_CAMPAIGN.md`](restore/NFS_CAMPAIGN.md)
- HMDFS 72h segmented campaign / recovery / state (single-host local3):
  [`restore/HMDFS_CAMPAIGN.md`](restore/HMDFS_CAMPAIGN.md)
- OrangeFS 72h segmented campaign / recovery / state (single-host 3-server / 3-client):
  [`restore/ORANGEFS_CAMPAIGN.md`](restore/ORANGEFS_CAMPAIGN.md)
- Host-side VM watchdog (generic engine + NFS, HMDFS, OrangeFS & GlusterFS backends; guest recovery
  and startup helper scripts): [`../docs/horcrux-vm-watchdog.md`](../docs/horcrux-vm-watchdog.md)
- HMDFS/GlusterFS/NFS/OrangeFS restore scripts:
  [`restore/README.md`](restore/README.md)
- Feedback design, output and resume semantics:
  [`../docs/horcrux-feedback-measurement.md`](../docs/horcrux-feedback-measurement.md)
- Native tracer and libucov:
  [`native/README.md`](native/README.md),
  [`native/ucov/README.md`](native/ucov/README.md)
- Historical multi-VM plans and review snapshots are marked in
  [`../docs/README.md`](../docs/README.md).

## Requirements

- Linux (the fuzzer uses `multiprocessing` fork semantics).
- Python 3.8+.
- No `tree` binary is required; the in-memory tree uses `os.scandir`.
- The initial tree must already be present under each mount before start.

The Python fuzzer scans the mounted TOP; the `shared.file`/`shared.dir`/
`shared.tmpdir`/`empty_dirs.info` manifests used by the EIFuzz/Monarch Go
pipeline are not read here.  For GlusterFS, the fuzzer `--mounts` paths
must be the TOPs (`<mount>/test_dfs_fuzzer`), while
`setup_glusterfs.py --mounts` takes the FUSE mount roots.

## Initial tree

The default mode uses an externally provisioned tree:

```bash
# GlusterFS / NFS: one shared volume, three independent client views
# (use your own generator parameters; --num-large-files 0 disables the
# 1100-file dcache directory, which this experiment does not use)
python3 generate_test_files.py shared --seed 20261129 --num-large-files 0

# NFS
rsync -a --delete shared/ /mnt/nfsA/test_dfs_fuzzer/

# GlusterFS (if using the gfsA/B/C layout)
# rsync -a --delete shared/ /mnt/gfsA/test_dfs_fuzzer/

# HMDFS: one tree per node/share; TOP is the auto-generated merge_view
python3 generate_test_files.py node0 node1 node2 --seed 20261129 --num-large-files 0
rsync -a --delete node0/ /mnt/hmdfsA/merge_view/
rsync -a --delete node1/ /mnt/hmdfsB/merge_view/
rsync -a --delete node2/ /mnt/hmdfsC/merge_view/
# If merge_view is not writable for provisioning, seed HMDFS_SOURCES[i]
# instead; the fuzzer TOP remains merge_view.
```

For the shared-local HMDFS mode, provision **one** tree and mount that
same source at all three HMDFS mount points; see
[`restore/README.md`](restore/README.md#hmdfs-shared-local-agentless).

Set the same `--seed` for every run that must start from the same tree.
Do not run two fuzzer instances against the same mount set concurrently.

## Run

```bash
python3 dfsFuzzer.py \
  --dfs-type hmdfs \
  --mounts /mnt/hmdfsA/merge_view \
           /mnt/hmdfsB/merge_view \
           /mnt/hmdfsC/merge_view \
  --initial-tree generated \
  --duration 48h \
  --seed 20261129 \
  --restore-cmd 'bash /opt/horcrux/restore/restore_hmdfs.sh' \
  --restore-conf /opt/horcrux/restore/restore.conf
```

`--restore-cmd` is invoked only after a confirmed inconsistency (and for
the periodic baseline recheck).  It must restore **all** configured mounts;
the driver exports `HORCRUX_MOUNTS`, `HORCRUX_RUN_DIR`, `HORCRUX_DFS_TYPE`
and `HORCRUX_TOP_MARKER`, then runs one verification oracle after the
per-DFS settle.  Use the matching per-DFS script below; `--restore-conf`
is exported as `HORCRUX_RESTORE_CONF`.  If omitted, a dirty baseline is
recorded and the run continues with signature deduplication.

The lab-specific NFS 48h command and restore paths are recorded in
[`RUN_NFS_48H.md`](RUN_NFS_48H.md).

The original 200-directory + 200-file preprocessing is still available.
`--top-marker` must be a substring present in every mount path; for the
HMDFS `merge_view` layout above that is `merge_view`:

```bash
--initial-tree horcrux --top-marker merge_view
```

For NFS/GlusterFS TOPs that contain `test_dfs_fuzzer`, the default
`test_dfs_fuzzer` is correct.  The marker is used by this preprocessing
mode, the cleanup guard, and as a fallback for the restore scripts'
`TOP_GUARD_MARKER`; generated-tree fuzzing itself does not need it.

## Consistency checks

Before the first fuzzing round, the fuzzer runs one startup check on the
initial tree.  If the configured mounts still disagree after the
configured number of attempts (five by default), the run aborts (see
``startup_diff.txt``); use ``--skip-initial-check`` to bypass this guard.
At the default five checks, an inconsistent initial tree takes 55 s
(NFS), 70 s (HMDFS), or 50 s (GlusterFS) to abort.

Each normal round is checked up to five times.  The first check waits the
per-DFS settle; each retry after that waits a fixed ten seconds:

- HMDFS: 30 s first check, then 40/50/60/70 s.
- NFS: 15 s first check, then 25/35/45/55 s.
- GlusterFS: 10 s first check, then 20/30/40/50 s.
- OrangeFS: 10 s first check, then 20/30/40/50 s.

The times above are oracle waits; ``confirm_period`` also includes the
2 s start delay and execution time, so CSV values are larger.

The first check that sees agreement ends the round.  If a check still
sees a diff, the next one waits ten seconds; after the configured number
of failed checks (five by default) the mismatch is treated as a bug.

The driver records both timings in ``consistency.csv``:

- ``period`` is the execution interval (``exec_end - exec_start``);
- ``confirm_period`` is Horcrux's feedback clock, measured from
  ``exec_start`` to the final consistency check (including the first
  settle and all retries), but excluding restore.

Horcrux's original guidance uses a single global high-water mark
``max_period``.  The table is updated only when a clean round's
``confirm_period`` is at least the previous maximum; every selected
``(root, parallel)`` pair then gets +1.  There is no per-group duration,
no decay, and no exploration bonus; it never resets during a run.  Clean
bug rounds are eligible (the original updater runs after the oracle loop
regardless of pass/fail), but any round that starts with a dirty baseline
is excluded, even if it finds a new diff, because its quick 2 s check is
not comparable.

While the baseline is already known dirty, only one quick check (2 s) is
performed to look for *new* diffs; otherwise every round would pay the
full first-check settle.  If a new path/field signature appears, one
extra 10 s confirmation is run before the bug is recorded and restored.

When overriding ``--oracle-settle-sec`` for paper-exact timing, pass
``--restore-settle-sec`` and ``--restore-retry-settle-sec`` explicitly.
Otherwise the restore verification inherits the short oracle settle;
use 15/25 for NFS, 30/40 for HMDFS, and 10/20 for GlusterFS.

The guidance columns appended to ``consistency.csv`` are
``confirm_period,max_period,updated,update_count,dirty_start``.
``dirty_start`` is 1 when the baseline was already dirty at the start of
the round; those rows never advance the table.  ``summary.json`` reports
``max_period``, ``update_count``, ``last_update_iteration``,
``updated_cells`` and ``total_cells``.

``update_count`` counts update events (rounds that advanced the
high-water mark); ``updated_cells`` counts distinct table cells whose
weight is greater than 1.  The first nine CSV columns are unchanged;
scripts that require exactly nine columns must be updated.  Use
``confirm_period``, not ``period``, as the Horcrux-style duration.

If the oracle raises (for example, a transient mount/stat error), the
driver logs the traceback, writes an ``ORACLE_ERROR`` row with
``aborted=1`` and the actual elapsed oracle/confirm time, keeps the
guidance state unchanged, and continues.  Three consecutive oracle
errors stop the run.

After a confirmed mismatch the driver records the bug, runs
``--restore-cmd`` (the matching per-DFS script below), waits the
first restore settle, and runs one verification.  If that fails, it
retries the restore once after one additional 10 s settle; if that also
fails, the run sets ``baseline_dirty`` and continues with signature
deduplication.

## Restore per DFS

Recovery is DFS-specific; pass the matching script in `restore/`:

| DFS | restore script | behavior |
|---|---|---|
| HMDFS | `restore/restore_hmdfs.sh` | stop agents, unmount, rsync 3 sources, remount, start agents |
| HMDFS shared-local | `restore/restore_hmdfs_shared.sh` | unmount 3 views, rsync 1 source, remount 3 views, no agents |
| GlusterFS | `restore/restore_glusterfs.sh` | one client-side `rm -rf + rsync`, no unmount/volume restart |
| OrangeFS | `restore/restore_orangefs.sh` | one client-side `find -delete + rsync`, no unmount/server restart |
| NFS | `restore/restore_nfs.sh` | server-side export-directory `rm -rf + rsync`, no client unmount/nfsd restart |

The single-host three-client topologies behind these rows (GlusterFS
3-brick/3-FUSE, HMDFS local3, NFS 3 `nfs_client`) are recorded in
[`../docs/single-host-multi-client.md`](../docs/single-host-multi-client.md).

For GlusterFS, run `restore/setup_glusterfs.py` once to create/mount the
three FUSE clients and (optionally) seed TOP/baseline.  Normal
`restore_glusterfs.sh` only performs the logical first-TOP rsync; it checks
that all `HORCRUX_MOUNTS` are on active GlusterFS mounts and never remounts.
The setup also starts `native/ucov/broker.py` so the server FIFOs stay
open, and passes the client shmids with `UCOV_SPEC_SHMS`.

```bash
# HMDFS
--restore-cmd 'bash /opt/horcrux/restore/restore_hmdfs.sh' \
--restore-conf /opt/horcrux/restore/restore.conf

# HMDFS shared-local (one source, three mounts, no agents)
--restore-cmd 'bash /opt/horcrux/restore/restore_hmdfs_shared.sh' \
--restore-conf /opt/horcrux/restore/restore_hmdfs_shared.conf

# GlusterFS
--restore-cmd 'bash /opt/horcrux/restore/restore_glusterfs.sh' \
--restore-conf /opt/horcrux/restore/restore.conf

# OrangeFS
--restore-cmd 'bash /opt/horcrux/restore/restore_orangefs.sh' \
--restore-conf /opt/horcrux/restore/restore.conf

# NFS
--restore-cmd 'bash /opt/horcrux/restore/restore_nfs.sh' \
--restore-conf /opt/horcrux/restore/restore.conf
```

HMDFS shared-local mode mounts one lower source at three mount points and
does **not** start agents.  It is a local-only configuration: the three
mounts share the same lower directory and do not exercise remote/merge
peers, so keep its statistics separate from the three-source/three-agent
HMDFS runs.  The restore script canonicalizes paths, refuses to unmount
non-`hmdfs` mount points, and attempts to remount the views if rsync,
sync or drop-caches fails.  Verify on the VM that HMDFS can mount the
source without an agent before using it.

TOP is the fuzzer's `--mounts` path; baselines contain TOP's contents.
Details, all placeholders and mapping examples are in
[`restore/README.md`](restore/README.md).  Every restore script also
supports `--dry-run` / `HORCRUX_RESTORE_DRY_RUN=1` for read-only config validation.

## Output

Each run creates ``runs/<dfs>_<timestamp>_<seed>/``:

- ``config.json``, ``seed_tree.json``, ``summary.json``;
- ``driver.log`` and one ``invoke_logs-clientN.log`` per client;
- ``consistency.csv`` (one row per round);
- ``diagnostics.csv`` (oracle, confirmation and restore diagnostics,
  plus GlusterFS nlink/mtime B-class fields);
- ``bugs/<bug_id>/`` with ``program.json``, ``diff.txt`` and the three
  raw snapshots.  Bug rounds keep only these reproduction artifacts; they
  do not produce coverage/DAG feedback files.
- when feedback is enabled, the feedback root (default: the run directory)
  may hold ``coverage.csv``, ``dag.csv`` (only when ``--dag-bin`` is set),
  ``collector_failures.jsonl``, ``feedback_diags.jsonl`` (only when
  close-time diagnostics were recorded) and, unless disabled,
  ``manager.log``.  ``manager.log`` gets one cumulative stats line per
  interval: ``executed``, ``cliCover``, ``srvCover``, ``dagPairs``,
  ``dagSched``, ``dagVertices``, ``dagHB``, ``dagCC`` and ``bugs``.  It is
  the Horcrux analogue of the periodic ``syz-manager.log`` stats;
  ``dag.csv`` is the structured per-round analogue of EIFuzz ``dag.log``.
  ``executed`` counts workload rounds that reached ``end_exec`` (including
  aborted/oracle-error rounds, excluding pre-execution skips); ``summary.json``
  records the same count as ``rounds_executed`` and the loop attempt count as
  ``iterations``.  A manager.log write failure is reported immediately through
  ``driver.log`` and recorded in ``feedback_diags.jsonl`` at close.
  Feedback also appends ``feedback_state.jsonl`` in the feedback root.  It
  stores the distinct client/server PCs, DAG pair hashes, schedule bits,
  round/progress counters, cumulative DAG totals and the per-round sample
  counts and DAG hash lists needed to rebuild ``coverage.csv``/``dag.csv``.
  The journal is
  committed before the CSV; ``close()`` reconciles both CSVs from the
  journal, and after a crash the next resume replays the missing CSV rows.
  After a crash, start with the same ``--run-dir``/``--feedback-dir`` plus
  ``--resume-feedback`` (which requires ``--collect-feedback``) to continue
  the cumulative coverage/DAG counters and CSV iteration numbers.  State is
  retained even with ``--feedback-keep summary``.  A feedback root that
  already contains state, CSVs, logs or raw rounds refuses to start without
  ``--resume-feedback``; use a new run directory for a fresh campaign.
  Resume is only meaningful for the same instrumented
  DFS/``libucov``/FUSE/``horcrux-dag`` build and the same GlusterFS volume:
  coverage PCs are address-based and become incomparable after a rebuild.
  On resume, ``--max-iterations`` continues from the last journalled round
  (pure pre-execution skips after that round are not recorded), and
  ``--duration`` is per-process, not cumulative.  This resumes
  statistics only, not the command map, RNG or corpus.  For a full resume,
  reuse both the same ``--run-dir`` and the same ``--feedback-dir`` (or just
  the same ``--run-dir`` when feedback uses the default root).  The feedback
  root stores ``feedback_state.jsonl``, ``coverage.csv``, ``dag.csv`` and
  ``manager.log``; the run directory stores ``config.json``,
  ``seed_tree.json``, ``summary.json``, ``driver.log``, ``consistency.csv``
  and ``diagnostics.csv``.  Reusing only the feedback root continues the
  feedback statistics but starts new run-directory artifacts.  The feedback
  root must still contain a non-empty ``feedback_state.jsonl``.
  ``--resume-feedback`` also requires an explicit ``--run-dir`` or
  ``--feedback-dir``.  Keep the original feedback collection flags
  (``--dag-bin``, trace/FUSE options, ``--feedback-keep``) so new rounds
  collect the same data.  A resume rewrites
  ``config.json``/``seed_tree.json`` and may overwrite ``summary.json``;
  archive them first if needed.  See ``restore/GLUSTERFS_MANUAL_SETUP.md``
  for the full checklist.

Optional branch-coverage / event-level DAG collection is **off by default**
and does not feed the command map.  It is collected only for rounds that pass
the consistency oracle; bug rounds keep only their reproduction artifacts.
Collection closes immediately after the client workload, before the oracle:
``--trace-drain-ms`` defaults to 100ms and only covers the workload tail
(GlusterFS write-behind/trace flush), so oracle traffic never enters
coverage or DAG input.
Enable it with ``--collect-feedback``; ``--dag-bin`` points at the built
``dag_baseline/cmd/horcrux-dag`` helper, ``--trace-bin`` optionally names the
standalone native trace daemon, ``--server-cov-bin`` names the NFS remote
KCOV collector, and ``--feedback-dir`` overrides the output root (default:
the run directory).  ``--server-cov-socket`` attaches to a campaign-owned
persistent NFS collector daemon (added by ``run_nfs_campaign.py``; standalone
runs with only ``--server-cov-bin`` launch an owned daemon for the session).
GlusterFS client coverage is userspace ucov only, matching
EIFuzz/Monarch ``in_userspace=1``: the client child does not enable KCOV and
session coverage ignores any ``*.kcov.jsonl`` files; NFS and HMDFS keep
client KCOV.  For NFS/HMDFS the client KCOV sampler pauses around local
logging/call-recorder writes, ``os.urandom`` and workload sleeps so those
ext4/RNG/timer paths do not inflate DFS coverage; mount syscalls remain
sampled.  For GlusterFS, ``--glusterfs-fuse-so`` names the
instrumented ``fuse.so`` uprobe target, ``--trace-bpf`` optionally names the
GlusterFS BPF object (omit it to use the default
``../bpf/glusterfs_nfs/glusterfs_trace.bpf.o`` next to the tracer binary),
and ``--glusterfs-trace-root`` sets the prefix stripped from
GlusterFS FUSE paths (default: ``test_dfs_fuzzer``).  GlusterFS ucov
requires ``native/ucov/bootstrap.py`` and ``native/ucov/broker.py`` before
``glusterd``; clients use ``UCOV_SPEC_SHMS`` (``UCOV_SPEC_FIFO`` is a
compatibility identity/fallback) and ``UCOV_ROLE`` keeps server/client pools
separate.  See ``native/ucov/README.md``.  ``--feedback-keep raw|summary``
selects whether successful ``feedback/round-*`` raw data is retained;
``summary`` keeps
``coverage.csv``/``dag.csv``/``manager.log``/``feedback_diags.jsonl`` and
removes a raw round only after the raw, coverage and DAG stages all succeed
for a round that passed consistency (a failed or skipped DAG step keeps the
raw round for diagnosis; collector-not-ready or ``end_exec``-missing rounds
follow the existing discard/``collector_failures.jsonl`` path).  ``summary``
requires ``--dag-bin``, and a non-empty ``--dag-bin`` is resolved and
validated at startup.  ``--feedback-stats-interval-sec`` defaults to 10 and
sets the ``manager.log`` period; 0 disables it, and positive values must be
at least 0.1 seconds.  The DFS image is
expected to provide
KCOV-instrumented HMDFS/NFS and instrumented GlusterFS with ``libucov.so``;
Horcrux supplies the userspace collectors/loader.  The tracer and NFS
server collector write per-round ``trace.ready``/``server_cov.ready`` status
files before the workload starts.  The NFS collector requires
``protocol:1`` and ``enabled_handles:100`` in its ready status; a partial
enable (for example a single-threaded old binary exposing only 1 handle) is
an error, not a warning.  Rebuild native binaries and Python together
(``make -C native cov`` after changing the collector), because an old binary
without ``--daemon``/socket protocol is treated as unavailable.  Campaigns
start one collector daemon before the first segment and keep it alive across
all segments/recovery so sleeping ``nfsd`` threads remain armed; campaign
``--server-cov-socket`` is reserved and cannot be set in the fuzzer config.
Do not resume an old GlusterFS run-dir under the ucov-only client policy or
reuse the old NFS run-dir after the 100-handle fix; start new run directories.
Build the helper with:

```bash
cd dag_baseline/cmd/horcrux-dag
CGO_ENABLED=0 GOOS=linux go build -o horcrux-dag .
```

Its design and file layout are in
[`../docs/horcrux-feedback-measurement.md`](../docs/horcrux-feedback-measurement.md).

## Oracle policies

Ported from ``src/checker/conc-fs.go``:

| field | HMDFS | GlusterFS | NFS | OrangeFS |
|---|---|---|---|---|
| type | directory bit only | full `S_IFMT` | full `S_IFMT` | full `S_IFMT` |
| checksum | yes | yes | yes | yes |
| mode | no | `& 0777` | full mode | `& 0777` |
| size | no | regular files | non-directories | regular files |
| nlink | no | diagnostic | yes | diagnostic |
| mtime (sec) | no | diagnostic | yes | diagnostic |
| uid/gid | no | no | no | no |
| symlink target | no | normalized target | normalized target | normalized target |
| xattr | one-way subset | user.* bidirectional | user.* bidirectional | ignored (unsupported on `pvfs2fuse`) |

`FileMeta` stores the fields used by at least one consistency policy plus
``ino`` for the optional DAG collector; uid/gid are not collected (no policy
compares them).  Consistency comparisons ignore ``ino``.  Each client's raw
snapshot is the single collection point: the consistency checker canonicalizes
its own comparison copy, while the optional DAG helper receives a projected
``fsMd`` (``ino``/``mode``/``size`` only).

HMDFS conflict names (``_conflict_devN`` / ``_remote_directory``) are
canonicalized for comparison, but the raw names are kept in the runtime tree
and in the DAG view.  NFS ``.nfs<24hex>`` residue is filtered from both the
consistency comparison and the DAG projection.  Symlink targets are normalized
to mount-relative paths using any configured mount prefix, because Horcrux
creates absolute targets through the client's own mount prefix and all mounts
may share one exported tree.

## Notes

- The HMDFS command pool excludes ``symlink`` and ``hardlink`` to match
  the HMDFS ``enable_syscalls`` profile (no ``link``/``symlink``/
  ``readlink``).  NFS and GlusterFS keep the link operations.
- HMDFS ``merge_view`` only supports same-directory rename; a
  cross-directory rename returns ``EPERM``.  The fuzzer keeps the rename
  target in the source directory for HMDFS.  GlusterFS/NFS keep
  cross-directory rename targets.
- When a root-operation parameter is TOP itself or a direct child of
  TOP, parallel-operation selection excludes ``FATHER`` for that
  parameter.  Nested parameters still allow ``FATHER``, and the TOP
  mount root is never used as an operation target/source.
- ``--dry-run`` prints the configuration, mount existence, file/dir counts
  and ``st_dev`` without starting the fuzzer.  It does not invoke the
  restore scripts; use the scripts' own ``--dry-run`` for that.
- ``--serial`` runs the per-client operations one after another; use it as
  the non-interleaving baseline when classifying bugs.
- ``--run-dir`` must be outside every configured mount.  A run directory
  inside a mount would be picked up as part of the fuzzed tree, so the
  fuzzer rejects it at startup.  For the GlusterFS single-host layout,
  prefer a pre-created directory on a large local filesystem, e.g.
  ``/root/horcrux-runs/<campaign>``; keep it outside the OS mount roots,
  brick directories and baseline.  The fuzzer creates it if missing;
  reusing a non-empty feedback root requires ``--resume-feedback``.  The
  root image is shared by the OS, bricks, baseline and runs, so monitor
  free space and use ``--feedback-keep summary`` (with ``--dag-bin``) for
  long campaigns.
- ``--per-op-delay-sec`` defaults to 1 s.  During fuzzing, every
  ``create``/``mkdir``/``symlink``/``hardlink`` operation sleeps this long;
  use e.g. ``--per-op-delay-sec 0`` to disable it.  Generated-tree mode
  only removes the 200+200 preprocessing, not this per-operation delay.
- ``--max-files`` / ``--max-dirs`` are soft caps: when reached, the root
  ``create``/``mkdir`` is skipped for that round.  The cap does not run
  rsync or delete anything; parallel operations and bug-triggered restores
  can still change the tree.  ``0`` disables a cap.
- The fuzzer itself does not orchestrate mounts, agents, 5-run loops or
  DFS restarts.  The selected restore script handles DFS-specific actions
  (the HMDFS restore includes its own agent/mount cycle); start each run
  manually after restoring the seed tree.
