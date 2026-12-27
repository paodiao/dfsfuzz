# OrangeFS 72h Segmented Horcrux Campaign (Single-Host 3-Server / 3-Client)

> Status: current runbook. Last reviewed: 2026-12-25.
> Documentation map: [`../../docs/README.md`](../../docs/README.md).

## 1. Topology

Single Linux VM running:
- **3 local `pvfs2-server` instances** on `127.0.0.2:3334`, `127.0.0.3:3334`, `127.0.0.4:3334` with separate `DataStorageSpace`, `MetadataStorageSpace`, and `LogFile` under `/var/lib/horcrux-orangefs/s{0,1,2}/`, splitting metadata & data handle ranges across all 3 servers (`DistrDirServersInitial = DistrDirServersMax = 3`).
- **3 independent `pvfs2fuse` mounts** at `/mnt/ofsA`, `/mnt/ofsB`, `/mnt/ofsC` (`pvfs2fuse` runs single-threaded `-s` with `-odirect_io` and `-oattr_timeout=0`). `setup_orangefs.py` mounts each client via a per-client `PVFS2TAB_FILE` (without `-o fs_spec=...`) so `pvfs2fuse` disables its 60s default `acache`/`ncache` timeouts, alongside `-o entry_timeout=0,negative_timeout=0,attr_timeout=0` to disable kernel FUSE dcache, and unmounts via `umount` automatically if `fusermount` is not installed. Fuzzer TOPs are `<mount>/test_dfs_fuzzer`.
- **Horcrux `libucov` pool + broker**: `pvfs2-server` inherits `UCOV_ROLE=server`; each `pvfs2fuse` process unsets `UCOV_ROLE` and receives its own `UCOV_SPEC_FIFO` (`/root/shmID-tid-{A,B,C}`) + 16 client `UCOV_SPEC_SHMS`.
- **BPF uprobe tracer (`horcrux-trace-ofs`)**: attaches to OrangeFS's 19 internal `pvfs_fuse_*` callbacks in `/opt/orangefs/bin/pvfs2fuse`, plus `__ucov_start`/`__ucov_stop` in `/usr/local/lib/libucov.so` (caller PID) and optional `fuse_lib_lookup` in `/lib/x86_64-linux-gnu/libfuse.so.2` (`LOOKUP` vs `GETATTR`).

Note: `pvfs2fuse` does not support hard links or xattrs (`EOPNOTSUPP`); Horcrux automatically disables `hardlink` for `--dfs-type orangefs` (keeping `symlink`), and treats `nlink` (regular files report `st_nlink=0`) and `mtime` as B-class diagnostics.

## 2. One-Time VM Prerequisites

1. Install `rsync` inside the OrangeFS VM (`apt-get update && apt-get install -y rsync`).
2. Build and install Horcrux's `libucov.so` (ABI-compatible drop-in replacement — no need to recompile `pvfs2fuse`, `pvfs2-server`, or `libfuse.so.2`):
   ```bash
   make -C HorcruxSourceCode/native ucov
   sudo cp HorcruxSourceCode/native/ucov/libucov.so /usr/local/lib/libucov.so
   sudo ldconfig
   ```
3. Build the native OrangeFS tracer and `horcrux-dag` (on a Linux host with `clang`/`libbpf`/`go`, then sync into the VM):
   ```bash
   make -C HorcruxSourceCode/native bpf ofs
   (cd HorcruxSourceCode/dag_baseline && go build -o cmd/horcrux-dag/horcrux-dag ./cmd/horcrux-dag)
   ```
4. Provision the shared baseline directory (`/home/baseline/orangefs`) and configure `restore/restore.conf` (`ORANGEFS_BASELINE="/home/baseline/orangefs"`).

## 3. Initial Setup & Verification

```bash
sudo python3 HorcruxSourceCode/restore/setup_orangefs.py \
  --rebootstrap --reset-ucov \
  --seed-source /home/baseline/orangefs

sudo python3 HorcruxSourceCode/restore/setup_orangefs.py
```

## 4. Start Segmented Campaign

```bash
sudo python3 HorcruxSourceCode/run_orangefs_campaign.py \
  --fuzzer-config /home/HorcruxSourceCode/restore/ofs_campaign1.fuzzer.json \
  --run-dir /mnt/tbdisk/horcrux-runs/orangefs_campaign1 \
  --feedback-dir /mnt/tbdisk/horcrux-runs/orangefs_campaign1 \
  --mounts /mnt/ofsA /mnt/ofsB /mnt/ofsC \
  --fifos /root/shmID-tid-A /root/shmID-tid-B /root/shmID-tid-C \
  --servers 127.0.0.2 127.0.0.3 127.0.0.4 \
  --port 3334 \
  --fs-name orangefs \
  --server-root /var/lib/horcrux-orangefs \
  --top-marker test_dfs_fuzzer \
  --segment-sec 10m \
  --total-fuzz-sec 72h \
  --hard-mount-age-sec 720 \
  --stall-timeout-sec 300 \
  --fuzz-checkpoint-interval-sec 10 \
  --recover-reset-ucov on-ucov-failure
```

## 5. Host VM Watchdog

See [`../../docs/horcrux-vm-watchdog.md`](../../docs/horcrux-vm-watchdog.md) §14 and [`../orangefs_vm_watchdog.example.json`](../orangefs_vm_watchdog.example.json).
