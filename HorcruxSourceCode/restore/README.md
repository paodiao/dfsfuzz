# Horcrux restore scripts

> Status: current restore-script reference. Last reviewed: 2026-12-19.
> GlusterFS single-host manual setup / standalone fuzzer resume:
> [`GLUSTERFS_MANUAL_SETUP.md`](GLUSTERFS_MANUAL_SETUP.md).
> GlusterFS 72h segmented campaign, recovery, and state runbook:
> [`GLUSTERFS_CAMPAIGN.md`](GLUSTERFS_CAMPAIGN.md).
> NFS 72h segmented campaign, recovery, and state runbook:
> [`NFS_CAMPAIGN.md`](NFS_CAMPAIGN.md).
> HMDFS 72h segmented campaign, recovery, and state runbook:
> [`HMDFS_CAMPAIGN.md`](HMDFS_CAMPAIGN.md).
> OrangeFS 72h segmented campaign, recovery, and state runbook:
> [`ORANGEFS_CAMPAIGN.md`](ORANGEFS_CAMPAIGN.md).
> Documentation map: [`../../docs/README.md`](../../docs/README.md).

This directory contains the per-DFS restore hooks used by
`--restore-cmd`.  The fuzzer itself does not unmount, stop agents, restart
volumes or SSH; the selected script does that, then the fuzzer waits the
per-DFS settle and verifies with the oracle.

Single-host multi-client/multi-peer setups for all three DFS types are
documented in
[`../../docs/single-host-multi-client.md`](../../docs/single-host-multi-client.md).

## Files

```text
restore.conf.example   # copy to restore.conf and fill all <FILL_...> values
restore_hmdfs_shared.conf.example  # shared-local HMDFS config
restore_common.sh      # shared helpers, sourced by the scripts
restore_hmdfs.sh       # offline agent/unmount/rsync/remount
restore_hmdfs_shared.sh # 3 mounts of one source, no agents
restore_glusterfs.sh   # one client-side logical restore, no unmount
restore_orangefs.sh    # OrangeFS client-side logical restore, no unmount
restore_nfs.sh         # server-side export-directory restore, no unmount
setup_glusterfs.py     # GlusterFS initial/remount/rebootstrap helper
setup_orangefs.py      # OrangeFS single-host 3-server/3-client + ucov helper
setup_nfs.py           # NFS three-client mount/remount/health helper
setup_hmdfs.py         # HMDFS local3 mount/agent/peer health & remount helper
hmdfs_campaign1.fuzzer.json # HMDFS campaign fuzzer config template
ofs_campaign1.fuzzer.json   # OrangeFS campaign fuzzer config template
start_nfs_server.sh    # idempotent NFS server startup/export refresh
init_glusterfs_volume.sh # idempotent GlusterFS volume create/start
```

The two startup helpers are implemented companion scripts.  `start_nfs_server.sh`
is for NFS boot/recovery and never restarts `nfs-kernel-server`.
`init_glusterfs_volume.sh` only manages the GlusterFS `glusterd`/volume/brick
lifecycle; it does not start the ucov broker or mount FUSE clients, so
GlusterFS campaign recovery still uses `setup_glusterfs.py --rebootstrap`.

## Requirements

- Linux, run as root.
- Bash 4.3+ (arrays, `mapfile`, nameref in the helper).
- Python 3.8+ for `restore/setup_glusterfs.py`.
- `PATH` must include the GlusterFS sbin directory (normally
  `/usr/local/sbin`), so `require_command`, the ucov preflight and the
  actual mount/gluster commands resolve the same binaries.
- `rsync`, coreutils (`timeout`, `sync`, `realpath`), util-linux
  (`mount`, `umount`, `unshare`, `findmnt`), procps (`pgrep`, `pkill`),
  `awk`.
- For `start_nfs_server.sh` / `init_glusterfs_volume.sh`: `systemctl`,
  NFS server userland (`rpc.nfsd`, `exportfs`; `ss` if available), and the
  GlusterFS CLI/`glusterd` (plus `hostname` when `BRICK_HOST` is not set).
- `hostname` for the single-host NFS three-client mount setup.  The
  restore script itself does not mount NFS clients; this is a one-time
  setup prerequisite.
- HMDFS: `hmdfs_agent` for cross-VM, or `hmdfs_agent_local3` for the
  single-host three-agent setup, plus the three local shares.
- HMDFS shared-local: one lower source and three HMDFS mount points;
  no agent is started.
- GlusterFS: the volume already mounted on the reset client.  Three
  FUSE mounts to one single-host replica-3 volume are three client
  processes.  Use `restore/setup_glusterfs.py` for the one-time
  mount/bootstrap setup; it is not part of per-round restore.
- NFS: server running, nfsd listening on wildcard port 2049, and export
  active; `ssh` only when `NFS_SERVER` is remote.  Three independent
  clients need different loopback server addresses and per-mount UTS
  hostnames, not three mounts to `127.0.0.1`.

## Quick start

```bash
cd HorcruxSourceCode/restore
cp restore.conf.example restore.conf
cp restore_hmdfs_shared.conf.example restore_hmdfs_shared.conf
# edit restore.conf / restore_hmdfs_shared.conf and fill every <FILL_...> value
bash -n restore_common.sh restore_hmdfs.sh restore_hmdfs_shared.sh \
  restore_glusterfs.sh restore_nfs.sh start_nfs_server.sh \
  init_glusterfs_volume.sh
python3 -m py_compile setup_glusterfs.py
```

Pass the matching script and config to the fuzzer:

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

# NFS
--restore-cmd 'bash /opt/horcrux/restore/restore_nfs.sh' \
--restore-conf /opt/horcrux/restore/restore.conf
```

If `--restore-conf` is omitted, `restore_hmdfs.sh`, the GlusterFS
script and the NFS script read `restore.conf` next to themselves;
`restore_hmdfs_shared.sh` reads `restore_hmdfs_shared.conf` instead.
The fuzzer exports `HORCRUX_MOUNTS`, `HORCRUX_RUN_DIR`,
`HORCRUX_DFS_TYPE`, `HORCRUX_TOP_MARKER` and, when configured,
`HORCRUX_RESTORE_CONF`.

## What is TOP?

TOP is the directory the fuzzer manages: one of the `--mounts` paths.
The seed tree and the runtime tree are the **contents** of TOP.

Baseline directories must contain the same contents as TOP (or as the
HMDFS source root, for HMDFS); do not add an extra `test_dfs_fuzzer`
level unless the baseline really is the parent of that subtree.

For NFS/GlusterFS, if TOP is e.g. `/root/glusterfs-client/eifuzz_root`
or `/root/nfs-server/...` without `test_dfs_fuzzer`, set
`TOP_GUARD_MARKER` to a substring that is present (or `""` to disable
the guard).  HMDFS uses mount/source containment checks instead and
does not call `guard_top`, so a `merge_view` TOP does not need the
marker.

Examples:

| DFS | Fuzzer TOP | Baseline contents correspond to |
|---|---|---|
| HMDFS | `/mnt/hmdfsA/merge_view` | `HMDFS_SOURCES[0]` (source root) |
| HMDFS shared-local | `/mnt/hmdfsA/merge_view` | `HMDFS_SHARED_SOURCE` |
| GlusterFS | first `HORCRUX_MOUNTS` entry | that TOP |
| NFS | `/mnt/nfsA/test_dfs_fuzzer` | `NFS_EXPORT_TOP` on the server |

## HMDFS

`restore_hmdfs.sh` performs the offline sequence:

1. `cd /` (so the fuzzer cwd cannot keep the mount busy).
2. Stop all processes matching `HMDFS_AGENT_PATTERN`; wait for exit.
3. `umount -l` each `HMDFS_AGENT_MOUNTS` entry; verify `/proc/mounts`,
   retry with `umount -f`, fail if still mounted.
4. `sync`.
5. For each source:
   ```bash
   rsync -a --numeric-ids --delete --one-file-system --checksum \
     "$HMDFS_BASELINES[i]/" "$HMDFS_SOURCES[i]/"
   ```
6. `sync`; optionally `echo 3 > /proc/sys/vm/drop_caches`.
7. Mount each HMDFS:
   ```bash
   mount -t hmdfs -o merge,local_dst="$mnt",cache_dir="$cache" "$src" "$mnt"
   ```
8. Start one agent per mount.  Cross-VM uses:
   ```bash
   hmdfs_agent node_num=3 init_ip=127.0.0.1 local_idx=i cids=... \
     port=12345 mount_point="$mnt" log_file="$log"
   ```
   Single-host local3 uses:
   ```bash
   hmdfs_agent_local3 node_num=3 init_ip=127.0.0.1 local_idx=i cids=... \
     same_ip=1 base_port=12345 mount_point="$mnt" log_file="$log"
   ```
9. Wait for each agent process to appear.

`HMDFS_AGENT_MOUNTS` are the real `mount -t hmdfs` mount points.
`HORCRUX_MOUNTS` (fuzzer TOPs) must be those paths or below them; the
script fails otherwise.  For HMDFS the fuzzer TOP is normally
`<HMDFS_AGENT_MOUNTS[i]>/merge_view`.

The existing `src/dfs-config/hmdfs/hmdfs-node-down.sh` and
`hmdfs-node-up.sh` are single-mount and hardcode the mount point/source;
they are **not** called by this script.  This script implements the
3-mount sequence directly.

### HMDFS single-host 3-agent (local3)

The full single-host topology, with three sources, three mounts and three
local3 agents, is also recorded in
[`../../docs/single-host-multi-client.md`](../../docs/single-host-multi-client.md).
The restore-specific settings follow.

`hmdfs_agent_local3` is the single-host variant of the agent.  It sends
an agent-to-agent CID hello before handing the socket to HMDFS, so three
agents can share `127.0.0.1` and differ only by port.  The original
`hmdfs_agent.c` remains for the cross-VM setup.

Required `restore.conf` settings:

```bash
HMDFS_AGENT_BIN=".../hmdfs_agent_local3"
HMDFS_AGENT_PATTERN="hmdfs_agent_local3"
HMDFS_AGENT_SAME_IP=1
HMDFS_AGENT_BASE_PORT=12345
```

The script starts agent `i` with:

```text
same_ip=1 base_port=12345
```

so agent `i` listens on `base_port+i` and connects to the other agents'
`base_port+i` ports.  `base_port` must be a decimal integer without
leading zeros, 1-65535, and `base_port + HMDFS_NODE_NUM - 1` must also
be at most 65535.

With `HMDFS_AGENT_SAME_IP=1` the script **fails** unless both the binary
basename and `HMDFS_AGENT_PATTERN` contain `local3`; this prevents the
original agent from silently ignoring `same_ip`/`base_port` and binding
all three processes to the same default port.  A local3 binary with
`HMDFS_AGENT_SAME_IP=0` is allowed (one agent per VM) and only logs a
warning.

`HMDFS_AGENT_PATTERN` must be specific; otherwise restore's `pkill -f`
could also stop the cross-VM `hmdfs_agent` processes.  Readiness is
checked with `pgrep -f "$HMDFS_AGENT_PATTERN.*local_idx=i"`, so a
same-index process of another agent flavor is not mistaken for the
local3 agent.

Path layout:

```text
HMDFS_AGENT_MOUNTS[i] = /mnt/hmdfs/100/non_account   (HMDFS mount root)
HORCRUX_MOUNTS[i]     = /mnt/hmdfs/100/non_account/merge_view
HMDFS_SOURCES[i]      = /data/service/el2/100/non_account
```

Use 100/101/102 (or another consistent user-ID layout) as appropriate.
`HORCRUX_MOUNTS` is the fuzzer `--mounts` path: it must be the three
`merge_view` roots, not `merge_view/test_dfs_fuzzer`.  Baselines
mirror the source roots.  Restore unmounts/remounts
`HMDFS_AGENT_MOUNTS`, never `HORCRUX_MOUNTS`.

### HMDFS shared-local (agentless)

`restore_hmdfs_shared.sh` is a separate, deliberately local-only mode:
one lower source is mounted at three HMDFS mount points and **no
`hmdfs_agent` is started**.  The three mounts are separate VFS
superblocks, but they read the same lower directory, so this does not
exercise HMDFS remote/merge peers and must be reported separately from
the three-source/three-agent statistics.

The sequence is:

1. `cd /` and unmount all `HMDFS_SHARED_MOUNTS` entries.
2. `sync`.
3. Restore the single source once:
   ```bash
   rsync -a --numeric-ids --delete --one-file-system --checksum \
     "$HMDFS_SHARED_BASELINE/" "$HMDFS_SHARED_SOURCE/"
   ```
4. `sync`; optionally `echo 3 > /proc/sys/vm/drop_caches`.
5. Remount the same source at each mount point with its own cache:
   ```bash
   mount -t hmdfs -o merge,local_dst="$mnt",cache_dir="$cache" \
     "$HMDFS_SHARED_SOURCE" "$mnt"
   ```
6. Do not stop or start agents.

`HORCRUX_MOUNTS` (the fuzzer TOPs) must be the shared mount points or
below them; normally they are `<HMDFS_SHARED_MOUNTS[i]>/merge_view`.
The three TOPs must cover the three mounts one-to-one.
The source, baseline, mount points and caches are rejected if they
contain each other.  Paths are canonicalized with `realpath` before the
containment checks, and the script refuses to unmount a mount point whose
`/proc/mounts` fstype is not `hmdfs`.  If rsync, sync or drop-caches
fails after unmounting, it attempts to remount the views before exiting.
Before using this mode, verify on the VM that HMDFS can mount the source
without an agent and that writes through one mount are visible through
the other two.

## GlusterFS

For single-host three-client fuzzing, run one `glusterd` with three local
bricks, create a `replica 3` volume, and make three FUSE mounts.  Each FUSE
mount is a separate `glusterfs` client process; the three mounts share the
same volume.  Do not start three `glusterd` daemons.  The complete setup and
verification sequence is in
[`../../docs/single-host-multi-client.md`](../../docs/single-host-multi-client.md).
The manual prerequisites and the exact setup/fuzzer responsibility split are
also collected in [`GLUSTERFS_MANUAL_SETUP.md`](GLUSTERFS_MANUAL_SETUP.md).

`restore_glusterfs.sh` performs one **client-side logical** restore:

```bash
TOP="${GLUSTER_TOP_OVERRIDE:-${HORCRUX_MOUNTS[0]}}"
find "$TOP" -mindepth 1 -delete
rsync -a --numeric-ids --delete "$GLUSTER_BASELINE/" "$TOP/"
sync
```

Before clearing, it verifies every `HORCRUX_MOUNTS` TOP is on an active
GlusterFS mount and that all three mounts resolve to the same volume.  A
real restore fails if a mount is missing; `--dry-run` only warns.  This
avoids writing to the underlying local mountpoint when a FUSE mount has
disappeared.

- No `umount`.
- No `gluster volume stop/start`.
- No direct write to a server brick; GFID/xattr/replica metadata is
  maintained by the Gluster client.
- The other mounts see the restored logical tree; the fuzzer waits its
  10 s first restore settle before verifying.
- `GLUSTER_BASELINE` contains the same contents as TOP.

For the one-time mount/bootstrap setup, use:

```bash
export BRICK_HOST=$(hostname -I | awk '{print $1}')
# or set it explicitly: export BRICK_HOST=192.168.0.59

sudo python3 restore/setup_glusterfs.py --dry-run
sudo python3 restore/setup_glusterfs.py --rebootstrap \
  --server "$BRICK_HOST" \
  --seed-source /path/to/shared
```

If you open a new shell, re-export `BRICK_HOST` or pass the IP directly
to `--server`.  `127.0.0.1` is also allowed for the client mount.

The setup script creates the FUSE mountpoints, remounts with
`attribute-timeout=0,entry-timeout=0`, passes the 16 client shmids as
`UCOV_SPEC_SHMS` (with `UCOV_SPEC_FIFO` kept as a compatibility identity),
and optionally seeds TOP/baseline.  It also starts
`native/ucov/broker.py` before glusterd so the 210 server areas stay in
`/root/areas`; the broker log is
`/var/log/horcrux-ucov-broker.log` and its pid file is
`/run/horcrux-ucov-broker.pid`.  The timeout options are GlusterFS
userspace options; `findmnt` / `/proc/mounts` do not expose them, so do not
use findmnt to check them.  The setup is intentionally separate from
`restore_glusterfs.sh`; per-round restore must never remount.
`setup_glusterfs.py --mounts` are the three FUSE mount roots
(`/mnt/gfsA`, `/mnt/gfsB`, `/mnt/gfsC`).  The fuzzer `--mounts` must be
the TOP paths (`<root>/test_dfs_fuzzer`); using the mount roots bypasses
the cleanup guard and makes the restore script's default TOP the volume
root.
`--server` is the client mount endpoint; `127.0.0.1` is allowed there, but
must not be used as the brick host for volume creation.

`--rebootstrap` requires `Type: Replicate` with `Number of Bricks: 1 x 3`,
three online brick PIDs, the glusterd unit environment
`UCOV_ROLE=server`, and all `glusterfsd`/shd processes to stop before
`bootstrap.py` runs.  It fails instead of deleting live ucov shm/FIFO state.
Before unmounting or stopping glusterd it also resolves the `libucov.so`
used by `glusterfs` and `glusterfsd` and requires the Horcrux markers
`UCOV_ROLE`/`UCOV_SPEC_FIFO`/`UCOV_SPEC_SHMS`; a stock GlusterFS or the
EIFuzz-original library is rejected without changing the running setup.

## NFS

For the 72h segmented campaign (10m segments, 12min hard watchdog, 6min
round execution timeout, 7min stall watchdog, 10s state checkpoint,
recovery remount, state/pending) see [`NFS_CAMPAIGN.md`](NFS_CAMPAIGN.md).
The standalone 48h run is documented in
[`../RUN_NFS_48H.md`](../RUN_NFS_48H.md).

`restore_nfs.sh` restores the **server-side export directory**:

```bash
find "$NFS_EXPORT_TOP" -mindepth 1 -delete
rsync -a --numeric-ids --delete "$NFS_BASELINE/" "$NFS_EXPORT_TOP/"
sync
```

- `NFS_SERVER="local"` means the NFS server and the fuzzer clients are on
  the same host; the commands run locally.
- Otherwise the script uses `ssh $NFS_SSH_OPTS "$NFS_SERVER" ...`.
- No client `umount`; no NFS connection teardown.
- No `systemctl restart nfs-kernel-server` (the project's 5.15 notes warn
  that a restart can hit `svc_destroy` BUG_ON).
- Clients are mounted with `vers=4.2,timeo=1,retrans=1,soft` (the EIFuzz
  `nfs-remount.sh` base options; `nfs-1-3-normal.cfg`
  `dfs_setup_params: "3 ''"` adds nothing).  The default attribute cache is
  retained; if stale-attribute differences appear, use
  `--setup-mount-opts vers=4.2,timeo=1,retrans=1,soft,noac` as the EIFuzz
  `3 'noac'` fallback.

### Single-host three independent NFS clients

Plain mounts of `127.0.0.1:/` share one `nfs_client`, even with
`nosharecache`; that only separates superblocks and caches.  To get three
NFSv4 clients on one host, give each mount a different loopback server
address and create it in its own UTS namespace:

```bash
mkdir -p /mnt/nfsA /mnt/nfsB /mnt/nfsC

unshare --uts sh -c \
  'hostname nfsA; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.2:/ /mnt/nfsA'
unshare --uts sh -c \
  'hostname nfsB; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.3:/ /mnt/nfsB'
unshare --uts sh -c \
  'hostname nfsC; mount -t nfs -o vers=4.2,timeo=1,retrans=1,soft 127.0.0.4:/ /mnt/nfsC'
```

Different server addresses create different `nfs_client`s; the unique UTS
hostnames make the NFSv4.1+ uniform `co_ownerid` different, so the server
also creates three client IDs.  `unshare --uts` does not unshare the mount
namespace, so the mounts remain visible to the fuzzer.  Do not use
`ip netns exec` for these mounts: it creates a temporary mount namespace.

Verify:

```bash
cat /proc/fs/nfsfs/servers
for d in /proc/fs/nfsd/clients/*; do
  grep -E '^(clientid|name):' "$d/info"
done
grep nfs /proc/self/mountinfo
```

Expected: three `v4` client entries for `127.0.0.2/3/4`, three distinct
server-side `clientid`/name entries (for example
`Linux NFSv4.2 nfsA/B/C`), and three different `addr=` fields.  The
`clientaddr=127.0.0.1` field is only the callback address; it does not mean
the mounts share a client.

Same-host export example:

```text
/etc/exports: /root/nfs-server *(async,rw,fsid=0,no_root_squash)
nfsd:          wildcard port 2049
fuzzer TOP:    /mnt/nfsA/test_dfs_fuzzer
server TOP:    /root/nfs-server/test_dfs_fuzzer
NFS_SERVER=local
NFS_EXPORT_TOP=/root/nfs-server/test_dfs_fuzzer
```

NFSv4.2 needs only port 2049; rpcbind, rpc.statd, mountd and lockd are not
required for these mounts.  The full setup, the NFSv4.0 fallback and the
netns alternative are documented in
[`../../docs/single-host-multi-client.md`](../../docs/single-host-multi-client.md).

## Dry run

Every restore script supports a read-only validation mode:

```bash
HORCRUX_RESTORE_DRY_RUN=1 bash restore_hmdfs.sh
HORCRUX_RESTORE_DRY_RUN=1 bash restore_hmdfs_shared.sh
bash restore_glusterfs.sh --dry-run
bash restore_nfs.sh --dry-run
```

Dry run still:

- loads `restore.conf` (or `restore_hmdfs_shared.conf` for the shared
  script);
- checks `HORCRUX_DFS_TYPE` matches the script;
- checks absolute paths, `/`, `<FILL_...>` placeholders and array lengths;
- checks source/baseline directories and, for the agent mode, the agent
  binary;
- prints the exact unmount/rsync/mount commands (and the agent/ssh
  commands where applicable).

It does **not** kill agents, unmount, delete, rsync, mount, drop caches,
start agents or ssh.  Dry run also skips the root check; actual restore
still requires root.

For HMDFS, if `HORCRUX_MOUNTS` is not exported, dry run uses
`HMDFS_AGENT_MOUNTS` (agent mode) or `HMDFS_SHARED_MOUNTS` (shared-local
mode) for TOP validation.  For GlusterFS, export `HORCRUX_MOUNTS` or set
`GLUSTER_TOP_OVERRIDE`; NFS does not need it.

The fuzzer's own `--dry-run` only prints configuration/mounts; it does
not invoke the restore scripts.  Run the scripts manually with
`--dry-run` for restore-config validation.

## Configuration reference

| Variable | Meaning |
|---|---|
| `TOP_GUARD_MARKER` | backup safety marker for agent/GlusterFS/NFS; shared-local uses mount containment instead. Empty disables. |
| `HMDFS_NODE_NUM` | number of HMDFS mounts/agents (3). |
| `HMDFS_INIT_IP` | agent base IP (`127.0.0.1`). |
| `HMDFS_AGENT_PORT` | agent TCP port (`12345`). |
| `HMDFS_AGENT_BIN` | absolute path to `hmdfs_agent`. |
| `HMDFS_AGENT_PATTERN` | `pkill -f` pattern for old agents. |
| `HMDFS_CIDS` | semicolon-separated CIDs passed to every agent. |
| `HMDFS_AGENT_STAGGER_SEC` | delay between agent starts. |
| `HMDFS_AGENT_EXIT_TIMEOUT_SEC` | max wait for old agents to exit. |
| `HMDFS_UNMOUNT_TIMEOUT_SEC` | per-mount unmount timeout. |
| `HMDFS_RSYNC_TIMEOUT_SEC` | per-source rsync timeout. |
| `HMDFS_MOUNT_TIMEOUT_SEC` | per-mount remount timeout. |
| `HMDFS_AGENT_READY_TIMEOUT_SEC` | per-agent readiness timeout. |
| `HMDFS_DROP_CACHES` | `1` to drop caches after rsync. |
| `HMDFS_AGENT_MOUNTS[3]` | real HMDFS mount points. |
| `HMDFS_SOURCES[3]` | HMDFS local source dirs. |
| `HMDFS_CACHES[3]` | HMDFS per-source cache dirs. |
| `HMDFS_BASELINES[3]` | baseline contents mirror `HMDFS_SOURCES`. |
| `HMDFS_AGENT_LOGS[3]` | one log path per agent. |
| `HMDFS_SHARED_NODE_NUM` | number of shared-local HMDFS mounts (3). |
| `HMDFS_SHARED_SOURCE` | single lower source restored by rsync. |
| `HMDFS_SHARED_BASELINE` | baseline contents mirror `HMDFS_SHARED_SOURCE`. |
| `HMDFS_SHARED_MOUNTS[3]` | real HMDFS mount points for the shared source. |
| `HMDFS_SHARED_CACHES[3]` | one distinct cache dir per shared mount. |
| `HMDFS_SHARED_UNMOUNT_TIMEOUT_SEC` | per-mount unmount timeout. |
| `HMDFS_SHARED_RSYNC_TIMEOUT_SEC` | timeout for the single-source rsync. |
| `HMDFS_SHARED_MOUNT_TIMEOUT_SEC` | per-mount remount timeout. |
| `HMDFS_SHARED_AGENT_PATTERN` | process pattern; real shared restore refuses if it matches. |
| `HMDFS_SHARED_DROP_CACHES` | `1` to drop caches after rsync. |
| `GLUSTER_BASELINE` | baseline contents mirror TOP. |
| `GLUSTER_TOP_OVERRIDE` | override TOP; default first `HORCRUX_MOUNTS`. |
| `GLUSTER_DELETE_TIMEOUT_SEC` | timeout for clearing TOP. |
| `GLUSTER_RSYNC_TIMEOUT_SEC` | timeout for rsync into TOP. |
| `NFS_SERVER` | `local` or `user@host`. |
| `NFS_EXPORT_TOP` | server directory corresponding to fuzzer TOP. |
| `NFS_BASELINE` | baseline contents mirror `NFS_EXPORT_TOP`. |
| `NFS_DELETE_TIMEOUT_SEC` | timeout for clearing the export TOP. |
| `NFS_RSYNC_TIMEOUT_SEC` | timeout for rsync into the export TOP. |
| `NFS_SSH_BIN` | `ssh` or e.g. `sshpass -p ... ssh`. |
| `NFS_SSH_OPTS` | extra ssh options for remote restore. |

## Failure behavior

All scripts use `set -euo pipefail`, validate required fields and return
non-zero on failure.  The fuzzer then:

1. records the bug;
2. runs the restore command;
3. waits the first restore settle (HMDFS 30 s, NFS 15 s, GlusterFS 10 s)
   and verifies;
4. retries the restore once after one additional 10 s settle if
   verification still fails;
5. sets `baseline_dirty` and continues with signature deduplication if
   the second restore also fails.

The scripts are idempotent, so the second attempt is safe.

For shared-local HMDFS, if rsync, sync or drop-caches fails after the
mounts have been taken down, the script first attempts to remount the
views and then exits non-zero.  The fuzzer's normal retry/verification
path still applies.

## Checklist before running

- Every `<FILL_...>` in `restore.conf` or
  `restore_hmdfs_shared.conf` is replaced; the scripts reject leftover
  placeholders in paths and, for the agent mode, CIDs/agent binary.
- All paths are absolute; the scripts reject relative paths, `/` and `..`
  components.  Existing local paths are canonicalized with `realpath`
  before containment checks; remote NFS paths are canonicalized inside
  the server-side SSH script.  TOP paths must still contain
  `TOP_GUARD_MARKER` after canonicalization.
- Shared-local restore refuses to unmount a mount point whose
  `/proc/mounts` fstype is not `hmdfs`.
- GlusterFS/NFS baseline directories must not be inside their TOP/export
  directories (and vice versa); HMDFS source, baseline, cache and agent
  log must not contain each other.  The scripts refuse those configurations.
- In shared-local mode, `HMDFS_SHARED_SOURCE`, `HMDFS_SHARED_BASELINE`,
  every mount point and every cache directory must not contain each other;
  mount points and caches must be distinct.
- HMDFS source and baseline paths must not contain symlink components;
  this prevents rsync from writing through a symlinked source.
- `HMDFS_AGENT_MOUNTS`, `HMDFS_SOURCES`, `HMDFS_CACHES`,
  `HMDFS_BASELINES`, `HMDFS_AGENT_LOGS` all have exactly
  `HMDFS_NODE_NUM` entries.
- `HMDFS_SHARED_MOUNTS` and `HMDFS_SHARED_CACHES` have exactly
  `HMDFS_SHARED_NODE_NUM` entries.
- `HORCRUX_MOUNTS` entries are the HMDFS mount points or below them
  (for both the agent and shared-local modes); shared-local mode requires
  each of the three mounts to be used exactly once.
- Shared-local mode requires a kernel HMDFS mount that works without an
  agent; test that on the VM before a long run, and stop any process
  matching `HMDFS_SHARED_AGENT_PATTERN` before a real restore.
- GlusterFS/NFS baselines contain TOP contents, not an extra parent.
- NFS clients use `vers=4.2,timeo=1,retrans=1,soft` (or an explicit
  `--setup-mount-opts` fallback such as `...,noac`); server is running;
  exports are active.
- `bash -n restore_*.sh` passes.
- Run as root.
