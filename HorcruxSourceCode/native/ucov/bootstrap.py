#!/usr/bin/env python3
"""Create the Horcrux GlusterFS ucov pools before GlusterFS starts.

`libucov` reads its FIFOs once per process.  The pools must therefore be
created before glusterd/brick and before the FUSE mounts; this helper is not
part of the fuzzer and must be run from the GlusterFS setup script.

Only use this for GlusterFS + feedback collection.  HMDFS/NFS do not use
libucov.

The pool is:
  - 210 server "unspec" areas, published on /root/areas;
  - 16 client "spec" areas, published on each spec FIFO (same 16 shmids);
  - /root/areas-collect for server thread exits;
  - /root/horcrux-ucov-pool.json for the Python reader.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import struct
import sys

IPC_RMID = 0
IPC_PRIVATE = 0
IPC_CREAT = 0o1000
UCOV_TRACE_PC = 0
AREA_BYTES = 256 << 10
SERVER_AREAS = 210
CLIENT_AREAS = 16
POOL_FILE = "/root/horcrux-ucov-pool.json"
AREAS_FIFO = "/root/areas"
COLLECT_FIFO = "/root/areas-collect"
SPEC_FIFOS = [
    "/root/shmID-tid-A",
    "/root/shmID-tid-B",
    "/root/shmID-tid-C",
]


def _libc():
    name = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(name, use_errno=True)
    libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
    libc.shmget.restype = ctypes.c_int
    libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    libc.shmat.restype = ctypes.c_void_p
    libc.shmdt.argtypes = [ctypes.c_void_p]
    libc.shmdt.restype = ctypes.c_int
    libc.shmctl.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    libc.shmctl.restype = ctypes.c_int
    return libc


def _attach(libc, shmid: int, area_bytes: int):
    ptr = libc.shmat(shmid, None, 0)
    if ptr in (None, ctypes.c_void_p(-1).value):
        return None
    return (ctypes.c_uint64 * (area_bytes // 8)).from_address(ptr)


def _detach(libc, area) -> None:
    if area is not None:
        libc.shmdt(ctypes.c_void_p(ctypes.addressof(area)))


def _create_area(libc, area_bytes: int) -> int:
    shmid = libc.shmget(IPC_PRIVATE, area_bytes, IPC_CREAT | 0o600)
    if shmid < 0:
        raise OSError(ctypes.get_errno(), "shmget failed")
    area = _attach(libc, shmid, area_bytes)
    if area is None:
        libc.shmctl(shmid, IPC_RMID, None)
        raise OSError(ctypes.get_errno(), "shmat failed")
    area[0] = 0
    area[1] = UCOV_TRACE_PC
    area[2] = 0
    _detach(libc, area)
    return shmid


def _remove_area(libc, shmid: int) -> None:
    if shmid >= 0:
        libc.shmctl(shmid, IPC_RMID, None)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _create_fifo(path: str, shmids) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    _unlink(path)
    os.mkfifo(path, 0o600)
    if shmids is None:
        return
    data = b"".join(struct.pack("i", int(s)) for s in shmids)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(ctypes.get_errno(), "fifo write failed")
            view = view[written:]
    finally:
        os.close(fd)


def _load_pool(path: str):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None


def _write_pool(path: str, pool: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(pool, handle, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def _valid_shm(libc, shmid: int, area_bytes: int) -> bool:
    area = _attach(libc, shmid, area_bytes)
    if area is None:
        return False
    _detach(libc, area)
    return True


def _validate(pool, args, libc) -> bool:
    if not isinstance(pool, dict):
        return False
    try:
        if int(pool.get("version", 0)) != 1:
            return False
        if int(pool.get("area_bytes", 0)) != AREA_BYTES:
            return False
        server = [int(v) for v in pool.get("server") or []]
        client = [int(v) for v in pool.get("client") or []]
        spec = [str(v) for v in pool.get("spec_fifos") or []]
    except (TypeError, ValueError, OverflowError):
        return False
    if len(server) != SERVER_AREAS or len(client) != CLIENT_AREAS:
        return False
    if len(spec) != len(args.spec_fifos):
        return False
    for shmid in server + client:
        if shmid < 0 or not _valid_shm(libc, shmid, AREA_BYTES):
            return False
    return True


def _reset_pool(pool, libc) -> None:
    if not isinstance(pool, dict):
        return
    for key in ("server", "client"):
        for value in pool.get(key) or []:
            try:
                _remove_area(libc, int(value))
            except (TypeError, ValueError):
                pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Create the Horcrux GlusterFS libucov pool before mount")
    parser.add_argument("--areas-fifo", default=AREAS_FIFO)
    parser.add_argument("--collect-fifo", default=COLLECT_FIFO)
    parser.add_argument("--spec-fifos", nargs="+", default=list(SPEC_FIFOS))
    parser.add_argument("--pool-file", default=POOL_FILE)
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args(argv)

    if os.name != "posix":
        print("bootstrap: SysV shm requires POSIX", file=sys.stderr)
        return 2
    if len(args.spec_fifos) < 3:
        parser.error("at least three --spec-fifos are required")
    if len(set(args.spec_fifos)) != len(args.spec_fifos):
        parser.error("--spec-fifos paths must be unique")
    fifo_paths = [args.areas_fifo, args.collect_fifo] + list(args.spec_fifos)
    if len(set(fifo_paths)) != len(fifo_paths):
        parser.error("all FIFO paths must be distinct")

    libc = _libc()
    existing = _load_pool(args.pool_file)

    if existing is not None and not args.reset:
        if not _validate(existing, args, libc):
            print("bootstrap: existing pool is invalid/stale; use --reset",
                  file=sys.stderr)
            return 1
        server = [int(v) for v in existing["server"]]
        client = [int(v) for v in existing["client"]]
        # Re-seed the FIFOs.  The shms are reused; the caller must run this
        # before starting glusterd/brick/mount.
        for shmid in server + client:
            area = _attach(libc, shmid, AREA_BYTES)
            if area is None:
                print("bootstrap: shmat %d failed during reuse" % shmid,
                      file=sys.stderr)
                return 1
            area[0] = 0
            area[1] = UCOV_TRACE_PC
            area[2] = 0
            _detach(libc, area)
        _create_fifo(args.areas_fifo, server)
        _create_fifo(args.collect_fifo, None)
        for path in args.spec_fifos:
            _create_fifo(path, client)
        existing["spec_fifos"] = list(args.spec_fifos)
        existing["areas_fifo"] = args.areas_fifo
        existing["collect_fifo"] = args.collect_fifo
        _write_pool(args.pool_file, existing)
        print("bootstrap: reused %d server + %d client areas"
              % (len(server), len(client)))
        return 0

    if args.reset and existing is not None:
        _reset_pool(existing, libc)
        _unlink(args.pool_file)
    for path in [args.areas_fifo, args.collect_fifo] + list(args.spec_fifos):
        _unlink(path)

    created_server = []
    created_client = []
    try:
        for _ in range(SERVER_AREAS):
            created_server.append(_create_area(libc, AREA_BYTES))
        for _ in range(CLIENT_AREAS):
            created_client.append(_create_area(libc, AREA_BYTES))

        _create_fifo(args.areas_fifo, created_server)
        _create_fifo(args.collect_fifo, None)
        for path in args.spec_fifos:
            _create_fifo(path, created_client)

        pool = {
            "version": 1,
            "area_bytes": AREA_BYTES,
            "trace_mode": UCOV_TRACE_PC,
            "server": created_server,
            "client": created_client,
            "spec_fifos": list(args.spec_fifos),
            "areas_fifo": args.areas_fifo,
            "collect_fifo": args.collect_fifo,
        }
        _write_pool(args.pool_file, pool)
    except OSError as exc:
        print("bootstrap: %s" % exc, file=sys.stderr)
        for shmid in created_server + created_client:
            _remove_area(libc, shmid)
        for path in [args.areas_fifo, args.collect_fifo] + list(args.spec_fifos):
            _unlink(path)
        return 1

    print("bootstrap: created %d server + %d client areas"
          % (len(created_server), len(created_client)))
    print("bootstrap: pool=%s" % args.pool_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
