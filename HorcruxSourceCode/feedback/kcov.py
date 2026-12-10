"""Minimal Linux KCOV sampler for the client task.

The actual op is wrapped by the caller.  On unsupported hosts (or when KCOV is
not mounted) the sampler becomes a no-op and records a diagnostic; collection
must never abort the fuzzer.
"""

from __future__ import annotations

import mmap
import os
import struct
from typing import List, Optional, Tuple


KCOV_INIT_TRACE = 0x80086301
KCOV_ENABLE = 0x6364
KCOV_DISABLE = 0x6365
KCOV_TRACE_PC = 0
KCOV_PATH = "/sys/kernel/debug/kcov"
KCOV_ENTRIES = 64 * 1024


class KcovSampler:
    def __init__(self, path: str = KCOV_PATH) -> None:
        self.path = path
        self.enabled = False
        self.fd: Optional[int] = None
        self.mapping = None
        self.diag: List[str] = []

    def __enter__(self) -> "KcovSampler":
        try:
            import fcntl
        except ImportError:
            self.diag.append("fcntl unavailable; KCOV disabled")
            return self
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CLOEXEC)
            fcntl.ioctl(self.fd, KCOV_INIT_TRACE, KCOV_ENTRIES)
            self.mapping = mmap.mmap(
                self.fd, KCOV_ENTRIES * 8,
                mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
            fcntl.ioctl(self.fd, KCOV_ENABLE, KCOV_TRACE_PC)
            self.enabled = True
        except OSError as exc:
            self.diag.append("KCOV enable failed: %s" % exc)
            self._close()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._close()

    def stop(self) -> None:
        if self.fd is not None and self.enabled:
            try:
                import fcntl
                fcntl.ioctl(self.fd, KCOV_DISABLE, 0)
            except OSError as exc:
                self.diag.append("KCOV disable failed: %s" % exc)
            finally:
                self.enabled = False

    def _close(self) -> None:
        try:
            self.stop()
        finally:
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
