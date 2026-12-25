"""Minimal Linux KCOV sampler for the client task.

The actual op is wrapped by the caller.  On unsupported hosts (or when KCOV is
not mounted) the sampler becomes a no-op and records a diagnostic; collection
must never abort the fuzzer.
"""

from __future__ import annotations

import ctypes
import mmap
import os
import struct
from contextlib import contextmanager
from typing import Iterator, List, Optional, Tuple


KCOV_INIT_TRACE = 0x80086301
KCOV_ENABLE = 0x6364
KCOV_DISABLE = 0x6365
KCOV_TRACE_PC = 0
KCOV_PATH = "/sys/kernel/debug/kcov"
KCOV_ENTRIES = 256 * 1024

# Linux mmap(2) constants.  Python's mmap module refuses to map debugfs
# files whose fstat().st_size is zero, so the fallback below calls libc
# mmap directly (the same thing the C executor does).
PROT_READ = 0x1
PROT_WRITE = 0x2
MAP_SHARED = 0x1


class KcovSampler:
    def __init__(self, path: str = KCOV_PATH) -> None:
        self.path = path
        self.enabled = False
        self.fd: Optional[int] = None
        self.mapping = None
        self._ctypes_area = None
        self._ctypes_ptr = None
        self._ctypes_len = 0
        self._libc = None
        self.diag: List[str] = []
        self.notes: List[str] = []
        self._paused = False
        self._suspend_depth = 0

    @property
    def available(self) -> bool:
        return self.mapping is not None or self._ctypes_area is not None

    def _ctypes_map(self, length: int) -> None:
        """Map the kcov buffer with libc mmap.

        Python's mmap module rejects debugfs files whose st_size is zero or
        smaller than the requested length.  The C executor maps the same
        buffer with mmap(2), so mirror that path here.
        """
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [
            ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_long,
        ]
        ptr = libc.mmap(None, length, PROT_READ | PROT_WRITE,
                        MAP_SHARED, self.fd, 0)
        if ptr in (None, ctypes.c_void_p(-1).value):
            err = ctypes.get_errno()
            raise OSError(err, "ctypes mmap failed: %s" % os.strerror(err))
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.munmap.restype = ctypes.c_int
        self._libc = libc
        self._ctypes_ptr = int(ptr)
        self._ctypes_len = length
        self._ctypes_area = (ctypes.c_uint64 * KCOV_ENTRIES).from_address(
            self._ctypes_ptr)

    def __enter__(self) -> "KcovSampler":
        try:
            import fcntl
        except ImportError:
            self.diag.append("fcntl unavailable; KCOV disabled")
            return self
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CLOEXEC)
            fcntl.ioctl(self.fd, KCOV_INIT_TRACE, KCOV_ENTRIES)
            try:
                self.mapping = mmap.mmap(
                    self.fd, KCOV_ENTRIES * 8,
                    mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
            except Exception as exc:
                self.notes.append(
                    "KCOV python mmap failed; using ctypes mmap: %s" % exc)
                self._ctypes_map(KCOV_ENTRIES * 8)
            fcntl.ioctl(self.fd, KCOV_ENABLE, KCOV_TRACE_PC)
            self.enabled = True
            self._paused = False
            self._suspend_depth = 0
            global _ACTIVE_SAMPLER
            _ACTIVE_SAMPLER = self
        except Exception as exc:
            self.diag.append("KCOV enable failed: %s" % exc)
            self._close()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._close()

    def _clear_active(self) -> None:
        global _ACTIVE_SAMPLER
        if _ACTIVE_SAMPLER is self:
            _ACTIVE_SAMPLER = None

    def suspend(self) -> bool:
        """Temporarily disable KCOV for local/noise work.

        Repeated/nested calls are reference counted; the first call issues
        KCOV_DISABLE and the last resume issues KCOV_ENABLE.
        """
        if not self.enabled or self.fd is None:
            return False
        if self._suspend_depth == 0:
            if self._paused:
                return False
            try:
                import fcntl
                fcntl.ioctl(self.fd, KCOV_DISABLE, 0)
            except OSError as exc:
                self.diag.append("KCOV suspend failed: %s" % exc)
                return False
            self._paused = True
        self._suspend_depth += 1
        return True

    def resume(self) -> None:
        if self._suspend_depth <= 0:
            return
        self._suspend_depth -= 1
        if self._suspend_depth != 0 or not self._paused:
            return
        if not self.enabled or self.fd is None:
            self._paused = False
            return
        try:
            import fcntl
            fcntl.ioctl(self.fd, KCOV_ENABLE, KCOV_TRACE_PC)
        except Exception as exc:
            self.diag.append("KCOV resume failed: %s" % exc)
            self.enabled = False
            self._paused = False
            self._clear_active()
        else:
            self._paused = False

    def stop(self) -> None:
        if self.fd is not None and self.enabled:
            if not self._paused:
                try:
                    import fcntl
                    fcntl.ioctl(self.fd, KCOV_DISABLE, 0)
                except OSError as exc:
                    self.diag.append("KCOV disable failed: %s" % exc)
            self.enabled = False
        self._paused = False
        self._suspend_depth = 0
        self._clear_active()

    def _close(self) -> None:
        try:
            self.stop()
        finally:
            if self._ctypes_ptr is not None:
                try:
                    if self._libc is not None:
                        self._libc.munmap(
                            ctypes.c_void_p(self._ctypes_ptr),
                            self._ctypes_len)
                except Exception:
                    pass
            self._ctypes_area = None
            self._ctypes_ptr = None
            self._ctypes_len = 0
            self._libc = None
            if self.mapping is not None:
                try:
                    self.mapping.close()
                except OSError:
                    pass
                self.mapping = None
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None

    def read(self) -> Tuple[List[int], bool]:
        if self._ctypes_area is not None:
            try:
                count = int(self._ctypes_area[0])
                max_pcs = KCOV_ENTRIES - 1
                truncated = count >= max_pcs
                count = min(count, max_pcs)
                pcs = [int(self._ctypes_area[i + 1])
                       for i in range(count)]
                return pcs, truncated
            except (ValueError, IndexError) as exc:
                self.diag.append("KCOV read failed: %s" % exc)
                return [], True
        if self.mapping is None:
            return [], False
        try:
            count = struct.unpack_from("Q", self.mapping, 0)[0]
            count = int(count)
            max_pcs = KCOV_ENTRIES - 1
            truncated = count >= max_pcs
            count = min(count, max_pcs)
            pcs = list(struct.unpack_from("%dQ" % count, self.mapping, 8))
            return [int(pc) for pc in pcs], truncated
        except (struct.error, ValueError) as exc:
            self.diag.append("KCOV read failed: %s" % exc)
            return [], True


_ACTIVE_SAMPLER: Optional[KcovSampler] = None


@contextmanager
def suspend_active_kcov() -> Iterator[None]:
    """Suspend the process-local KCOV sampler, if one is active."""
    sampler = _ACTIVE_SAMPLER
    if sampler is None or not sampler.suspend():
        yield
        return
    try:
        yield
    finally:
        sampler.resume()
