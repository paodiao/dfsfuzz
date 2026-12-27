"""Thin launcher for the standalone native trace daemon.

The daemon contract is intentionally small: it receives the round output
directory through ``HORCRUX_TRACE_OUT`` (and argv), writes ``events.jsonl``
there, and exits on SIGTERM.  If no daemon is configured the DAG stage simply
sees an empty event stream.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import List, Optional


class TraceDaemon:
    def __init__(self, binary: str = "", dfs_type: str = "",
                 fuse_so: str = "", bpf_path: str = "",
                 trace_root: str = "",
                 orangefs_fuse_bin: str = "",
                 orangefs_ucov_so: str = "",
                 orangefs_libfuse_so: str = "",
                 orangefs_trace_root: str = "") -> None:
        self.binary = binary
        self.dfs_type = dfs_type
        self.fuse_so = fuse_so or (
            "/usr/local/lib/glusterfs/11dev/xlator/mount/fuse.so")
        self.bpf_path = bpf_path
        self.trace_root = trace_root
        self.orangefs_fuse_bin = orangefs_fuse_bin or "/opt/orangefs/bin/pvfs2fuse"
        self.orangefs_ucov_so = orangefs_ucov_so or "/usr/local/lib/libucov.so"
        self.orangefs_libfuse_so = orangefs_libfuse_so or ""
        self.orangefs_trace_root = orangefs_trace_root
        self.proc: Optional[subprocess.Popen] = None
        self.ready = True
        self.ready_detail = {}
        self.ready_timeout = 10.0
        self.stats_path: Optional[str] = None
        self.stats = {}
        self._stats_read = False
        self.diag: List[str] = []

    def start(self, round_dir: str) -> bool:
        self.ready = True
        self.ready_detail = {}
        self.stats = {}
        self._stats_read = False
        if not self.binary:
            self.stats_path = None
            return True
        events = os.path.join(round_dir, "events.jsonl")
        ready_path = os.path.join(round_dir, "trace.ready")
        self.stats_path = (
            os.path.join(round_dir, "trace.stats.json")
            if self.dfs_type in ("nfs", "glusterfs", "orangefs") else None)
        try:
            if os.path.exists(ready_path):
                os.unlink(ready_path)
        except OSError as exc:
            self.diag.append("trace ready cleanup failed: %s" % exc)
        env = dict(os.environ)
        env["HORCRUX_TRACE_OUT"] = events
        env["HORCRUX_TRACE_DFS"] = self.dfs_type
        if self.dfs_type == "glusterfs":
            args = [self.binary, "--fuse-so", self.fuse_so]
            if self.bpf_path:
                args.extend(["--bpf", self.bpf_path])
            args.extend(["--out", events, "--ready", ready_path])
            if self.stats_path is not None:
                args.extend(["--stats", self.stats_path])
            if self.trace_root:
                args.extend(["--trace-root", self.trace_root])
        elif self.dfs_type == "orangefs":
            args = [self.binary, "--pvfs2fuse", self.orangefs_fuse_bin]
            if self.orangefs_ucov_so:
                args.extend(["--ucov-so", self.orangefs_ucov_so])
            if self.orangefs_libfuse_so:
                args.extend(["--libfuse-so", self.orangefs_libfuse_so])
            if self.bpf_path:
                args.extend(["--bpf", self.bpf_path])
            args.extend(["--out", events, "--ready", ready_path])
            if self.stats_path is not None:
                args.extend(["--stats", self.stats_path])
            if self.orangefs_trace_root:
                args.extend(["--trace-root", self.orangefs_trace_root])
        else:
            args = [self.binary, "--out", events, "--dfs", self.dfs_type,
                    "--ready", ready_path]
            if self.stats_path is not None:
                args.extend(["--stats", self.stats_path])
        try:
            self.proc = subprocess.Popen(
                args,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.diag.append("trace daemon start failed: %s" % exc)
            self.proc = None
            self.ready = False
            return False
        return self._wait_ready(ready_path)

    def _wait_ready(self, ready_path: str) -> bool:
        deadline = time.monotonic() + max(0.0, self.ready_timeout)
        while time.monotonic() < deadline:
            if os.path.exists(ready_path):
                try:
                    with open(ready_path, "r", encoding="utf-8") as handle:
                        detail = json.load(handle)
                except Exception as exc:
                    self.diag.append("trace ready file invalid: %s" % exc)
                    self.ready = False
                    self.stop()
                    return False
                if not isinstance(detail, dict):
                    self.diag.append("trace ready file is not an object")
                    self.ready = False
                    self.stop()
                    return False
                attached = detail.get("attached")
                failed = detail.get("failed", 0)
                try:
                    attached_ok = attached is None or int(attached) > 0
                except (TypeError, ValueError):
                    attached_ok = False
                ready = (detail.get("ready") is True and
                         failed in (0, None) and attached_ok)
                self.ready_detail = detail
                self.ready = bool(ready)
                if not self.ready:
                    self.diag.append(
                        "trace daemon not ready: %s" % detail)
                    self.stop()
                return self.ready
            if self.proc is not None and self.proc.poll() is not None:
                self.diag.append(
                    "trace daemon exited before ready (rc=%s)"
                    % self.proc.returncode)
                self.ready = False
                self.stop()
                return False
            time.sleep(0.01)
        self.diag.append("trace daemon ready timeout")
        self.ready = False
        self.stop()
        return False

    def check_alive(self) -> Optional[str]:
        proc = self.proc
        if proc is None:
            return None
        try:
            rc = proc.poll()
        except Exception as exc:
            return "trace daemon poll failed: %s" % exc
        if rc is None:
            return None
        return "trace daemon exited during workload (rc=%s)" % rc

    def stop(self, timeout: float = 5.0) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            try:
                proc.terminate()
            except OSError as exc:
                self.diag.append("trace daemon terminate failed: %s" % exc)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError as exc:
                    self.diag.append("trace daemon kill failed: %s" % exc)
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    self.diag.append("trace daemon did not exit: %s" % exc)
                except OSError as exc:
                    self.diag.append("trace daemon wait failed: %s" % exc)
            except OSError as exc:
                self.diag.append("trace daemon wait failed: %s" % exc)
        finally:
            self.proc = None
            self._read_stats()

    def _read_stats(self) -> None:
        if self._stats_read or self.stats_path is None:
            return
        self._stats_read = True
        try:
            with open(self.stats_path, "r", encoding="utf-8") as handle:
                detail = json.load(handle)
        except FileNotFoundError:
            if self.ready:
                self.diag.append("%s trace stats missing" % self.dfs_type)
            return
        except Exception as exc:
            self.diag.append("trace stats invalid: %s" % exc)
            return
        if not isinstance(detail, dict):
            self.diag.append("trace stats is not an object")
            return
        self.stats = detail
        if detail.get("available", True) is False:
            message = "%s trace drop stats unavailable" % self.dfs_type
            error = detail.get("error")
            if error:
                message += ": %s" % error
            self.diag.append(message)
            return
        if self.dfs_type == "glusterfs":
            self._read_gfs_stats(detail)
            return
        if self.dfs_type == "orangefs":
            self._read_ofs_stats(detail)
            return
        try:
            drops = int(detail.get("nfs_drop_count", 0))
        except (TypeError, ValueError):
            drops = 0
        if drops > 0:
            self.diag.append(
                "nfs trace dropped %d events (ring full)" % drops)

    def _read_gfs_stats(self, detail: dict) -> None:
        try:
            dropped = int(detail.get("dropped", 0) or 0)
            missing = [int(detail.get(key, 0) or 0)
                       for key in ("missing_d", "missing_r", "missing_s")]
        except (TypeError, ValueError):
            self.diag.append("glusterfs trace stats invalid counters")
            return
        if dropped or any(missing):
            self.diag.append(
                "glusterfs trace loss: dropped=%d missing_d/r/s=%d/%d/%d"
                % (dropped, missing[0], missing[1], missing[2]))

    def _read_ofs_stats(self, detail: dict) -> None:
        try:
            dropped = int(detail.get("dropped", 0) or 0)
            bpf_drops = int(detail.get("bpf_drop_count", 0) or 0)
            missing_pid = int(detail.get("missing_pid", 0) or 0)
        except (TypeError, ValueError):
            self.diag.append("orangefs trace stats invalid counters")
            return
        if dropped or bpf_drops or missing_pid:
            self.diag.append(
                "orangefs trace loss: dropped=%d bpf_drop_count=%d missing_pid=%d"
                % (dropped, bpf_drops, missing_pid))
        if detail.get("lookup_split") is False:
            self.diag.append(
                "orangefs trace degraded: fuse_lib_lookup unavailable "
                "(LOOKUP/GETATTR not split)")
