# libucov (Horcrux copy)

> Status: current libucov build/deploy reference. Last reviewed: 2026-12-13.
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
single-host Horcrux setup needs strict role separation and per-mount FIFOs.

### Roles

```text
UCOV_ROLE=server:
  glusterd + brick
  - never read a spec FIFO
  - only /root/areas + /root/areas-collect (210 unspec areas)

UCOV_ROLE=client (or unset):
  FUSE mount
  - never read /root/areas
  - only UCOV_SPEC_FIFO (16 spec areas)
```

This stops both directions of pool competition: server never consumes
client areas, client never consumes server unspec areas.

### Per-client spec FIFO

`/root/shmID-tid` is single-consumer.  Three FUSE mounts cannot share one
FIFO: the first process consumes all 16 shmids, the next reads zero and
would hang or disable itself.

`UCOV_SPEC_FIFO` selects the FIFO path (default `/root/shmID-tid`).
The bootstrap creates one FIFO per mount:

```text
/root/shmID-tid-A
/root/shmID-tid-B
/root/shmID-tid-C
```

Each FIFO is filled with the same 16 client shmids.  The areas are a shared
fan-out pool; the client identity is `area[2] = client pid`, not the FIFO
name.  If a mount reads another client's FIFO it still maps the same
areas; no client mixing occurs.

### Startup hardening

`__ucov_start` now:

- reads `UCOV_SPEC_FIFO`;
- stops on a short read instead of spinning in `while (1)`;
- validates `shmat` and skips invalid shmids;
- closes the FIFO fd.

`__setup_unspec_area` skips entirely for client roles and closes the FIFO
fd after reading.

## FIFO protocol

| FIFO | Direction | Purpose |
|---|---|---|
| `/root/areas` | producer → server worker | 210 unspec area free list |
| `/root/areas-collect` | server worker → producer | returned unspec shmids |
| `shmID-tid-*` | producer → FUSE mount | 16 spec shmids, one copy per mount |

All entries are 4-byte shmids.  The coverage data is in anonymous SysV
shm segments.  There is no in-band client/server registration; the
bootstrap JSON and environment are the source of truth.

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

The spec FIFO is consumed once by its FUSE process.  After unmounting and
remounting a client, unmount all three clients and re-run this helper so
the FIFOs are re-seeded; otherwise the remounted FUSE process reads an
empty FIFO and produces no client coverage.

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
systemctl start glusterd
```

If bricks are started from a separate systemd unit, add the same
`Environment=UCOV_ROLE=server` there too, then verify
`/proc/<brick-pid>/environ`.

Start each client with its own spec FIFO and without the server role:

```bash
env -u UCOV_ROLE UCOV_SPEC_FIFO=/root/shmID-tid-A \
  mount -t glusterfs <server>:/test-volume /mnt/gfsA
```

## Verify

```bash
strings /root/dfs-fuzzing/libucov.so | grep -E 'UCOV_ROLE|UCOV_SPEC_FIFO'
ldd /usr/local/sbin/glusterfsd | grep ucov

tr '\0' '\n' < /proc/<glusterd-pid>/environ | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<brick-pid>/environ   | grep UCOV_ROLE=server
tr '\0' '\n' < /proc/<fuse-pid>/environ    | grep UCOV_SPEC_FIFO
tr '\0' '\n' < /proc/<fuse-pid>/environ    | grep UCOV_ROLE=server  # no output

python3 -m json.tool /root/horcrux-ucov-pool.json
ls -l /root/areas /root/areas-collect /root/shmID-tid-A/B/C
ipcs -m | grep 262144 | wc -l       # 226 areas
grep -c SYSV /proc/<fuzzer-pid>/maps   # 226 (210 server + 16 client)
grep -c SYSV /proc/<fuse-pid>/maps     # 16 client areas
```

After a consistency-passing round:

- brick `/proc/<pid>/environ` contains `UCOV_ROLE=server`;
- FUSE `/proc/<pid>/environ` contains `UCOV_SPEC_FIFO=...` and no
  `UCOV_ROLE=server`;
- `clientN.ucov.jsonl` and `server.ucov.jsonl` are non-empty;
- no process sits in the old `while (1)` FIFO-read loop.

## Related

- `native/ucov/bootstrap.py` creates the pool.
- `feedback/ucov.py` is the Python reader/reset peer.
- `native/trace/horcrux-trace-gfs.cc` is the GlusterFS BPF trace daemon;
  it is independent of this coverage runtime.
