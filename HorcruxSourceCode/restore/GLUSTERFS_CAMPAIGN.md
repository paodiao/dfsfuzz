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

Do not set `--initial-tree horcrux` in a campaign: it pre-processes the tree
and is not compatible with resuming the existing tree.

## Known ASan classification

The campaign scans new `/root/daemon-log.*` files after each segment:

- `asan_poisoning.cc:37` + `__nptl_deallocate_tsd` is the known fiber
  false positive; the campaign remounts and continues;
- any other `ERROR: AddressSanitizer` or different CHECK stops the campaign
  and preserves the logs.

If the known CHECK repeats twice, the campaign stops instead of endlessly
remounting.

## Operational limits

- six-minute segment (`--segment-sec 6m`);
- hard mount-age cap 480 seconds (`--hard-mount-age-sec 480`);
- remount before every segment, including the first;
- do not resume `gfs_feedback_smoke2` or any run without guidance state;
- do not leave a FUSE generation idle for 600 seconds;
- a new bug stops the campaign by default; use `--continue-on-bug` only when
  the restore path has been independently validated.
