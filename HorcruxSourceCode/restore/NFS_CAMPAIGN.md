# NFS segmented campaign runbook

This runbook is for the single-host NFSv4.2 setup with one export and three
independent clients (1 nfsd + 1 export + 3 NFSv4 clients):

```text
/mnt/nfsA -> 127.0.0.2:/ (UTS nfsA)
/mnt/nfsB -> 127.0.0.3:/ (UTS nfsB)
/mnt/nfsC -> 127.0.0.4:/ (UTS nfsC)
server export TOP: /mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer
baseline:          /home/baseline/nfs
restore.conf:      /home/HorcruxSourceCode/restore/restore.conf
  NFS_SERVER="local"
  NFS_EXPORT_TOP="/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer"
  NFS_BASELINE="/home/baseline/nfs"
  TOP_GUARD_MARKER="test_dfs_fuzzer"
```

Current baseline is `/home/baseline/nfs`; `run_nfs_campaign.py`'s
`--setup-baseline` defaults to it.  `restore.conf` (or the file selected by
`--restore-conf` in the fuzzer config) must match this topology; the host
watchdog guest recovery script validates these values before starting NFS or
running restore/remount.

All four keys above (`NFS_SERVER`, `NFS_EXPORT_TOP`, `NFS_BASELINE`,
`TOP_GUARD_MARKER`) must be explicitly present and non-empty in
`restore.conf`.  The guest recovery validation clears inherited environment
variables with those names and requires each key to be defined by the file;
it does not rely on `restore_nfs.sh` defaults or accept environment-variable
substitution.

Manual mount preparation and the historical 48h standalone run are in
[`../RUN_NFS_48H.md`](../RUN_NFS_48H.md).  The GlusterFS segmented campaign is
in [`GLUSTERFS_CAMPAIGN.md`](GLUSTERFS_CAMPAIGN.md).

## VM boot / NFS server startup

`setup_nfs.py` and the campaign do not start or restart nfsd.  After a VM
boot, start the NFS server services before running the campaign.  Never run
`systemctl restart nfs-kernel-server`: on the 5.15 NFS kernel an
unconditional restart can hit `svc_destroy`'s `BUG_ON` and panic the VM.

Run the idempotent startup helper:

```bash
sudo bash /home/HorcruxSourceCode/restore/start_nfs_server.sh
```

The helper starts `rpc.statd` if needed (falling back across start methods
until `pgrep` actually observes it), starts `nfs-kernel-server` only if
inactive, runs `rpc.nfsd 8` when `/proc/fs/nfsd/threads` is 0, runs
`exportfs -ra`, then verifies threads > 0, the canonical export root in
`exportfs -v` with `fsid=0`, and a wildcard port 2049 listener
(`0.0.0.0` / `[::]` / `*`).  It never restarts `nfs-kernel-server`.

Check:

```bash
cat /proc/fs/nfsd/threads
cat /proc/fs/nfsd/portlist
ss -ltn | grep ':2049'
exportfs -v
```

Expected: `threads > 0`, port 2049 bound on a wildcard address
(`0.0.0.0:2049`, `[::]:2049` or `*:2049`), and
`/mnt/tbdisk/horcrux-nfs` visible with `fsid=0`.

## Why 10-minute segments

GlusterFS is segmented at 6 minutes because its FUSE clients have a 600s
ASan/synctask idle-worker CHECK.  NFS clients are kernel mounts and do not
have that failure mode.  NFS segments exist for checkpointing, cumulative
feedback/guidance state, and bounded recovery.

The 5.15 NFS target can also die from kernel memory-corruption or deadlock
bugs before a 1-hour segment finishes.  A completed segment adds its elapsed
time to `total_fuzz_sec`; while a segment is running the campaign monitor
writes a provisional `total_fuzz_sec` checkpoint every
`--fuzz-checkpoint-interval-sec` (default 10s), so a VM crash loses at most
that interval rather than the whole segment (see below).  NFS still uses
10-minute segments as the normal segment/recovery unit.

Timeouts follow the EIFuzz/syzkaller per-round defaults plus a small margin
for Horcrux's metadata waits:

- EIFuzz `VMRunningTime = 1h` (reference);
- EIFuzz `NoOutput = 5min`, `NoOutputRunningTime = 6min`;
- Horcrux NFS segment: `10m` (600s);
- segment hard watchdog: `720s` (12min = 10m + 2min);
- fuzzer single-round execution timeout: `--operation-timeout-sec 360`
  (6min = 5min + 1min);
- no-new-round stall watchdog: `--stall-timeout-sec 420` (7min =
  6min + 1min).

The timeout ordering is intentionally:

```text
operation-timeout 360s < stall-timeout 420s < segment 600s < hard-age 720s
```

The 6/7 minute values are per-round protection; the 10-minute value is the
normal segment length.  The segment hard watchdog only fires if the whole
segment is stuck.  If the VM repeatedly dies before 10 minutes, shorten
`--segment-sec` and `--hard-mount-age-sec` together (keep hard age at
segment + 120s), while keeping stall above operation-timeout.

While a segment is running, the campaign monitor writes a provisional
`total_fuzz_sec` checkpoint every `--fuzz-checkpoint-interval-sec` (default
`10s`; `0` disables) using the fuzzer's `fuzzer_started.json` `started_at`
timestamp.  A VM crash therefore loses at most the last checkpoint interval,
not the entire segment.  A normal segment completion reconciles the state
with the fuzzer summary elapsed time without double-counting.  After a
reboot, inspect `campaign_state.json`, restore/remount if needed, and resume
with the same run-dir/feedback-dir; the checkpointed total continues.

The watchdog guest recovery script's completion guard uses the watchdog's
configured `total_fuzz_sec` as the effective target (the same value passed as
`--total-fuzz-sec` to the resumed runner).  `recovery_pending.json` takes
precedence: while pending exists, recovery always launches the runner before
any already-complete check, matching the runner's own startup order.

## Normal segment vs recovery

Normal segments do **not** remount the three NFS clients.  They only verify
nfsd, the export, and the three mounts, then run the fuzzer.  This preserves
the NFSv4 clientids/leases and matches the existing 48h run.  Segment records
use `action="normal_segment"`; a mount failure below the escalation threshold
uses `action="soft_remount_next"`, and the next segment preparation performs
that soft remount even if the fast health check is already healthy.

Recovery tree source precedence is the same as GlusterFS:
`--recovery-seed-source` -> fuzzer `--restore-cmd`/`--restore-conf` ->
`--initial-seed-source`.

A recovery (and only a recovery or a mount-failure soft repair) remounts the
clients:

```text
stop fuzzer
-> restore_nfs.sh (server-side export restore)
-> setup_nfs.py --remount
-> verify nfsd/export/mount/client name
-> same run-dir --resume-feedback
```

`setup_nfs.py` never restarts nfsd automatically.  If nfsd has no threads or
the export is missing, the recovery fails and the campaign counts failures;
fix nfsd manually with the idempotent start commands above; never restart it
(5.15 can panic on an unconditional restart).

## NFS setup and health

`restore/setup_nfs.py` provides the client-side operations:

```bash
sudo python3 /home/HorcruxSourceCode/restore/setup_nfs.py \
  --mounts /mnt/nfsA /mnt/nfsB /mnt/nfsC \
  --server-ips 127.0.0.2 127.0.0.3 127.0.0.4 \
  --hostnames nfsA nfsB nfsC \
  --mount-opts vers=4.2,timeo=1,retrans=1,soft \
  --export-top /mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer \
  --baseline /home/baseline/nfs \
  --check
```

Modes:

- `--check`: nfsd threads > 0, export visible in `exportfs -v`, exact
  `mountinfo` entries with `nfs/nfs4` and the expected `addr=127.0.0.2/3/4`,
  `/proc/fs/nfsfs/servers` containing each server IP, and at least three
  `/proc/fs/nfsd/clients/*/info` `name:` entries matching `nfsA/B/C`.
  It does not verify `clientid` uniqueness; confirm distinct `clientid`/name
  manually with `single-host-multi-client.md`.  `--skip-clientid-check` skips
  these server-list/client-name checks.
- `--remount`: `umount -f`, then
  `unshare --uts sh -c 'hostname nfsA; mount -t nfs ... 127.0.0.2:/ /mnt/nfsA'`
  for all three clients, followed by the full health check.  If `umount -f`
  leaves a mount busy it fails by default; `umount -l` is only used when
  `--allow-lazy-umount` is passed explicitly (it can leave old NFS state).
  Only exact `nfs`/`nfs4` mounts are unmounted; a non-NFS mount at a client
  path is refused.
- `--seed-source PATH`: rsync the seed into the export TOP and baseline
  (each rsync timeout 90s), `sync`, and verify all three client views have
  the same counts.  This is for a fresh campaign only.
- `--dry-run`: print the plan without changes.

Timeouts: mount 30s, umount 30s, verify 15s, seed rsync 90s each, sync 30s;
the campaign's outer setup watchdog is 540s.  The setup script rejects a
seed source inside an NFS mount and rejects export/baseline containment.

v1 of `setup_nfs.py` is for the single-host `NFS_SERVER=local` setup.  A
remote NFS server can still use `restore_nfs.sh` over SSH for per-round and
recovery tree restore, but remote initial seeding/remount automation is out
of scope.

Health checks are non-blocking with respect to the NFS mount: they read
`/proc/self/mountinfo` and `/proc/fs/nfsd/threads`; they do not `stat` a
possibly hung NFS path.

## EIFuzz alignment parameters

The campaign follows the EIFuzz NFS normal-mode baseline from
`src/dfs-config/nfs/nfs-remount.sh` and
`fuzz-config/eval-config/non-fault-mode/nfs/nfs-1-3-normal.cfg`:

- export: `/mnt/tbdisk/horcrux-nfs *(async,rw,fsid=0,no_root_squash)`;
- client mount: `vers=4.2,timeo=1,retrans=1,soft` (the `nfs-remount.sh`
  base options plus the empty extra mount options of
  `dfs_setup_params: "3 ''"`);
- nfsd threads: 8 (`rpc.nfsd 8` when `/proc/fs/nfsd/threads` is 0);
- normal mode: no `net_failure`/`node_crash`; three-client consistency
  checking and server/client feedback are enabled by the campaign
  (`--collect-feedback`, `--server-cov-bin`, `--trace-bin`).

`nfs-1-3-normal.cfg` enables the 22-call NFS set, `enable_csan=true`,
`enable_c2san=false`, `enable_server_feedback=true`, and
`enable_client_feedback=true`.  Horcrux's Python fuzzer uses its own
operation pool rather than reading that config file, but follows the same
three-client consistency and feedback model.

`--setup-mount-opts` overrides the client mount options.  If smoke testing
shows non-`.nfs` stale-attribute differences with the default attribute
cache, use the EIFuzz `3 'noac'` fallback equivalent:

```text
--setup-mount-opts vers=4.2,timeo=1,retrans=1,soft,noac
```

`noac` disables attribute caching and reduces exposure of attribute-cache
consistency bugs; record the mount options with run statistics.

## Fuzzer config

Copy [`nfs_campaign1.fuzzer.json`](nfs_campaign1.fuzzer.json) to the VM path
used by `--fuzzer-config` (for example
`/root/nfs_campaign1.fuzzer.json`) and adjust paths if needed.

Key requirements:

```text
--dfs-type nfs
--restore-cmd bash /home/HorcruxSourceCode/restore/restore_nfs.sh
--restore-conf /home/HorcruxSourceCode/restore/restore.conf
--collect-feedback
--feedback-keep summary     (requires --dag-bin; use raw if disk allows)
--dag-bin /home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag/horcrux-dag
--trace-bin /home/HorcruxSourceCode/native/trace/horcrux-trace
--server-cov-bin /home/HorcruxSourceCode/native/cov/horcrux-cov-server
--operation-timeout-sec 360
```

Do not pass `--trace-bpf` or `--glusterfs-fuse-so` for NFS;
`horcrux-trace --dfs nfs` finds `nfs_trace.bpf.o` relative to its binary.
NFS feedback requires both the NFS tracer and the server remote-KCOV
collector.  If `trace_ready_failures` or `server_cov_ready_failures` is
nonzero, rounds are discarded; the campaign records `collector_failure` and
stops with status 6 instead of silently running without feedback.  Use
`--ignore-collector-failures` only for diagnosis.

## Running the campaign

Prepare the NFS server, export, baseline, restore.conf, and client mount
identity per `RUN_NFS_48H.md` / `single-host-multi-client.md`.  Run in
`tmux`/`screen`/systemd.  Fresh campaign:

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
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 420 \
  --fuzz-checkpoint-interval-sec 10 \
  --initial-setup \
  --initial-seed-source /home/HorcruxSourceCode/shared
```

`--initial-setup` remounts the three clients and verifies them; if
`--initial-seed-source` is present it also seeds export TOP + baseline and
checks the three views.  It requires a fresh run-dir/feedback-dir.  Do not
use it on an existing campaign.

If the mounts and tree are already prepared, omit `--initial-setup` and
`--initial-seed-source`; the runner performs a full health check first and
refuses to start if they are not ready.

Resume with the same command **without** `--initial-*`:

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
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 420 \
  --fuzz-checkpoint-interval-sec 10
```

If `campaign/recovery_pending.json` exists, recovery runs before the target
check and before any normal segment.  If the fuzzer config lacks
`--restore-cmd`/`--restore-conf`, add
`--recovery-seed-source /home/HorcruxSourceCode/shared` on the recovery
command.  Do not manually restore/remount and then run `dfsFuzzer.py`
directly; that bypasses campaign state and pending recovery.

## Segment loop and decisions

```text
startup: load state -> load config -> initial setup/check -> load pending
loop:
  pending recovery (if any) -> restore_nfs + setup_nfs remount -> resume
  target/wall check
  normal prepare: health check; unhealthy -> soft remount -> if still bad, recovery
  launch fuzzer (operation-timeout 360s)
  monitor: mountinfo/nfsd health + consistency.csv stall (420s) + hard age (720s) + checkpoint state every 10s
  stop fuzzer
  read summary/guidance/pending/collector counters
  decide normal / soft mount failure / recovery / stop
```

Recovery triggers:

- suspected oracle bug (`--recover-on-bug`, default on);
- stalled round (`--recover-on-stall`, default on);
- hard segment timeout (`--recover-on-timeout`, default on);
- normal remount failure / post-recovery unhealthy;
- repeated `unhealthy` or `stop_reason == "oracle_errors"` mount failures
  (`--mount-failure-escalate-after`, default 2);
- fuzzer startup consistency refusal (`startup_allowed=false`); a dirty
  baseline with `startup_ok=false` and `startup_allowed=true` continues
  normally and is **not** a refusal.

Normal `unhealthy`/`oracle_errors` uses a soft client remount first; repeated
failures or remount failure escalate to full recovery.  There is no ASan
classifier for NFS; `--recover-on-asan` is not an NFS campaign option.

A startup consistency refusal copies `startup_diff.txt`,
`startup_diffs.json`, `summary.json`, and the segment fuzzer log to
`<run-dir>/campaign/recovery/startup-<segment>/`; the copies and their
SHA-256 hashes are listed in `startup_evidence` in the segment record.  Copy
errors are recorded but do not block recovery.  The refusal summary's
`bugs=0` never lowers the cumulative bug baseline.  The first refusal writes
pending `startup_inconsistent` and recovers with the existing NFS recovery
(restore export + `setup_nfs.py --remount` + health check; nfsd is never
restarted).  If the next startup is refused after a completed recovery it
increments `consecutive_failures`/`consecutive_streak`, writes pending
`recovery_startup`, and stops with status 6 once a recovery limit is reached.
Existing collector-failure, disabled-new-bug, guidance, and disabled
stall/timeout decisions keep their priority.

Exit codes:

- `0`: target or per-invocation wall limit reached;
- `2`: config/state/I/O/setup/health/precondition failure;
- `3`: new bug with `--no-recover-on-bug` (and no `--continue-on-bug`);
- `5`: retired; startup consistency refusal now schedules recovery instead of
  stopping with this code;
- `6`: recovery limits, collector failure, fatal guidance error, fuzzer
  failure, or disabled stall/timeout recovery;
- `130`: SIGINT/SIGTERM/SIGHUP.

## Operational limits

- six-minute/510s FUSE logic does **not** apply to NFS;
- NFS segment: 10m, hard watchdog 12min, stall watchdog 7min;
- per-round fuzzer execution timeout: 6min;
- provisional `total_fuzz_sec` checkpoint: every 10s
  (`--fuzz-checkpoint-interval-sec 0` disables);
- setup defaults: mount/umount 30s, verify 15s, seed rsync 90s, outer
  setup watchdog 540s;
- normal segments do not remount clients;
- recovery restores server export and remounts clients;
- lazy umount is explicit opt-in (`--allow-lazy-umount`);
- nfsd is never restarted automatically;
- one active fuzzer per run-dir/feedback-dir;
- keep `NFS_BASELINE`, `restore.conf`, export TOP, and run-dir on reliable
  local storage; do not put run-dir under an NFS mount;
- check `df -h` for the VM root disk; `--feedback-keep summary` deletes
  successful raw rounds but keeps CSV/log/state files.
