"""GlusterFS ucov helpers.

``libucov.so`` is a GlusterFS-side runtime; the fuzzer only owns the SysV
shared memory and the FIFO hand-off.  The pool itself is created by
``native/ucov/bootstrap.py`` before GlusterFS starts.  This module only
attaches to that pool and reads/resets the areas.

Roles are assigned by the environment:

- ``UCOV_ROLE=server`` (glusterd/brick): only ``/root/areas`` unspec areas.
- ``UCOV_ROLE=client`` (or unset; FUSE mount): only the spec areas.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import json
import os
import stat
import struct
import threading
import time
from typing import Dict, List, Optional

AREA_BYTES = 256 << 10
AREA_WORDS = AREA_BYTES // 8
MAX_PCS = AREA_WORDS - 3
FIFO_SERVER = "/root/areas"
FIFO_COLLECT = "/root/areas-collect"
POOL_FILE = "/root/horcrux-ucov-pool.json"
UCOV_TRACE_PC = 0
SERVER_AREAS = 210
CLIENT_AREAS = 16

_LIBC = None


def _libc():
    global _LIBC
    if _LIBC is not None:
        return _LIBC
    try:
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
        _LIBC = libc
    except Exception:
        _LIBC = None
    return _LIBC


def _attach(libc, shmid: int):
    ptr = libc.shmat(shmid, None, 0)
    if ptr in (None, ctypes.c_void_p(-1).value):
        return None
    return (ctypes.c_uint64 * AREA_WORDS).from_address(ptr)


def _detach(libc, area) -> None:
    if area is not None:
        libc.shmdt(ctypes.c_void_p(ctypes.addressof(area)))


def _is_fifo(path: str) -> bool:
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except OSError:
        return False


def _pool_id_list(value, name: str, expected: int) -> List[int]:
    if not isinstance(value, list):
        raise ValueError("ucov pool %s must be a list" % name)
    ids: List[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("ucov pool %s contains a non-integer id" % name)
        if item < 0:
            raise ValueError("ucov pool %s contains a negative id" % name)
        ids.append(item)
    if len(ids) != expected:
        raise ValueError("ucov pool needs %d %s" % (expected, name))
    if len(set(ids)) != len(ids):
        raise ValueError("ucov pool %s contains duplicate ids" % name)
    return ids


def load_pool(path: str = POOL_FILE) -> Dict[str, object]:
    """Load and validate the bootstrap pool description."""
    with open(path, "r", encoding="utf-8") as handle:
        pool = json.load(handle)
    if not isinstance(pool, dict):
        raise ValueError("ucov pool is not an object")
    version = pool.get("version", 0)
    area_bytes = pool.get("area_bytes", 0)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("ucov pool version is not an integer")
    if version != 1:
        raise ValueError("unsupported ucov pool version")
    if isinstance(area_bytes, bool) or not isinstance(area_bytes, int):
        raise ValueError("ucov pool area_bytes is not an integer")
    if area_bytes != AREA_BYTES:
        raise ValueError("ucov pool area_bytes mismatch")
    server = _pool_id_list(pool.get("server"), "server", SERVER_AREAS)
    client = _pool_id_list(pool.get("client"), "client", CLIENT_AREAS)
    if set(server) & set(client):
        raise ValueError("ucov pool server/client ids overlap")
    raw_fifos = pool.get("spec_fifos")
    if not isinstance(raw_fifos, list):
        raise ValueError("ucov pool spec_fifos must be a list")
    spec_fifos: List[str] = []
    for item in raw_fifos:
        if not isinstance(item, str) or not item:
            raise ValueError("ucov pool spec_fifos contains an invalid path")
        spec_fifos.append(item)
    if len(spec_fifos) < 3:
        raise ValueError("ucov pool needs at least three spec fifos")
    if len(set(spec_fifos)) != len(spec_fifos):
        raise ValueError("ucov pool spec_fifos contains duplicates")
    areas_fifo = pool.get("areas_fifo") or FIFO_SERVER
    collect_fifo = pool.get("collect_fifo") or FIFO_COLLECT
    if not isinstance(areas_fifo, str) or not areas_fifo:
        raise ValueError("ucov pool areas_fifo is invalid")
    if not isinstance(collect_fifo, str) or not collect_fifo:
        raise ValueError("ucov pool collect_fifo is invalid")
    return {
        "version": 1,
        "area_bytes": AREA_BYTES,
        "trace_mode": UCOV_TRACE_PC,
        "server": server,
        "client": client,
        "spec_fifos": spec_fifos,
        "areas_fifo": areas_fifo,
        "collect_fifo": collect_fifo,
    }


class UcovServer:
    """Attach to the bootstrap-owned 210 server/unspec areas."""

    def __init__(self, pool_file: str = POOL_FILE) -> None:
        self.pool_file = pool_file
        self.libc = None
        self.shmid: List[int] = []
        self.areas = []
        self.shmid_set = set()
        self.areas_fifo = FIFO_SERVER
        self.collect_fifo = FIFO_COLLECT
        self.fd_areas: Optional[int] = None
        self.fd_collect: Optional[int] = None
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self.started = False
        self.diag: List[str] = []

    def start(self) -> bool:
        if os.name != "posix":
            self.diag.append("ucov server requires POSIX")
            return False
        libc = _libc()
        if libc is None:
            self.diag.append("ucov server libc unavailable")
            return False
        try:
            pool = load_pool(self.pool_file)
        except (OSError, ValueError) as exc:
            self.diag.append("ucov server pool: %s" % exc)
            return False
        self.areas_fifo = str(pool["areas_fifo"])
        self.collect_fifo = str(pool["collect_fifo"])
        missing = [path for path in
                   [self.areas_fifo, self.collect_fifo] + list(pool["spec_fifos"])
                   if not _is_fifo(path)]
        if missing:
            self.diag.append("ucov fifo missing or not a fifo: %s"
                             % ", ".join(missing))
            return False
        self.libc = libc
        self.shmid = list(pool["server"])
        self.shmid_set = set(self.shmid)
        for shmid in self.shmid:
            area = _attach(libc, shmid)
            if area is None:
                self.diag.append("ucov server shmat %d failed" % shmid)
                self._detach_areas()
                return False
            self.areas.append(area)
        try:
            self.fd_areas = os.open(
                self.areas_fifo, os.O_RDWR | os.O_NONBLOCK)
            self.fd_collect = os.open(
                self.collect_fifo, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            self.diag.append("ucov server fifo: %s" % exc)
            self._close_fds()
            self._detach_areas()
            return False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._drain, name="ucov-drain", daemon=True)
        self._thread.start()
        self.started = True
        return True

    def _detach_areas(self) -> None:
        if self.libc is not None:
            for area in self.areas:
                _detach(self.libc, area)
        self.areas = []
        self.shmid = []
        self.shmid_set = set()

    def _close_fds(self) -> None:
        for name in ("fd_areas", "fd_collect"):
            fd = getattr(self, name)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, name, None)

    def _drain(self) -> None:
        """Recycle server shmids returned through /root/areas-collect."""
        while self._stop is not None and not self._stop.is_set():
            try:
                data = os.read(self.fd_collect, 4)
            except BlockingIOError:
                data = b""
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EINTR):
                    data = b""
                else:
                    self.diag.append("ucov drain read: %s" % exc)
                    return
            if len(data) != 4:
                time.sleep(0.005)
                continue
            shmid = struct.unpack("i", data)[0]
            if shmid not in self.shmid_set:
                continue
            payload = struct.pack("i", shmid)
            while self._stop is not None and not self._stop.is_set():
                try:
                    os.write(self.fd_areas, payload)
                    break
                except BlockingIOError:
                    time.sleep(0.001)
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EINTR):
                        time.sleep(0.001)
                        continue
                    self.diag.append("ucov drain write: %s" % exc)
                    return

    def reset(self) -> None:
        for area in self.areas:
            area[0] = 0
            area[1] = UCOV_TRACE_PC

    def collect(self, round_dir: str, round_id: int = 0) -> None:
        pcs = set()
        truncated = False
        for area in self.areas:
            raw = int(area[0])
            if raw >= MAX_PCS:
                truncated = True
            count = min(raw, MAX_PCS)
            for i in range(count):
                pcs.add(int(area[i + 3]))
        path = os.path.join(round_dir, "server.ucov.jsonl")
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "round_id": round_id,
                    "client": -1,
                    "source": "ucov-server",
                    "pcs": sorted(pcs),
                    "truncated": truncated,
                }, sort_keys=True) + "\n")
        except OSError as exc:
            self.diag.append("ucov server write failed: %s" % exc)
        finally:
            self.reset()

    def close(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._stop = None
        self._close_fds()
        self._detach_areas()
        self.started = False


class UcovClientPool:
    """Parent-side view of the 16 client areas; used to clear stale pids."""

    def __init__(self, pool_file: str = POOL_FILE) -> None:
        self.pool_file = pool_file
        self.libc = None
        self.shmid: List[int] = []
        self.areas = []
        self.started = False
        self.diag: List[str] = []

    def start(self) -> bool:
        if os.name != "posix":
            self.diag.append("ucov client pool requires POSIX")
            return False
        libc = _libc()
        if libc is None:
            self.diag.append("ucov client pool libc unavailable")
            return False
        try:
            pool = load_pool(self.pool_file)
        except (OSError, ValueError) as exc:
            self.diag.append("ucov client pool: %s" % exc)
            return False
        self.libc = libc
        self.shmid = list(pool["client"])
        for shmid in self.shmid:
            area = _attach(libc, shmid)
            if area is None:
                self.diag.append("ucov client pool shmat %d failed" % shmid)
                self.close()
                return False
            self.areas.append(area)
        self.started = True
        return True

    def reset(self) -> None:
        for area in self.areas:
            area[0] = 0
            area[2] = 0

    def close(self) -> None:
        if self.libc is not None:
            for area in self.areas:
                _detach(self.libc, area)
        self.areas = []
        self.shmid = []
        self.started = False


class UcovClient:
    """Child-side view of one client area."""

    def __init__(self, client: int, round_dir: str,
                 round_id: int = 0,
                 pool_file: str = POOL_FILE) -> None:
        self.client = client
        self.round_dir = round_dir
        self.round_id = round_id
        self.pool_file = pool_file
        self.libc = None
        self.shmid = -1
        self.area = None
        self.enabled = False
        self.diag: List[str] = []

    def start(self) -> bool:
        if os.name != "posix":
            self.diag.append("ucov client requires POSIX")
            return False
        libc = _libc()
        if libc is None:
            self.diag.append("ucov client libc unavailable")
            return False
        try:
            pool = load_pool(self.pool_file)
        except (OSError, ValueError) as exc:
            self.diag.append("ucov client pool: %s" % exc)
            return False
        client_ids = pool["client"]
        if self.client < 0 or self.client >= len(client_ids):
            self.diag.append("ucov client index %d out of range" % self.client)
            return False
        self.libc = libc
        self.shmid = int(client_ids[self.client])
        area = _attach(libc, self.shmid)
        if area is None:
            self.diag.append("ucov client shmat %d failed" % self.shmid)
            self.shmid = -1
            return False
        self.area = area
        self.area[0] = 0
        self.area[1] = UCOV_TRACE_PC
        self.area[2] = os.getpid()
        self.enabled = True
        return True

    def _release(self) -> None:
        if self.area is not None and self.libc is not None:
            _detach(self.libc, self.area)
        self.area = None
        self.enabled = False

    def stop(self) -> bool:
        if not self.enabled or self.area is None:
            return True
        ok = True
        try:
            raw = int(self.area[0])
            truncated = raw >= MAX_PCS
            count = min(raw, MAX_PCS)
            pcs = [int(self.area[i + 3]) for i in range(count)]
            path = os.path.join(
                self.round_dir, "client%d.ucov.jsonl" % self.client)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "round_id": self.round_id,
                    "client": self.client,
                    "source": "ucov-client",
                    "pcs": pcs,
                    "truncated": truncated,
                }, sort_keys=True) + "\n")
        except (OSError, ValueError) as exc:
            self.diag.append("ucov client write failed: %s" % exc)
            ok = False
        finally:
            self._release()
        return ok
