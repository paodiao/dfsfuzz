"""os.* call recorder used by the child process.

The recorder is deliberately conservative: it only records calls whose path is
under the process's TOP mount, so logging and unrelated helper I/O do not
pollute the DAG call windows.  It writes one JSONL stream per client.
"""

from __future__ import annotations

import errno
import json
import os
import time
from typing import Dict, List, Optional

from .kcov import suspend_active_kcov


class CallRecorder:
    def __init__(
        self,
        *,
        round_dir: Optional[str] = None,
        round_id: int = 0,
        client: int = -1,
        mount: str = "",
        dfs_type: str = "",
        op_id: int = 0,
    ) -> None:
        self.round_dir = round_dir
        self.round_id = round_id
        self.client = client
        self.mount = os.path.normpath(mount) if mount else ""
        self.dfs_type = dfs_type
        self.op_id = op_id
        self.enabled = bool(round_dir and self.mount)
        self.failed = False
        self.diag: List[str] = []
        self.seq = 0
        self.fd_path: Dict[int, str] = {}
        self._saved: Dict[str, object] = {}
        self._handle = None

    def __enter__(self) -> "CallRecorder":
        if not self.enabled:
            return self
        try:
            with suspend_active_kcov():
                os.makedirs(self.round_dir, exist_ok=True)
                path = os.path.join(
                    self.round_dir, "client%d.calls.jsonl" % self.client)
                self._handle = open(path, "w", encoding="utf-8", buffering=1)
            self._install()
        except Exception as exc:
            self.failed = True
            self.diag.append("recorder setup failed: %s" % exc)
            self._disable()
            try:
                self._uninstall()
            except Exception:
                pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._uninstall()
        except Exception as exc:
            self.failed = True
            self.diag.append("recorder uninstall failed: %s" % exc)
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                with suspend_active_kcov():
                    handle.flush()
            except Exception as exc:
                self.failed = True
                self.diag.append("recorder flush failed: %s" % exc)
            try:
                with suspend_active_kcov():
                    handle.close()
            except Exception as exc:
                self.failed = True
                self.diag.append("recorder close failed: %s" % exc)

    def _disable(self, reason: str = "") -> None:
        if not self.failed and reason:
            self.failed = True
            self.diag.append(reason)
        self.enabled = False
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                with suspend_active_kcov():
                    handle.flush()
            except Exception:
                pass
            try:
                with suspend_active_kcov():
                    handle.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # filtering / recording
    # ------------------------------------------------------------------
    def _path_text(self, path: object) -> Optional[str]:
        if path is None:
            return None
        try:
            text = os.fspath(path)
        except TypeError:
            try:
                text = str(path)
            except Exception:
                return None
        if isinstance(text, bytes):
            try:
                text = os.fsdecode(text)
            except (TypeError, UnicodeDecodeError):
                return None
        if not isinstance(text, str):
            return None
        return text

    def _under_mount(self, path: object) -> bool:
        text = self._path_text(path)
        if text is None:
            return False
        try:
            absolute = os.path.abspath(text)
            common = os.path.commonpath([absolute, self.mount])
        except (OSError, ValueError):
            return False
        return common == self.mount

    def _ret_of(self, value: object) -> int:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, (bytes, bytearray, memoryview)):
            return len(value)
        return 0

    def _record(
        self,
        api_name: str,
        call_name: str,
        path: object,
        path2: object = "",
        fd: int = -1,
        flags: int = 0,
        ret: int = 0,
        start_ns: Optional[int] = None,
        end_ns: Optional[int] = None,
        fd_derived: bool = False,
    ) -> None:
        if not self.enabled or self._handle is None:
            return
        with suspend_active_kcov():
            try:
                text = self._path_text(path)
                text2 = self._path_text(path2) if path2 is not None else ""
                if text is None or text2 is None or not self._under_mount(text):
                    return
                now = time.monotonic_ns()
                self.seq += 1
                payload = {
                    "schema_version": 1,
                    "seq": self.seq,
                    "op_id": self.op_id,
                    "round_id": self.round_id,
                    "client": self.client,
                    "pid": os.getpid(),
                    "api_name": api_name,
                    "call_name": call_name,
                    "path": text,
                    "path2": text2,
                    "fd": fd,
                    "flags": flags,
                    "fd_derived": bool(fd_derived),
                    "start_ns": start_ns if start_ns is not None else now,
                    "end_ns": end_ns if end_ns is not None else now,
                    "ret": ret,
                }
                self._handle.write(json.dumps(payload, sort_keys=True) + "\n")
            except Exception as exc:
                self._disable("recorder write failed: %s" % exc)

    # ------------------------------------------------------------------
    # wrappers
    # ------------------------------------------------------------------
    def _install(self) -> None:
        self._wrap_open()
        self._wrap_simple("read", "read", 0)
        self._wrap_simple("write", "write", 0)
        self._wrap_simple("fsync", "fsync", 0)
        self._wrap_simple("close", "close", 0)
        self._wrap_simple("stat", "stat", 0)
        self._wrap_simple("unlink", "unlink", 0)
        self._wrap_simple("remove", "unlink", 0, save_key="remove")
        self._wrap_simple("mkdir", "mkdir", 0, mode_arg=True)
        self._wrap_simple("rmdir", "rmdir", 0)
        self._wrap_simple("chmod", "chmod", 0, mode_arg=True)
        self._wrap_simple("readlink", "readlink", 0)
        self._wrap_simple("getxattr", "getxattr", 0)
        self._wrap_simple("setxattr", "setxattr", 0)
        self._wrap_two_path("rename", "rename", path_is_first=True)
        self._wrap_two_path("replace", "rename", path_is_first=True,
                            save_key="replace")
        self._wrap_two_path("link", "link", path_is_first=False)
        self._wrap_two_path("symlink", "symlink", path_is_first=False)
        self._wrap_listdir()

    def _save(self, name: str, value: object) -> None:
        if name not in self._saved:
            self._saved[name] = value

    def _uninstall(self) -> None:
        for name, value in list(self._saved.items()):
            try:
                setattr(os, name, value)
            except Exception as exc:
                self.failed = True
                self.diag.append("recorder restore %s failed: %s" % (name, exc))
            self._saved.pop(name, None)

    def _wrap_open(self) -> None:
        original = os.open
        self._save("open", original)

        def wrapped(path, flags, mode=0o777, *, dir_fd=None):
            start = time.monotonic_ns()
            try:
                fd = original(path, flags, mode, dir_fd=dir_fd)
            except OSError as exc:
                self._record("os.open", "open", path, fd=-1,
                             flags=int(flags), ret=-int(exc.errno or errno.EIO),
                             start_ns=start, end_ns=time.monotonic_ns())
                raise
            with suspend_active_kcov():
                text = self._path_text(path)
                if text is not None and self._under_mount(text):
                    self.fd_path[int(fd)] = text
                self._record("os.open", "open", path, fd=int(fd),
                             flags=int(flags), ret=int(fd), start_ns=start,
                             end_ns=time.monotonic_ns())
            return fd

        os.open = wrapped

    def _wrap_simple(self, name: str, call_name: str, path_arg: int,
                     mode_arg: bool = False, save_key: Optional[str] = None) -> None:
        original = getattr(os, name, None)
        if original is None or (save_key or name) in self._saved:
            return
        self._save(save_key or name, original)

        def wrapped(*args, **kwargs):
            start = time.monotonic_ns()
            fd_derived = call_name in ("read", "write", "fsync", "close")
            try:
                value = original(*args, **kwargs)
            except OSError as exc:
                path = args[path_arg] if len(args) > path_arg else ""
                fd = -1
                if fd_derived:
                    try:
                        fd = int(path)
                    except (TypeError, ValueError):
                        fd = -1
                    path = self.fd_path.get(fd, "")
                self._record("os." + name, call_name, path, fd=fd,
                             ret=-int(exc.errno or errno.EIO),
                             start_ns=start, end_ns=time.monotonic_ns(),
                             fd_derived=fd_derived)
                raise
            with suspend_active_kcov():
                path = args[path_arg] if len(args) > path_arg else ""
                fd = -1
                if fd_derived:
                    try:
                        fd = int(path)
                    except (TypeError, ValueError):
                        fd = -1
                    path = self.fd_path.get(fd, "")
                    ret = self._ret_of(value)
                else:
                    ret = 0
                flags = 0
                if name == "chmod" and len(args) > 1:
                    try:
                        flags = int(args[1])
                    except (TypeError, ValueError):
                        flags = 0
                self._record("os." + name, call_name, path, fd=fd,
                             flags=flags, ret=ret, start_ns=start,
                             end_ns=time.monotonic_ns(),
                             fd_derived=fd_derived)
                if call_name == "close" and fd in self.fd_path:
                    self.fd_path.pop(fd, None)
            return value

        setattr(os, name, wrapped)

    def _wrap_two_path(self, name: str, call_name: str,
                       path_is_first: bool,
                       save_key: Optional[str] = None) -> None:
        original = getattr(os, name, None)
        if original is None or (save_key or name) in self._saved:
            return
        self._save(save_key or name, original)

        def wrapped(src, dst, *args, **kwargs):
            start = time.monotonic_ns()
            try:
                value = original(src, dst, *args, **kwargs)
            except OSError as exc:
                with suspend_active_kcov():
                    first, second = ((src, dst) if path_is_first
                                     else (dst, src))
                    if (call_name not in ("rename", "link") or
                            self._under_mount(second)):
                        self._record(
                            "os." + name, call_name, first, second,
                            ret=-int(exc.errno or errno.EIO),
                            start_ns=start, end_ns=time.monotonic_ns())
                raise
            # rename: Path=old, Path2=new.
            # link/symlink: Path=new linkpath, Path2=existing source/target.
            with suspend_active_kcov():
                first, second = (src, dst) if path_is_first else (dst, src)
                if (call_name in ("rename", "link") and
                        not self._under_mount(second)):
                    return value
                self._record("os." + name, call_name, first, second,
                             ret=0, start_ns=start,
                             end_ns=time.monotonic_ns())
            return value

        setattr(os, name, wrapped)

    def _wrap_listdir(self) -> None:
        original = os.listdir
        self._save("listdir", original)

        def wrapped(path="."):
            start = time.monotonic_ns()
            try:
                value = original(path)
            except OSError as exc:
                self._record("os.listdir", "open", path,
                             ret=-int(exc.errno or errno.EIO),
                             start_ns=start, end_ns=time.monotonic_ns())
                raise
            end = time.monotonic_ns()
            # The DAG model treats listdir as open + getdents64 + close.
            with suspend_active_kcov():
                self._record("os.listdir", "open", path, ret=0,
                             start_ns=start, end_ns=end)
                self._record("os.listdir", "getdents64", path,
                             ret=len(value), start_ns=start, end_ns=end)
                self._record("os.listdir", "close", path, ret=0,
                             start_ns=start, end_ns=end)
            return value

        os.listdir = wrapped


class NullRecorder:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None
