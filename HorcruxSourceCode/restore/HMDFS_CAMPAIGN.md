# HMDFS segmented campaign runbook

> Status: current HMDFS 72h segmented campaign runbook. Last reviewed: 2026-12-25.
> Host VM watchdog specification: [`../../docs/horcrux-vm-watchdog.md`](../../docs/horcrux-vm-watchdog.md).
> Single-host multi-peer topology notes: [`../../docs/single-host-multi-client.md`](../../docs/single-host-multi-client.md).
> Restore script reference: [`README.md`](README.md).

This runbook is for the single-host HMDFS three-source / three-agent
(`hmdfs_agent_local3`) setup:

```text
mounts:     /mnt/hmdfs/100/non_account
            /mnt/hmdfs/101/non_account
            /mnt/hmdfs/102/non_account
fuzzer TOP: <mount>/merge_view  (--top-marker merge_view)
sources:    /data/service/el2/100/non_account
            /data/service/el2/101/non_account
            /data/service/el2/102/non_account
caches:     /var/cache/hmdfs/100
            /var/cache/hmdfs/101
            /var/cache/hmdfs/102
baselines:  /home/baseline/hmdfs/100
            /home/baseline/hmdfs/101
            /home/baseline/hmdfs/102
agent logs: /var/log/hmdfs/agent0.log
            /var/log/hmdfs/agent1.log
            /var/log/hmdfs/agent2.log
agent bin:  /home/HorcruxSourceCode/hmdfs_agent_local3
init_ip:    127.0.0.1
base_port:  12345  (agents listen on 12345, 12346, 12347)
```

## Prerequisites and `restore.conf`

- HMDFS is built into the VM kernel (no separate module load or server daemon
  startup script is required after VM reboot).
- `hmdfs_agent_local3` is compiled on the VM and executable:
  ```bash
  gcc -O2 -pthread -o /home/HorcruxSourceCode/hmdfs_agent_local3 \
    /home/HorcruxSourceCode/hmdfs_agent_local3.c
  ```
- `/home/HorcruxSourceCode/restore/restore.conf` (or the file pointed to by
  `--restore-conf` in the fuzzer config) must **explicitly** define all 12
  HMDFS local3 settings and match the campaign / host watchdog config:

  ```bash
  HMDFS_NODE_NUM=3
  HMDFS_INIT_IP="127.0.0.1"
  HMDFS_AGENT_SAME_IP=1
  HMDFS_AGENT_BASE_PORT=12345
  HMDFS_AGENT_BIN="/home/HorcruxSourceCode/hmdfs_agent_local3"
  HMDFS_AGENT_PATTERN="hmdfs_agent_local3"
  HMDFS_CIDS="74cb462516cfffbafa9415c440ebfe7d60658c7b277dfc72ca03ac7c442791e9;edd5a2a95088dcc63f877562053c4cd8eda99290f867caf2fd80e269f19815f9;ab44c6adae414c8a0ec5e045488beff07fb95e7b11a9395d82263c088d44fa4a"
  HMDFS_AGENT_MOUNTS=(
    "/mnt/hmdfs/100/non_account"
    "/mnt/hmdfs/101/non_account"
    "/mnt/hmdfs/102/non_account"
  )
  HMDFS_SOURCES=(
    "/data/service/el2/100/non_account"
    "/data/service/el2/101/non_account"
    "/data/service/el2/102/non_account"
  )
  HMDFS_CACHES=(
    "/var/cache/hmdfs/100"
    "/var/cache/hmdfs/101"
    "/var/cache/hmdfs/102"
  )
  HMDFS_BASELINES=(
    "/home/baseline/hmdfs/100"
    "/home/baseline/hmdfs/101"
    "/home/baseline/hmdfs/102"
  )
  HMDFS_AGENT_LOGS=(
    "/var/log/hmdfs/agent0.log"
    "/var/log/hmdfs/agent1.log"
    "/var/log/hmdfs/agent2.log"
  )
  ```

  `hmdfs_vm_guest_recover.sh` clears inherited `HMDFS_*` environment variables
  and verifies every key above against the watchdog configuration before any
  destructive restore or remount.

## Why 10-minute segments and 8-minute stall timeout

- HMDFS uses 10-minute (`10m`) segments with 10-second provisional
  `total_fuzz_sec` checkpoints (`--fuzz-checkpoint-interval-sec 10`), so a VM
  kernel crash loses at most the last checkpoint interval rather than the full
  segment.
- HMDFS's default consistency oracle waits `30/40/50/60/70s`, which is 15s
  longer than NFS (`15..55s`).  Keeping `--operation-timeout-sec 360` yields
  the ordered timeout ladder:

  ```text
  operation-timeout 360s < op+oracle ~435s < stall-timeout 480s < segment 600s < hard-age 720s
  ```

## Normal segment vs soft remount vs recovery

- **Normal segments** leave the existing three HMDFS mounts and three
  `hmdfs_agent_local3` processes running.  During a segment, the monitor runs
  a fast non-blocking `/proc` check (`/proc/self/mountinfo` + live non-zombie
  agent PIDs) every 5s and never `stat`s an HMDFS mount path.
- **Soft remount** (after a single `unhealthy` or `oracle_errors` failure
  below `--mount-failure-escalate-after`, default 2) calls
  `setup_hmdfs.py --remount` without `--restore-from-baseline`, preserving the
  current sources while refreshing mounts and agents.
- **Full recovery** (bug, stall, hard timeout, startup consistency refusal,
  or repeated mount/agent failure):
  ```text
  stop fuzzer
  -> restore_hmdfs.sh (stop agents, umount, rsync 3 baselines -> 3 sources, drop caches, mount, start 3 local3 agents)
  -> setup_hmdfs.py --check --wait --settle (wait for TCP ports 12345..12347, merge_view, all device_view/<remote_cid>, plus 3s post-online settle)
  -> same run-dir --resume-feedback
  ```

  Recovery tree source precedence matches NFS/GlusterFS:
  `--recovery-seed-sources` -> fuzzer `--restore-cmd`/`--restore-conf` ->
  `--initial-seed-sources`.

## `setup_hmdfs.py` helper

`restore/setup_hmdfs.py` manages setup, remount, seeding, and health checks:

```bash
# Instant full health check (mounts + agents + TCP ports + merge_view + device_view peers)
sudo python3 /home/HorcruxSourceCode/restore/setup_hmdfs.py \
  --cids "$HMDFS_CIDS" \
  --check

# Wait up to 45s for peers after restore_hmdfs.sh, then settle 3s
sudo python3 /home/HorcruxSourceCode/restore/setup_hmdfs.py \
  --cids "$HMDFS_CIDS" \
  --check --wait --settle

# Remount preserving current sources (soft remount)
sudo python3 /home/HorcruxSourceCode/restore/setup_hmdfs.py \
  --cids "$HMDFS_CIDS" \
  --remount

# Initial seed from 3 generated directories into baselines + sources, then mount/start/verify
sudo python3 /home/HorcruxSourceCode/restore/setup_hmdfs.py \
  --cids "$HMDFS_CIDS" \
  --remount \
  --seed-sources /home/HorcruxSourceCode/node0 \
                 /home/HorcruxSourceCode/node1 \
                 /home/HorcruxSourceCode/node2
```

By default `setup_hmdfs.py` refuses to unmount non-`hmdfs` mounts and disables
`umount -l` unless `--allow-lazy-umount` is passed explicitly.

## Fuzzer config

Copy [`hmdfs_campaign1.fuzzer.json`](hmdfs_campaign1.fuzzer.json) to the VM
path used by `--fuzzer-config` (for example `/root/hmdfs_campaign1.fuzzer.json`):

```json
{
  "fuzzer": "/home/HorcruxSourceCode/dfsFuzzer.py",
  "args": [
    "--dfs-type", "hmdfs",
    "--initial-tree", "generated",
    "--top-marker", "merge_view",
    "--seed", "1",
    "--restore-cmd", "bash /home/HorcruxSourceCode/restore/restore_hmdfs.sh",
    "--restore-conf", "/home/HorcruxSourceCode/restore/restore.conf",
    "--collect-feedback",
    "--feedback-keep", "summary",
    "--dag-bin", "/home/HorcruxSourceCode/dag_baseline/cmd/horcrux-dag/horcrux-dag",
    "--trace-bin", "/home/HorcruxSourceCode/native/trace/horcrux-trace",
    "--operation-timeout-sec", "360"
  ]
}
```

HMDFS feedback uses client KCOV, `horcrux-trace --dfs hmdfs` (which loads
`../bpf/hmdfs/hmdfs_trace.bpf.o`), and `horcrux-dag`.  It does not use
`horcrux-cov-server` or `libucov`.  Nonzero `trace_ready_failures` stops the
campaign with exit code 6 unless `--ignore-collector-failures` is passed.

## Running the campaign

Generate three initial node trees once (if not already prepared):

```bash
cd /home/HorcruxSourceCode
python3 generate_test_files.py node0 node1 node2 \
  --num-large-files 0 --num-files 45 --num-dirs 35 \
  --max-depth 6 --num-empty-dirs 18 --seed 1
```

Fresh campaign:

```bash
sudo python3 /home/HorcruxSourceCode/run_hmdfs_campaign.py \
  --run-dir /mnt/tbdisk/horcrux-runs/hmdfs_campaign1 \
  --feedback-dir /mnt/tbdisk/horcrux-runs/hmdfs_campaign1 \
  --mounts /mnt/hmdfs/100/non_account /mnt/hmdfs/101/non_account /mnt/hmdfs/102/non_account \
  --top-marker merge_view \
  --fuzzer-config /root/hmdfs_campaign1.fuzzer.json \
  --setup-sources /data/service/el2/100/non_account /data/service/el2/101/non_account /data/service/el2/102/non_account \
  --setup-caches /var/cache/hmdfs/100 /var/cache/hmdfs/101 /var/cache/hmdfs/102 \
  --setup-baselines /home/baseline/hmdfs/100 /home/baseline/hmdfs/101 /home/baseline/hmdfs/102 \
  --setup-agent-logs /var/log/hmdfs/agent0.log /var/log/hmdfs/agent1.log /var/log/hmdfs/agent2.log \
  --setup-agent-bin /home/HorcruxSourceCode/hmdfs_agent_local3 \
  --setup-agent-pattern hmdfs_agent_local3 \
  --setup-cids "74cb462516cfffbafa9415c440ebfe7d60658c7b277dfc72ca03ac7c442791e9;edd5a2a95088dcc63f877562053c4cd8eda99290f867caf2fd80e269f19815f9;ab44c6adae414c8a0ec5e045488beff07fb95e7b11a9395d82263c088d44fa4a" \
  --setup-init-ip 127.0.0.1 \
  --setup-base-port 12345 \
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 480 \
  --fuzz-checkpoint-interval-sec 10 \
  --initial-setup \
  --initial-seed-sources /home/HorcruxSourceCode/node0 \
                         /home/HorcruxSourceCode/node1 \
                         /home/HorcruxSourceCode/node2
```

Resume (without `--initial-*`, identical to what `hmdfs_vm_guest_recover.sh`
launches after a VM crash reboot):

```bash
sudo python3 /home/HorcruxSourceCode/run_hmdfs_campaign.py \
  --run-dir /mnt/tbdisk/horcrux-runs/hmdfs_campaign1 \
  --feedback-dir /mnt/tbdisk/horcrux-runs/hmdfs_campaign1 \
  --mounts /mnt/hmdfs/100/non_account /mnt/hmdfs/101/non_account /mnt/hmdfs/102/non_account \
  --top-marker merge_view \
  --fuzzer-config /root/hmdfs_campaign1.fuzzer.json \
  --setup-sources /data/service/el2/100/non_account /data/service/el2/101/non_account /data/service/el2/102/non_account \
  --setup-caches /var/cache/hmdfs/100 /var/cache/hmdfs/101 /var/cache/hmdfs/102 \
  --setup-baselines /home/baseline/hmdfs/100 /home/baseline/hmdfs/101 /home/baseline/hmdfs/102 \
  --setup-agent-logs /var/log/hmdfs/agent0.log /var/log/hmdfs/agent1.log /var/log/hmdfs/agent2.log \
  --setup-agent-bin /home/HorcruxSourceCode/hmdfs_agent_local3 \
  --setup-agent-pattern hmdfs_agent_local3 \
  --setup-cids "74cb462516cfffbafa9415c440ebfe7d60658c7b277dfc72ca03ac7c442791e9;edd5a2a95088dcc63f877562053c4cd8eda99290f867caf2fd80e269f19815f9;ab44c6adae414c8a0ec5e045488beff07fb95e7b11a9395d82263c088d44fa4a" \
  --setup-init-ip 127.0.0.1 \
  --setup-base-port 12345 \
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 480 \
  --fuzz-checkpoint-interval-sec 10
```

## Exit codes

- `0`: target or per-invocation wall limit reached;
- `2`: config/state/I/O/setup/health/precondition failure;
- `3`: new bug with `--no-recover-on-bug` (and no `--continue-on-bug`);
- `6`: recovery limits, collector failure (`trace_ready_failures`), fatal
  guidance error, fuzzer failure, or disabled stall/timeout recovery;
- `130`: SIGINT/SIGTERM/SIGHUP.
