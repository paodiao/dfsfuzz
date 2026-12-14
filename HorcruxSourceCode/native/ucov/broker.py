#!/usr/bin/env python3
"""Hold the ucov server FIFOs open for the lifetime of a GlusterFS run.

A FIFO is a pipe, not a persistent file: buffered shmids disappear when
the last open descriptor is closed.  The setup starts this helper before
glusterd so the 210 server shmids are already in ``/root/areas`` when the
brick threads first ask for one.  The helper never reads the FIFOs; the
fuzzer's ``UcovServer`` drain thread remains the only consumer of
``/root/areas-collect``.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import struct
import sys
import time


DEFAULT_POOL_FILE = "/root/horcrux-ucov-pool.json"
DEFAULT_AREAS_FIFO = "/root/areas"
DEFAULT_COLLECT_FIFO = "/root/areas-collect"
DEFAULT_PID_FILE = "/run/horcrux-ucov-broker.pid"
SERVER_AREAS = 210


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.001)
            continue
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError("short write to ucov FIFO")
        view = view[written:]


def load_server_ids(pool_file: str = DEFAULT_POOL_FILE) -> list[int]:
    try:
        with open(pool_file, "r", encoding="utf-8") as handle:
            pool = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read ucov pool %s: %s" % (pool_file, exc))
    raw = pool.get("server")
    if not isinstance(raw, list) or len(raw) != SERVER_AREAS:
        raise ValueError("ucov pool server list must contain %d ids" %
                         SERVER_AREAS)
    ids: list[int] = []
    for item in raw:
        try:
            value = int(item)
        except (TypeError, ValueError):
            raise ValueError("ucov pool server list contains a non-integer")
        if value < 0:
            raise ValueError("ucov pool server list contains a negative id")
        ids.append(value)
    if len(set(ids)) != SERVER_AREAS:
        raise ValueError("ucov pool server list contains duplicates")
    return ids


def seed_areas(areas_fifo: str, ids: list[int]) -> int:
    fd = os.open(areas_fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        data = b"".join(struct.pack("i", shmid) for shmid in ids)
        write_all(fd, data)
    except OSError:
        os.close(fd)
        raise
    return fd


def hold_collect(collect_fifo: str) -> int:
    return os.open(collect_fifo, os.O_RDWR | os.O_NONBLOCK)


def write_pidfile(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="ascii") as handle:
        handle.write("%d\n" % os.getpid())
    os.replace(tmp, path)


def remove_pidfile(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hold ucov server FIFOs open for a GlusterFS run")
    parser.add_argument("--pool-file", default=DEFAULT_POOL_FILE)
    parser.add_argument("--areas-fifo", default=DEFAULT_AREAS_FIFO)
    parser.add_argument("--collect-fifo", default=DEFAULT_COLLECT_FIFO)
    parser.add_argument("--pid-file", default=DEFAULT_PID_FILE)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if os.name != "posix":
        print("broker: POSIX FIFOs are required", file=sys.stderr)
        return 2

    try:
        ids = load_server_ids(args.pool_file)
        areas_fd = seed_areas(args.areas_fifo, ids)
        collect_fd = hold_collect(args.collect_fifo)
        write_pidfile(args.pid_file)
    except (OSError, ValueError) as exc:
        print("broker: %s" % exc, file=sys.stderr)
        return 1

    stop = False

    def _stop(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print("broker: ready pid=%d areas=%d" % (os.getpid(), len(ids)),
          file=sys.stderr, flush=True)

    try:
        while not stop:
            time.sleep(0.5)
    finally:
        try:
            os.close(areas_fd)
        except OSError:
            pass
        try:
            os.close(collect_fd)
        except OSError:
            pass
        remove_pidfile(args.pid_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
