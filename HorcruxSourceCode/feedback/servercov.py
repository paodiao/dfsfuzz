"""NFS server remote-KCOV collector client and daemon helpers."""

from __future__ import annotations

import hashlib
import json
import os
import select
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

PROTOCOL_VERSION = 1
EXPECTED_HANDLES = 100
MAX_RESPONSE_BYTES = 8192


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _unlink(path: str) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        return


def _valid_ready_detail(detail: Any) -> Tuple[bool, int]:
    if not isinstance(detail, dict):
        return False, 0
    try:
        enabled = int(detail.get("enabled_handles", 0))
    except (TypeError, ValueError):
        enabled = 0
    try:
        protocol = int(detail.get("protocol", 0))
    except (TypeError, ValueError):
        protocol = 0
    ready = (detail.get("ready") is True and
             enabled == EXPECTED_HANDLES and
             protocol == PROTOCOL_VERSION)
    return ready, enabled


def _fit_socket_path(path: str) -> str:
    if len(os.fsencode(path)) < 104:
        return path
    digest = hashlib.sha256(
        os.path.abspath(path).encode("utf-8", "replace")).hexdigest()[:16]
    return "/run/horcrux-nfs-cov-%s.sock" % digest


def _connect_unix(path: str, timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.001, float(timeout)))
    try:
        sock.connect(path)
    except Exception:
        sock.close()
        raise
    return sock


def _recv_response_line(sock: socket.socket, timeout: float) -> Dict[str, Any]:
    sock.settimeout(max(0.001, float(timeout)))
    data = bytearray()
    while b"\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("server cov connection closed")
        data.extend(chunk)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("server cov response too long")
    line = bytes(data).split(b"\n", 1)[0]
    try:
        detail = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("server cov invalid response: %s" % exc) from exc
    if not isinstance(detail, dict):
        raise ValueError("server cov response is not an object")
    return detail


def _request(sock: socket.socket, command: str,
             timeout: float) -> Dict[str, Any]:
    payload = (command + "\n").encode("utf-8")
    sock.settimeout(max(0.001, float(timeout)))
    sock.sendall(payload)
    return _recv_response_line(sock, timeout)


def _validate_response(detail: Dict[str, Any], command: str) -> None:
    if detail.get("ok") is not True:
        error = detail.get("error") or ("%s failed" % command)
        raise RuntimeError(str(error))
    try:
        protocol = int(detail.get("protocol", 0))
    except (TypeError, ValueError):
        protocol = 0
    if protocol != PROTOCOL_VERSION:
        raise RuntimeError(
            "server cov protocol mismatch (got %r, expected %d); rebuild "
            "native/cov/horcrux-cov-server"
            % (detail.get("protocol"), PROTOCOL_VERSION))


def _wait_ready_file(ready_path: str, proc: subprocess.Popen,
                     timeout: float) -> Tuple[bool, Dict[str, Any], str]:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        if os.path.exists(ready_path):
            try:
                detail = _read_json(ready_path)
            except Exception as exc:
                return False, {}, "server cov ready file invalid: %s" % exc
            if not isinstance(detail, dict):
                return False, {}, "server cov ready file is not an object"
            ready, enabled = _valid_ready_detail(detail)
            if not ready:
                error = detail.get("error")
                message = "server cov not ready: %s" % detail
                if error:
                    message += " (%s)" % error
                return False, detail, message
            return True, detail, ""
        if proc is not None and proc.poll() is not None:
            rc = proc.returncode
            if rc == 2:
                return (False, {},
                        "server cov daemon unsupported (rc=2); rebuild "
                        "native/cov/horcrux-cov-server")
            return (False, {},
                    "server cov exited before ready (rc=%s)" % rc)
        time.sleep(0.01)
    return False, {}, "server cov ready timeout"


def _stop_process(proc: Optional[subprocess.Popen], timeout: float, *,
                  wait_first: bool,
                  diag: Optional[List[str]] = None) -> bool:
    if proc is None:
        return True

    def _log(message: str) -> None:
        if diag is not None:
            diag.append(message)

    try:
        if proc.poll() is not None:
            return True
    except Exception as exc:
        _log("server cov poll failed: %s" % exc)
    if wait_first:
        try:
            proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            pass
        except Exception as exc:
            _log("server cov wait failed: %s" % exc)
    try:
        if proc.poll() is None:
            proc.terminate()
    except Exception as exc:
        _log("server cov terminate failed: %s" % exc)
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        pass
    except Exception as exc:
        _log("server cov wait failed: %s" % exc)
    try:
        proc.kill()
    except Exception as exc:
        _log("server cov kill failed: %s" % exc)
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired as exc:
        _log("server cov did not exit: %s" % exc)
    except Exception as exc:
        _log("server cov wait failed: %s" % exc)
    return False


class ServerCovDaemon:
    def __init__(
        self,
        binary: str = "",
        socket_path: str = "",
        *,
        owned: Optional[bool] = None,
        work_dir: str = "",
        log_path: str = "",
    ) -> None:
        self.binary = binary
        self.socket_path = socket_path
        if owned is None:
            owned = bool(binary) and not bool(socket_path)
        self.owned = bool(owned) and bool(binary)
        self.work_dir = work_dir
        self.log_path = log_path
        self.proc: Optional[subprocess.Popen] = None
        self.ready = True
        self.ready_detail: Dict[str, Any] = {}
        self.ready_timeout = 10.0
        self.diag: List[str] = []
        self._sock: Optional[socket.socket] = None
        self._owned_dir = ""
        self._owned_socket = ""
        self._owned_ready = ""
        self._owned_pid = ""
        self._owned_log = ""
        self._log_handle = None

    @property
    def configured(self) -> bool:
        return bool(self.binary or self.socket_path)

    def _owned_paths(self) -> Tuple[str, str, str, str]:
        if not self._owned_dir:
            base = None
            if self.work_dir:
                os.makedirs(self.work_dir, exist_ok=True)
                base = self.work_dir
            self._owned_dir = tempfile.mkdtemp(
                prefix="horcrux-server-cov-", dir=base)
            self._owned_socket = _fit_socket_path(
                os.path.join(self._owned_dir, "server_cov.sock"))
            self._owned_ready = os.path.join(
                self._owned_dir, "server_cov.ready")
            self._owned_pid = os.path.join(
                self._owned_dir, "server_cov.pid")
            self._owned_log = self.log_path or os.path.join(
                self._owned_dir, "server_cov.daemon.log")
            log_parent = os.path.dirname(self._owned_log)
            if log_parent:
                os.makedirs(log_parent, exist_ok=True)
        return (self._owned_socket, self._owned_ready,
                self._owned_pid, self._owned_log)

    def _close_socket(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _cleanup_owned_files(self) -> None:
        owned_dir = self._owned_dir
        if owned_dir:
            shutil.rmtree(owned_dir, ignore_errors=True)
        _unlink(self._owned_socket)
        _unlink(self._owned_ready)
        _unlink(self._owned_pid)
        self._owned_dir = ""
        self._owned_socket = ""
        self._owned_ready = ""
        self._owned_pid = ""
        self._owned_log = ""

    def _close_log(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _spawn_owned(self) -> bool:
        if not self.binary:
            self.diag.append("server cov binary is empty")
            return False
        try:
            sock, ready, pid, log = self._owned_paths()
        except Exception as exc:
            self.diag.append("server cov paths failed: %s" % exc)
            return False
        if os.path.exists(sock):
            if not stop_daemon_socket(
                    sock, timeout=min(self.ready_timeout, 5.0)):
                self.diag.append(
                    "server cov stale socket could not be stopped: %s" % sock)
                self._cleanup_owned_files()
                return False
        args = [
            self.binary, "--daemon", "--socket", sock,
            "--ready", ready, "--pid-file", pid,
        ]
        try:
            self._log_handle = open(log, "ab")
            kwargs = dict(
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._log_handle,
            )
            if os.name == "posix":
                kwargs["start_new_session"] = True
            self.proc = subprocess.Popen(args, **kwargs)
        except OSError as exc:
            self.diag.append("server cov start failed: %s" % exc)
            self.proc = None
            self._close_log()
            self._cleanup_owned_files()
            return False
        ok, detail, error = _wait_ready_file(
            ready, self.proc, self.ready_timeout)
        if not ok:
            self.diag.append(error)
            self.ready_detail = detail if isinstance(detail, dict) else {}
            self._terminate_owned()
            return False
        self.ready_detail = detail
        self.ready = True
        return True

    def _terminate_owned(self, timeout: float = 5.0) -> None:
        proc = self.proc
        if proc is not None:
            _stop_process(proc, timeout, wait_first=False, diag=self.diag)
        self.proc = None
        self._close_log()
        self._cleanup_owned_files()

    def _connect(self, path: str) -> bool:
        try:
            self._sock = _connect_unix(path, self.ready_timeout)
            return True
        except OSError as exc:
            self._sock = None
            self.diag.append(
                "server cov socket connect %s failed: %s" % (path, exc))
            return False

    def ensure_started(self) -> bool:
        if not self.configured:
            return True
        if not self.owned:
            if self._sock is not None:
                return True
            return self._connect(self.socket_path)
        # owned mode
        if self.proc is not None and self.proc.poll() is None:
            if self._sock is not None:
                return True
            return self._connect(self._owned_socket)
        if self.proc is not None or self._owned_socket:
            self._terminate_owned()
        if not self._spawn_owned():
            return False
        if not self._connect(self._owned_socket):
            self._terminate_owned()
            return False
        return True

    def start(self, round_dir: str) -> bool:
        self.ready = False
        if not self.configured:
            self.ready = True
            self.ready_detail = {}
            return True
        try:
            if not self.ensure_started():
                return False
            if self._sock is None:
                raise ConnectionError("server cov socket is not connected")
            detail = _request(self._sock, "RESET", self.ready_timeout)
            _validate_response(detail, "reset")
            try:
                enabled = int(detail.get("enabled_handles", 0))
            except (TypeError, ValueError):
                enabled = 0
            if enabled != EXPECTED_HANDLES:
                self.diag.append(
                    "server cov partial handles: %d" % enabled)
                self._close_socket()
                return False
            ready_detail = {
                "ready": True,
                "enabled_handles": enabled,
                "protocol": PROTOCOL_VERSION,
                "mode": "daemon",
            }
            self.ready_detail = ready_detail
            self.ready = True
            try:
                _atomic_write_json(
                    os.path.join(round_dir, "server_cov.ready"),
                    ready_detail)
            except OSError as exc:
                self.diag.append(
                    "server cov ready file write failed: %s" % exc)
                self.ready = False
                return False
            return True
        except Exception as exc:
            self.diag.append("server cov reset failed: %s" % exc)
            self._close_socket()
            self.ready = False
            return False

    def end_round(self, round_dir: str, round_id: int = 0,
                  collect: bool = True) -> bool:
        if not self.configured:
            return True
        command = "collect" if collect else "reset"
        try:
            if self._sock is None:
                raise ConnectionError("server cov socket is not connected")
            if collect:
                command = "collect"
                out_path = os.path.join(round_dir, "server.kcov.jsonl")
                detail = _request(
                    self._sock,
                    "COLLECT %d %s" % (int(round_id), out_path),
                    self.ready_timeout)
                _validate_response(detail, "collect")
                try:
                    handles = int(detail.get("handles", 0))
                except (TypeError, ValueError):
                    handles = 0
                if handles != EXPECTED_HANDLES:
                    raise RuntimeError(
                        "server cov collect reported %d handles" % handles)
                if (not os.path.isfile(out_path) or
                        os.path.getsize(out_path) <= 0):
                    raise RuntimeError(
                        "server cov collect output missing or empty: %s"
                        % out_path)
                return True
            detail = _request(self._sock, "RESET", self.ready_timeout)
            _validate_response(detail, "reset")
            return True
        except Exception as exc:
            self.diag.append("server cov %s failed: %s" % (command, exc))
            self._close_socket()
            return False

    def _socket_peer_closed(self) -> bool:
        sock = self._sock
        if sock is None:
            return True
        try:
            readable, _, _ = select.select([sock], [], [], 0)
            if not readable:
                return False
            data = sock.recv(1, socket.MSG_PEEK)
            return data == b""
        except (OSError, ValueError):
            return True

    def check_alive(self) -> Optional[str]:
        if not self.configured:
            return None
        if self.owned and self.proc is not None:
            try:
                rc = self.proc.poll()
            except Exception as exc:
                return "server cov poll failed: %s" % exc
            if rc is not None:
                return "server cov exited during workload (rc=%s)" % rc
        if self._sock is None:
            return "server cov socket is not connected"
        if self._socket_peer_closed():
            return "server cov connection closed during workload"
        return None

    def close(self, timeout: float = 5.0) -> None:
        if not self.configured:
            self.ready = False
            self.ready_detail = {}
            self._close_socket()
            return
        sock = self._sock
        stop_ok = False
        if self.owned and sock is not None:
            try:
                detail = _request(
                    sock, "STOP", min(self.ready_timeout, timeout))
                try:
                    _validate_response(detail, "stop")
                    stop_ok = True
                except Exception as exc:
                    self.diag.append("server cov stop response: %s" % exc)
            except Exception as exc:
                self.diag.append("server cov stop failed: %s" % exc)
        self._close_socket()
        if self.owned:
            proc = self.proc
            if proc is not None:
                _stop_process(
                    proc, timeout, wait_first=stop_ok, diag=self.diag)
                self.proc = None
            self._close_log()
            self._cleanup_owned_files()
        self.ready = False
        self.ready_detail = {}

    def stop(self, timeout: float = 5.0) -> None:
        self.close(timeout=timeout)


def stop_daemon_socket(socket_path: str, timeout: float = 5.0) -> bool:
    """Ask a running daemon to stop; clean up only a stale socket file."""
    if not socket_path or not os.path.exists(socket_path):
        return True
    try:
        sock = _connect_unix(socket_path, timeout)
    except FileNotFoundError:
        return True
    except ConnectionRefusedError:
        # No live listener: stale socket file is safe to remove.
        _unlink(socket_path)
        return True
    except OSError:
        # A timeout/EAGAIN may mean a live daemon with a busy backlog; do not
        # unlink its socket path.
        return False
    try:
        try:
            detail = _request(sock, "STOP", timeout)
            _validate_response(detail, "stop")
        except Exception:
            pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
    # After a STOP was delivered (or at least attempted on a live
    # connection), only the daemon may remove its socket.  The C daemon
    # unlinks the socket after all owner threads have disabled KCOV; removing
    # it here would let a new daemon race with still-registered handles.
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not os.path.exists(socket_path):
            return True
        time.sleep(0.05)
    return False


def launch_campaign_daemon(
    binary: str,
    socket_path: str,
    ready_path: str,
    pid_path: str = "",
    log_path: str = "",
    timeout: float = 10.0,
) -> Tuple[subprocess.Popen, Dict[str, Any]]:
    if not binary:
        raise RuntimeError("server cov binary is empty")
    if os.path.exists(socket_path):
        if not stop_daemon_socket(socket_path, timeout=min(timeout, 5.0)):
            raise RuntimeError(
                "cannot stop stale server cov daemon at %s" % socket_path)
    _unlink(ready_path)
    if pid_path:
        _unlink(pid_path)
    parent = os.path.dirname(socket_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    log = log_path or (socket_path + ".log")
    log_parent = os.path.dirname(log)
    if log_parent:
        os.makedirs(log_parent, exist_ok=True)
    args = [
        binary, "--daemon", "--socket", socket_path,
        "--ready", ready_path,
    ]
    if pid_path:
        args.extend(["--pid-file", pid_path])
    with open(log, "ab") as log_handle:
        kwargs = dict(
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_handle,
        )
        if os.name == "posix":
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(args, **kwargs)
        except OSError as exc:
            raise RuntimeError("server cov daemon start failed: %s" % exc) from exc
    ok, detail, error = _wait_ready_file(ready_path, proc, timeout)
    if not ok:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=min(timeout, 5.0))
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        raise RuntimeError(error)
    return proc, detail


def stop_campaign_daemon(
    proc: Optional[subprocess.Popen],
    socket_path: str,
    ready_path: str = "",
    pid_path: str = "",
    timeout: float = 5.0,
) -> bool:
    stopped = True
    if socket_path and os.path.exists(socket_path):
        stopped = stop_daemon_socket(socket_path, timeout=timeout)
    proc_ok = _stop_process(
        proc, timeout, wait_first=stopped, diag=None)
    if proc_ok:
        # If the daemon exited cleanly it removes its own socket; if a
        # stale path remains, report failure instead of pretending cleanup
        # succeeded.
        if socket_path and os.path.exists(socket_path):
            stopped = False
    else:
        stopped = False
    _unlink(ready_path)
    _unlink(pid_path)
    return stopped and proc_ok
