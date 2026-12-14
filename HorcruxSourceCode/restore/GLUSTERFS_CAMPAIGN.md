# GlusterFS segmented campaign runbook

This runbook is for the current single-host, three-FUSE-client Horcrux
GlusterFS setup.  It is separate from the historical design/review notes.

## Why segments

The installed GlusterFS is an ASan build without `HAVE_ASAN_API`.  Its
synctask implementation uses `makecontext`/`swapcontext`; when a dynamically
created syncenv worker becomes idle for `SYNCPROC_IDLE_TIME` (600 seconds), it
exits and ASan fails its thread-stack CHECK (`asan_poisoning.cc:37`).  This is
an ASan/fiber incompatibility, not a Horcrux or GlusterFS data-path bug.

The short-term workaround is to keep every FUSE generation below 600 seconds:

- remount the three FUSE clients before each segment;
- run a 6-minute fuzzer segment;
- hard-stop at 510 seconds after remount (90-second ASan margin);
- resume the next segment with `--resume-feedback`.

The periodic health check is non-blocking: FUSE identity comes from
`UCOV_SPEC_FIFO` and the exact mount entry from `/proc/self/mountinfo`; it does
not run `findmnt` or stat a dead FUSE path.  The deadline is checked before
and after the probe and takes priority over an unhealthy result.  A hard
timeout uses one SIGINT and a short stop grace; `--remount`/`--rebootstrap`
force-stop the old FUSE clients by FIFO before slow server validation so the
old generation cannot stay alive into the 600s ASan window.

## `setup_glusterfs.py --remount`

`--remount` replaces only the three FUSE clients.  It does **not** stop
glusterd, bricks or the ucov broker and does not rebuild the ucov pool.

```bash
sudo python3 /home/HorcruxSourceCode/restore/setup_glusterfs.py \
  --remount --server "$BRICK_HOST" \
  --volume horcrux-test-volume \
  --mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC \
  --fifos /root/shmID-tid-A /root/shmID-tid-B /root/shmID-tid-C
```

It requires:

- glusterd active;
- volume `Started`;
- three online bricks;
- existing ucov pool and broker;
- no `dfsFuzzer.py` process.

A dead FUSE mount is detected by exact target (`findmnt -M` or
`/proc/self/mountinfo`), not by `findmnt -T` (which can resolve a parent
mount).  FUSE clients are force-stopped only through their per-mount
`UCOV_SPEC_FIFO` identity.  The campaign now force-stops those clients at
the start of `--remount`/`--rebootstrap`, before brick/ucov validation and
unmount path resolution, so a slow validation cannot keep the old FUSE
generation alive.

## Campaign runner

The runner is `HorcruxSourceCode/run_glusterfs_campaign.py`.  It expects a
JSON fuzzer config:

```json
{
  "fuzzer": "/home/HorcruxSourceCode/dfsFuzzer.py",
  "args": [
    "--dfs-type", "glusterfs",
    "--initial-tree", "generated",
    "--seed", "1",
    "--restore-cmd", "bash /home/HorcruxSourceCode/restore/restore_glusterfs.sh",
    "--restore-conf", "/home/HorcruxSourceCode/restore/restore.conf",
    "--collect-feedback",
    "--feedback-keep", "raw",
    "--dag-bin", "/home/HorcruxSourceCode/bin/horcrux-dag",
    "--trace-bin", "/home/HorcruxSourceCode/bin/horcrux-trace-gfs",
    "--server-cov-bin", "/home/HorcruxSourceCode/bin/horcrux-cov-server"
  ]
}
```

The runner appends `--top-marker`, `--mounts`, `--run-dir`, `--duration`,
optional `--feedback-dir`, and `--resume-feedback` when a feedback state
exists.  It also passes `--stop-on-bug` and a campaign-owned `--stop-marker`,
so the fuzzer records the bug and exits before the campaign rebootstraps.
If the fuzzer config explicitly sets `--top-marker`, it must match the
campaign `--top-marker`.  The runner rejects fuzzer args that would conflict
with these.

```bash
sudo python3 /home/HorcruxSourceCode/run_glusterfs_campaign.py \
  --run-dir /root/horcrux-runs/gfs_campaign3 \
  --feedback-dir /root/horcrux-runs/gfs_campaign3 \
  --mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC \
  --top-marker test_dfs_fuzzer \
  --fuzzer-config /root/gfs_campaign3.fuzzer.json \
  --setup-server "$BRICK_HOST" \
  --setup-volume horcrux-test-volume \
  --segment-sec 6m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 510 \
  --initial-rebootstrap \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

`--initial-rebootstrap` and `--initial-seed-source` are only for a fresh
run.  The runner refuses them when the run-dir/feedback-dir already contain
a feedback state or a `guidance_state.json`; use a new directory.  Add
`--initial-reset-ucov` only when server coverage must also start from zero:

```bash
  --initial-rebootstrap \
  --initial-reset-ucov \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

To resume an existing run-dir, use the same command **without** any
`--initial-*` flags.  If `campaign/recovery_pending.json` exists, the first
action is that recovery; otherwise the first action is a normal `--remount`.
Cumulative feedback/guidance continue.

## Recovery

The campaign always has a `recover(reason)` path:

```text
stop the current fuzzer segment
-> write campaign/recovery_pending.json
-> setup --rebootstrap
-> restore the initial tree
-> same run-dir --resume-feedback
```

Recovery triggers:

- suspected oracle bug (`--recover-on-bug`, default on);
- real ASan (`--recover-on-asan`, default on);
- hard mount-age timeout (`--recover-on-timeout`, default on);
- normal remount failure;
- repeated mount failures: `unhealthy` or fuzzer `stop_reason ==
  "oracle_errors"` (`--mount-failure-escalate-after`, default 2).

A single `unhealthy`/`oracle_errors` segment takes the cheap path first: a
normal `--remount` (which still validates glusterd, volume, bricks, ucov
pool/broker and server areas; any failure escalates to recovery).  A
persisted `consecutive_mount_failures` counter resets only on a segment with
no mount failure or after a successful recovery; after
`--mount-failure-escalate-after` consecutive mount failures the campaign
writes a pending recovery and does a full rebootstrap + tree restore.  The
same mount-failure path also respects `--max-recovery-streak`.

A known 600-second fiber ASan is infra, not a finding: it is recorded and
the next segment uses a normal `--remount`; it does not stop the campaign and
does not increment/escalate the mount-failure counter.

The tree restore source is chosen in this order:

1. `--recovery-seed-source` (for a resumed campaign);
2. the fuzzer config's `--restore-cmd` / `--restore-conf` (available on every
   invocation);
3. `--initial-seed-source` during the initial invocation.

If none is available, the campaign refuses to start.  The same run-dir and
the same seed/build/volume keep cumulative feedback continuous.

By default `--rebootstrap` is tried without `--reset-ucov`.  If it fails and
the setup log shows a ucov/pool/shm/broker error, the campaign retries once
with `--reset-ucov` and records a new server/client coverage epoch.
`--recover-reset-ucov` controls this:

```text
never            never retry with --reset-ucov
on-ucov-failure  retry only for a ucov/pool/shm/broker error (default)
always           use --reset-ucov on the first attempt
```

Recovery limits:

```text
--max-recovery-failures 3
--max-recovery-streak 10
```

- `failures`: recovery command, seed/restore, or the next fuzzer startup
  failed.  A successful recovery alone does **not** reset this counter; it
  is reset once the next fuzzer actually starts fuzzing (proved by
  `fuzzer_started.json` written after the startup check and guidance/CSV
  initialization, or by a final summary with `startup_allowed=true` and no
  guidance save error).  A later hard timeout, ASan or new
  bug still counts as a started segment and is handled by the streak
  counter.
- `streak`: consecutive recoveries with no normal-duration segment and no
  new oracle bug, DAG pair hash, DAG sched bit, or client/server coverage.
  Any of those resets it.
- `mount_failures`: consecutive `unhealthy`/`oracle_errors` segments after
  the underlying cause is removed; the counter is recorded in
  `campaign_state.json` and resets only on a clean segment or successful
  recovery.
- total recovery count and total recovery time are recorded, not capped.

A real ASan report is copied to
`<run-dir>/campaign/recovery/asan-<segment>/` before the server is
rebootstrapped.  The copies and their SHA-256 hashes are also listed in the
segment record.  If a segment has a recovery trigger (real ASan, new bug,
hard timeout) and also a fatal guidance fault, the campaign performs that
recovery before stopping with status 6 so the server/tree is left clean.

If the fuzzer is killed before it can write `summary.json`, the campaign
treats the summary as missing and counts the wall time since remount, capped
by `--hard-mount-age-sec`.  A bug marker still counts as a new bug even when
the summary is lost.  The fuzzer also writes `fuzzer_started.json` after its
startup check and guidance/CSV initialization; this distinguishes a hard-killed
running segment from a startup hang when deciding whether to reset the
failure counter.  DAG/coverage
totals are not reconstructed when the summary is lost; the streak counter
treats such a segment conservatively.

## Campaign state and resume

`<run-dir>/campaign/campaign_state.json` records:

- last start/stop wall time, last segment duration, and last invocation
  fuzzing time;
- total fuzzing time, target and remaining (`--total-fuzz-sec`);
- recovery counters and the last recovery reason;
- consecutive mount-failure counter and coverage epoch;
- global segment number;
- last DAG pair/sched and client/server coverage totals.

At startup and exit the campaign logs the last stop time, last segment,
last invocation, total/remaining fuzzing time, and recovery counters.  The
state is written after every segment and recovery, so a manual rerun can see
how much of the 72-hour fuzzing budget remains.  If `--total-fuzz-sec` is
omitted on a rerun, the target stored in the state is kept; passing
`--total-fuzz-sec 0` clears the stored target (unlimited).  `coverage_epoch`
increments when a recovery actually uses `--reset-ucov`, and is included in
subsequent segment records.

`--total-fuzz-sec` is cumulative across reruns; `--total-sec` remains a
per-invocation wall-clock limit for compatibility.  The campaign's global
segment number also survives reruns.

## Guidance state

`dfsFuzzer.py` writes `<run-dir>/guidance_state.json` for segmented runs.
It stores:

- sparse dynamic `CommandMap` weights;
- `max_period` and `last_confirm_period`;
- `update_count` and `last_update_iteration`;
- `baseline_dirty` and `baseline_dirty_since_iteration`;
- the global Python `random` state.

`--resume-feedback` restores this guidance state in addition to cumulative
coverage/DAG.  The tree is rescanned at each segment; the command/search
queue is not persisted.  Older run directories without a guidance file can
recover only `max_period`/`update_count` approximately from `summary.json` or
`consistency.csv`; dynamic weights cannot be reconstructed.  Start a new
run-dir for full strategy continuity.

If the previous segment ended with `baseline_dirty=true`, the startup
consistency check uses the baseline retry/settle budget.  A completed check
that still finds differences is not fatal: `summary.json` keeps
`startup_ok=false` and sets `startup_allowed=true` and
`startup_dirty_continued=true`; the fuzzer continues with
`baseline_dirty=true` so the normal baseline confirmation/restore logic can
handle it.  The campaign uses `startup_allowed`, not `startup_ok`, to decide
whether fuzzing may continue.  A dead mount is handled by the mount-failure
path above; repeated oracle exceptions are reported as
`stop_reason="oracle_errors"` and handled the same way.

Do not set `--initial-tree horcrux` in a campaign: it pre-processes the tree
and is not compatible with resuming the existing tree.

## Known ASan classification

The campaign scans `/root/daemon-log.*` files after each segment, but only
files whose mtime is at or after the segment's wall-clock start (with a
2-second allowance) are considered.  This is independent of the monotonic
`--hard-mount-age-sec` clock; old 1025-byte logs from earlier runs are
ignored.

- `asan_poisoning.cc:37` **and** `__nptl_deallocate_tsd` with no other
  `CHECK failed` line is the known fiber false positive; it is recorded and
  the campaign continues with a normal remount.  The idle worker can make
  the fuzzer exit non-zero; that alone is not treated as a fuzzer failure;
- a log whose `CHECK failed` line has only one of those markers, any other
  `CHECK failed`, or any other `ERROR: AddressSanitizer` is a real ASan.  It
  is preserved and triggers `recover`; it does not stop the campaign.

Inspect a suspected log before changing the matcher:

```bash
grep -n "CHECK failed\|__nptl_deallocate_tsd" /root/daemon-log.*
```

If the known log carries a stable follow-on CHECK, add that exact
file:line to `KNOWN_ASAN_EXTRA_CHECKS` in `run_glusterfs_campaign.py`
instead of loosening the match to "any marker".

Known ASan is not a reason to stop; use the normal remount path.  Real ASan
is recorded and recovered.

## Operational limits

- six-minute segment (`--segment-sec 6m`);
- hard mount-age cap 510 seconds (`--hard-mount-age-sec 510`);
- hard timeout uses one SIGINT and a short urgent stop grace; early
  unhealthy stops use the configured stop grace, and unhealthy stops within
  the last 30 seconds of the hard-age window use the urgent grace;
- remount before every segment, including the first;
- recovery pending state is in `campaign/recovery_pending.json`;
- SIGTERM/SIGHUP are handled by stopping the active fuzzer and exiting with
  state written; avoid SIGKILL if you need cleanup;
- do not resume `gfs_feedback_smoke2` or any run without guidance state;
- do not leave a FUSE generation idle for 600 seconds;
- real ASan and oracle bugs are recovered by default; use
  `--no-recover-on-bug` / `--no-recover-on-asan` only when preserving a
  finding is more important than continuing the campaign.
