# libucov (Horcrux copy)

> Status: current libucov build/deploy reference. Last reviewed: 2026-12-14.
> Related: [`../README.md`](../README.md),
> [`../../restore/GLUSTERFS_MANUAL_SETUP.md`](../../restore/GLUSTERFS_MANUAL_SETUP.md).
> Documentation map: [`../../../docs/README.md`](../../../docs/README.md).

This directory is the Horcrux-maintained copy of the GlusterFS userspace
coverage runtime.  Do not edit the upstream `src/instrument/ucov/` files
directly; make changes here and keep a short note in this file.

## Provenance

Copied from `src/instrument/ucov/userspace-kcov.{c,h}`.  Before the
Horcrux changes the copy was byte-identical:

```text
userspace-kcov.c  sha256 ae586c5fb89af007be8de3f334f21ec6ec959a13f2df350a5f0c4ee8df4bdfba
userspace-kcov.h  sha256 0be6e842c5f82a1a1840d46c602c1f7a94d2ec1fcae1b85bf3274683fd77bebf
```

## Horcrux changes

`libucov` was executor-owned and assumed one client/servers per host.  The
single-host Horcrux setup needs strict role separation and an explicit
client/server pool hand-off.  A FIFO is a pipe, not a persistent queue:
buffered shmids disappear when the last open descriptor closes.

### Roles

```text
UCOV_ROLE=client (or unset):
  FUSE mount
  - never read /root/areas
  - UCOV_SPEC_SHMS (16 spec areas); UCOV_SPEC_FIFO is a fallback
```

This stops both directions of pool competition: server never consumes
client areas, client never consumes server unspec areas.

### Client spec shmids

The preferred hand-off is the environment variable `UCOV_SPEC_SHMS`, a
comma-separated list of the same 16 client shmids:

```text
UCOV_SPEC_SHMS=101,102,103,...,116
```

`setup_glusterfs.py` reads the ids from
`/root/horcrux-ucov-pool.json` after bootstrap and passes them to every
mount.  `__ucov_start` attaches them directly with `shmat`, so it does not
depend on FIFO reader timing.  The 16 areas are a shared fan-out pool;
client identity is `area[2] = client pid`, not the mount name.

`UCOV_SPEC_FIFO` is kept as a compatibility fallback.  The bootstrap still
creates `/root/shmID-tid-A/B/C` because the fuzzer validates the pool, but a
pre-filled FIFO is not reliable: closing the writer discards unread data.

### Server broker and FIFO lifetime

`/root/areas` is a free list, so a live writer must hold the pipe open while
the brick threads consume the 210 unique shmids.  `native/ucov/broker.py`:

- loads the server ids from the pool JSON;
- opens `/root/areas` and writes all 210 shmids;
- opens `/root/areas-collect`;
- keeps both descriptors open and never reads them;
- exits on SIGTERM.

`setup_glusterfs.py` stops the broker before `bootstrap.py --reset`, starts a
fresh broker before `glusterd`, and leaves it running for the fuzzer.
`feedback/ucov.py` remains the only reader of `areas-collect` and recycles
returned shmids into `areas`.  The broker's open descriptors keep the pipe
alive; they do not consume entries.

After a VM reboot the broker is not started automatically.  Run
`setup_glusterfs.py --rebootstrap`; do not start glusterd/bricks first
(for example by running only `init_glusterfs_volume.sh` or
`systemctl start glusterd`) before the broker is running, because the bricks
may have read an empty `/root/areas` and latched.

`__ucov_start` still supports the old FIFO path, but it stops on a short
read, validates `shmat`, resets an empty FIFO for a later retry, and closes
the fd.

## FIFO protocol

| FIFO | Direction | Purpose |
|---|---|---|
| `/root/areas` | broker → server worker | 210 unspec area free list; broker holds it open |
| `/root/areas-collect` | server worker → fuzzer drain | returned unspec shmids; broker holds it open |
| `shmID-tid-*` | compatibility fallback → FUSE mount | 16 spec shmids; prefer `UCOV_SPEC_SHMS` |

All entries are 4-byte shmids.  The coverage data is in anonymous SysV
shm segments.  There is no in-band client/server registration; the
bootstrap JSON and environment are the source of truth.  Because FIFO
buffers are not persistent, a pre-filled FIFO must have a live holder
(`broker.py` for server areas); client mounts use `UCOV_SPEC_SHMS`.

## Build

On Linux:

```bash
cd HorcruxSourceCode/native
make ucov          # delegates to native/ucov/Makefile
make usp-gcc       # optional compiler wrapper (needs boost headers)
```

The Makefile carries `-Wno-implicit-function-declaration` because the
runtime calls glibc's `__libc_fork()` (reference build behavior, avoids
GCC 14's implicit-declaration error).

## Bootstrap

Run only for GlusterFS + feedback, before glusterd/brick/mount:

```bash
python3 HorcruxSourceCode/native/ucov/bootstrap.py
```

It creates 210 server + 16 client areas, `/root/areas`,
`/root/areas-collect`, the three spec FIFOs, and
`/root/horcrux-ucov-pool.json`.  The pool size is fixed by libucov
(210 server, 16 client, 256 KiB); the helper only configures FIFO paths.
`--spec-fifos` requires at least three unique paths.  It is idempotent;
`--reset` removes the old shms/FIFOs and rebuilds.  Run it after stopping
GlusterFS.

`bootstrap.py` cannot leave the FIFO prefill alive: it exits and closes the
writers, so unread data is discarded.  `setup_glusterfs.py` therefore starts
`broker.py` before glusterd and passes the client ids with
`UCOV_SPEC_SHMS`.  If you bootstrap manually, also start `broker.py` and
mount with `UCOV_SPEC_SHMS`.

## Deploy

Stop GlusterFS first; the shared object is mapped by running processes.

```bash
systemctl stop glusterd
# unmount the FUSE clients and make sure no glusterfsd is running
install -m 0755 libucov.so /root/dfs-fuzzing/libucov.so
```

Give the server role to glusterd; brick processes inherit it:

```bash
mkdir -p /etc/systemd/system/glusterd.service.d
cat >/etc/systemd/system/glusterd.service.d/ucov-role.conf <<'EOF'
[Service]
Environment=UCOV_ROLE=server
EOF
systemctl daemon-reload
```

If bricks are started from a separate systemd unit, add the same
`Environment=UCOV_ROLE=server` there too, then verify
`/proc/<brick-pid>/environ`.

After `bootstrap.py`, start the broker before glusterd:

```bash
python3 HorcruxSourceCode/native/ucov/broker.py \
  --pool-file /root/horcrux-ucov-pool.json \
  --areas-fifo /root/areas \
  --collect-fifo /root/areas-collect \
  --pid-file /run/horcrux-ucov-broker.pid &

systemctl start glusterd
```

Start each client without the server role, with the 16 client shmids from
the pool JSON:

```bash
SHMS=$(python3 - <<'PY'
import json
print(",".join(str(x) for x in json.load(
    open("/root/horcrux-ucov-pool.json"))["client"]))
PY
)

env -u UCOV_ROLE \
  UCOV_SPEC_FIFO=/root/shmID-tid-A \
  UCOV_SPEC_SHMS="$SHMS" \
  mount -t glusterfs <server>:/test-volume /mnt/gfsA
```

`setup_glusterfs.py` does all of this automatically.

## Verify

```bash
strings /root/dfs-fuzzing/libucov.so | \
  grep -E 'UCOV_ROLE|UCOV_SPEC_FIFO|UCOV_SPEC_SHMS'
ldd /usr/local/sbin/glusterfsd | grep ucov

tr '\0' '\n' < /proc/<glusterd-pid>/environ | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<brick-pid>/environ   | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<fuse-pid>/environ    | grep UCOV_SPEC_SHMS
tr '\0' '\n' < /proc/<fuse-pid>/environ    | grep UCOV_ROLE=server  # no output

cat /run/horcrux-ucov-broker.pid
python3 -m json.tool /root/horcrux-ucov-pool.json
ls -l /root/areas /root/areas-collect /root/shmID-tid-A/B/C
ipcs -m | grep 262144 | wc -l       # 226 areas
grep -c SYSV /proc/<brick-pid>/maps    # > 0 after a mounted request
grep -c SYSV /proc/<fuse-pid>/maps     # 16 client areas
```

After a consistency-passing round:

- brick `/proc/<pid>/environ` contains `UCOV_ROLE=server`;
- FUSE `/proc/<pid>/environ` contains `UCOV_SPEC_SHMS=...` and no
  `UCOV_ROLE=server`;
- the broker pid file names a live `broker.py`;
- `clientN.ucov.jsonl` and `server.ucov.jsonl` are non-empty;
- no process sits in the old `while (1)` FIFO-read loop.

## Related

- `native/ucov/bootstrap.py` creates the pool.
- `native/ucov/broker.py` holds the server FIFOs open.
- `feedback/ucov.py` is the Python reader/reset peer.
- `native/trace/horcrux-trace-gfs.cc` is the GlusterFS BPF trace daemon;
  it is independent of this coverage runtime.
