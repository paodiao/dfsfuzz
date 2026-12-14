"""NFS server remote-KCOV collector process."""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import List, Optional


class ServerCovDaemon:
    def __init__(self, binary: str = "") -> None:
        self.binary = binary
        self.proc: Optional[subprocess.Popen] = None
        self.ready = True
        self.ready_detail = {}
        self.ready_timeout = 10.0
        self.diag: List[str] = []

    def start(self, round_dir: str) -> bool:
        self.ready = True
        self.ready_detail = {}
        if not self.binary:
            return True
        out = os.path.join(round_dir, "server.kcov.jsonl")
        ready_path = os.path.join(round_dir, "server_cov.ready")
        try:
            if os.path.exists(ready_path):
                os.unlink(ready_path)
        except OSError as exc:
            self.diag.append("server cov ready cleanup failed: %s" % exc)
        try:
            self.proc = subprocess.Popen(
                [self.binary, "--out", out, "--ready", ready_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.diag.append("server cov start failed: %s" % exc)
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
                    self.diag.append("server cov ready file invalid: %s" % exc)
                    self.ready = False
                    self.stop()
                    return False
                if not isinstance(detail, dict):
                    self.diag.append(
                        "server cov ready file is not an object")
                    self.ready = False
                    self.stop()
                    return False
                try:
                    enabled = int(detail.get("enabled_handles", 0))
                except (TypeError, ValueError):
                    enabled = 0
                self.ready_detail = detail
                self.ready = bool(detail.get("ready") is True and enabled > 0)
                if not self.ready:
                    self.diag.append(
                        "server cov not ready: %s" % detail)
                    self.stop()
                elif enabled < 100:
                    self.diag.append(
                        "server cov partial handles: %d" % enabled)
                return self.ready
            if self.proc is not None and self.proc.poll() is not None:
                self.diag.append(
                    "server cov exited before ready (rc=%s)"
                    % self.proc.returncode)
                self.ready = False
                self.stop()
                return False
            time.sleep(0.01)
        self.diag.append("server cov ready timeout")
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
            return "server cov poll failed: %s" % exc
        if rc is None:
            return None
        return "server cov exited during workload (rc=%s)" % rc

    def stop(self, timeout: float = 5.0) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            try:
                proc.terminate()
            except OSError as exc:
                self.diag.append("server cov terminate failed: %s" % exc)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError as exc:
                    self.diag.append("server cov kill failed: %s" % exc)
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    self.diag.append("server cov did not exit: %s" % exc)
                except OSError as exc:
                    self.diag.append("server cov wait failed: %s" % exc)
            except OSError as exc:
                self.diag.append("server cov wait failed: %s" % exc)
        finally:
            self.proc = None
