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
- hard-stop at 480 seconds after remount;
- resume the next segment with `--resume-feedback`.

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
`UCOV_SPEC_FIFO` identity.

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

The runner appends `--mounts`, `--run-dir`, `--duration`, optional
`--feedback-dir`, and `--resume-feedback` when a feedback state exists.  It
rejects fuzzer args that would conflict with these.

```bash
sudo python3 /home/HorcruxSourceCode/run_glusterfs_campaign.py \
  --run-dir /root/horcrux-runs/gfs_campaign2 \
  --feedback-dir /root/horcrux-runs/gfs_campaign2 \
  --mounts /mnt/gfsA /mnt/gfsB /mnt/gfsC \
  --top-marker test_dfs_fuzzer \
  --fuzzer-config /root/gfs_campaign2.fuzzer.json \
  --setup-server "$BRICK_HOST" \
  --setup-volume horcrux-test-volume \
  --segment-sec 6m \
  --total-sec 2h \
  --hard-mount-age-sec 480 \
  --initial-rebootstrap \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

If remount fails, the runner retries, then falls back to a full
`--rebootstrap` **without** `--reset-ucov` and **without** `--seed-source`.
That fallback may restart server coverage; cumulative client coverage/DAG
remain in the feedback state.

`--initial-rebootstrap` and `--initial-seed-source` are only for a fresh
run.  The runner refuses them when the run-dir/feedback-dir already contain
a feedback state or a `guidance_state.json`; use a new directory.  Add
`--initial-reset-ucov` only when server coverage must also start from zero:

```bash
  --initial-rebootstrap \
  --initial-reset-ucov \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

The tree is not deleted or rebuilt by the remount path; it is only replaced
when `--initial-seed-source` is explicitly passed.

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
whether fuzzing may continue.  A dead mount or an oracle exception is still
fatal.

Do not set `--initial-tree horcrux` in a campaign: it pre-processes the tree
and is not compatible with resuming the existing tree.

## Known ASan classification

The campaign scans `/root/daemon-log.*` files after each segment, but only
files whose mtime is at or after the segment's wall-clock start (with a
2-second allowance) are considered.  This is independent of the monotonic
`--hard-mount-age-sec` clock; old 1025-byte logs from earlier runs are
ignored.

- `asan_poisoning.cc:37` **and** `__nptl_deallocate_tsd` with no other
  `CHECK failed` line is the known fiber false positive; the campaign
  remounts and continues;
- a log whose `CHECK failed` line has only one of those markers, any other
  `CHECK failed`, or any other `ERROR: AddressSanitizer` stops the campaign
  and preserves the logs.

Inspect a suspected log before changing the matcher:

```bash
grep -n "CHECK failed\|__nptl_deallocate_tsd" /root/daemon-log.*
```

If the known log carries a stable follow-on CHECK, add that exact
file:line to `KNOWN_ASAN_EXTRA_CHECKS` in `run_glusterfs_campaign.py`
instead of loosening the match to "any marker".

If the known CHECK occurs twice in the campaign, the runner stops instead
of endlessly remounting.

## Operational limits

- six-minute segment (`--segment-sec 6m`);
- hard mount-age cap 480 seconds (`--hard-mount-age-sec 480`);
- remount before every segment, including the first;
- do not resume `gfs_feedback_smoke2` or any run without guidance state;
- do not leave a FUSE generation idle for 600 seconds;
- a new bug stops the campaign by default; use `--continue-on-bug` only when
  the restore path has been independently validated.
