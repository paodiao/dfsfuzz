#!/usr/bin/env python3
"""Generic host-side single-VM watchdog engine for Horcrux campaigns.

This module is DFS-agnostic.  It handles VM-level crash detection and
recovery orchestration:

* normal monitoring checks ONLY the configured QEMU process (image/cmdline
  and executable) and an SSH liveness probe;
* VM death triggers targeted SIGTERM/SIGKILL of the verified QEMU PID,
  restart through the configured launch template, SSH readiness wait, and
  one idempotent VM-internal recovery script call;
* it never inspects Horcrux campaign progress during normal monitoring.

A DFS backend supplies its campaign-specific configuration schema and a
``RecoveryInvocation(script_path, args)`` describing the guest recovery
script to push over SSH.  See the NFS reference entrypoint and
``docs/horcrux-vm-watchdog.md`` for the authoritative contract.
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

try:  # POSIX only; unit tests on non-POSIX hosts can mock this module.
    import fcntl
except ImportError:  # pragma: no cover - Windows test hosts
    fcntl = None  # type: ignore[assignment]


EXIT_OK = 0
EXIT_FATAL = 1
EXIT_CONFIG = 2
EXIT_RECOVERY = 3

BOOT_POLL_INTERVAL_SEC = 2.0
STOP_POLL_INTERVAL_SEC = 0.2
TERM_GRACE_SEC = 10.0
KILL_GRACE_SEC = 5.0
LAUNCH_CONFIRM_SEC = 1.0
LOG_TAIL_CHARS = 4000

SIGTERM = int(getattr(signal, "SIGTERM", 15))
SIGKILL = int(getattr(signal, "SIGKILL", 9))

SSH_SAFE_OPTIONS: Tuple[str, ...] = (
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "ConnectTimeout=5",
    "-o", "ServerAliveInterval=2",
    "-o", "ServerAliveCountMax=2",
)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class WatchdogError(RuntimeError):
    """Runtime error for watchdog operations."""


class ConfigError(WatchdogError):
    """Configuration or host environment error."""


class FatalIsolationError(WatchdogError):
    """Ambiguous/multiple matching QEMU processes: never signal any of them."""


class RecoveryExhausted(WatchdogError):
    """Recovery attempts for one VM death event were exhausted."""


class CommandTimeout(WatchdogError):
    """Host-side SSH command timeout with any captured output tail."""

    def __init__(self, message: str, *, stdout: str = "",
                 stderr: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


class StopRequested(Exception):
    """SIGINT/SIGTERM received; leave VM untouched and stop monitoring."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QemuConfig:
    workdir: str
    image: str
    pid_file: str
    lock_file: str
    serial_log_dir: str
    launch_argv: Tuple[str, ...]


@dataclass(frozen=True)
class SshConfig:
    host: str
    port: int
    user: str
    password: str
    options: Tuple[str, ...]


@dataclass(frozen=True)
class ProbeConfig:
    interval_sec: float
    timeout_sec: float
    failure_threshold: int
    boot_timeout_sec: float


@dataclass(frozen=True)
class RecoveryConfig:
    command_timeout_sec: float
    max_attempts: int
    retry_delay_sec: float


@dataclass(frozen=True)
class VmWatchdogConfig:
    name: str
    host_log_dir: str
    qemu: QemuConfig
    ssh: SshConfig
    probe: ProbeConfig
    recovery: RecoveryConfig


@dataclass(frozen=True)
class RecoveryInvocation:
    """DFS-specific guest recovery script and its positional arguments."""

    script_path: str
    args: Tuple[str, ...]


def require_object(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError("%s must be a JSON object" % field)
    return value


def require_exact_fields(obj: Mapping[str, Any], allowed: Sequence[str],
                          required: Sequence[str], context: str) -> None:
    unknown = sorted(set(obj) - set(allowed))
    if unknown:
        raise ConfigError("%s has unknown field(s): %s" %
                          (context, ", ".join(unknown)))
    missing = sorted(set(required) - set(obj))
    if missing:
        raise ConfigError("%s is missing required field(s): %s" %
                          (context, ", ".join(missing)))


def plain_string(value: Any, field: str, *, allow_empty: bool = False,
                  one_line: bool = True) -> str:
    if not isinstance(value, str):
        raise ConfigError("%s must be a string" % field)
    if "\x00" in value:
        raise ConfigError("%s must not contain NUL" % field)
    if one_line and ("\n" in value or "\r" in value):
        raise ConfigError("%s must be a single line" % field)
    if not allow_empty and not value:
        raise ConfigError("%s must not be empty" % field)
    return value


def abs_path(value: Any, field: str) -> str:
    text = plain_string(value, field)
    if not posixpath.isabs(text):
        raise ConfigError("%s must be an absolute path: %s" % (field, text))
    if text.startswith("//") or text != posixpath.normpath(text):
        raise ConfigError(
            "%s must be a normalized absolute path without '.'/'..' or "
            "trailing slashes: %s" % (field, text))
    return text


def number(value: Any, field: str, *, minimum: Optional[float] = None,
            strictly_positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s must be a number" % field)
    try:
        parsed = float(value)
    except (OverflowError, ValueError) as exc:
        raise ConfigError("%s must be finite" % field) from exc
    if not math.isfinite(parsed):
        raise ConfigError("%s must be finite" % field)
    if strictly_positive and parsed <= 0:
        raise ConfigError("%s must be > 0" % field)
    if minimum is not None and parsed < minimum:
        raise ConfigError("%s must be >= %s" % (field, minimum))
    return parsed


def integer(value: Any, field: str, *, minimum: Optional[int] = None,
             maximum: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer" % field)
    if minimum is not None and value < minimum:
        raise ConfigError("%s must be >= %d" % (field, minimum))
    if maximum is not None and value > maximum:
        raise ConfigError("%s must be <= %d" % (field, maximum))
    return value


def three_distinct_strings(value: Any, field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise ConfigError("%s must be an array of exactly 3 strings" % field)
    items = tuple(plain_string(item, "%s[%d]" % (field, index))
                  for index, item in enumerate(value))
    if len(set(items)) != 3:
        raise ConfigError("%s values must be distinct" % field)
    return items  # type: ignore[return-value]


def path_within(parent: str, child: str) -> bool:
    parent_norm = posixpath.normpath(parent).rstrip("/")
    child_norm = posixpath.normpath(child).rstrip("/")
    return child_norm == parent_norm or child_norm.startswith(parent_norm + "/")


def _parse_launch_argv(value: Any) -> Tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError("qemu.launch_argv must be a non-empty array of strings")
    tokens: List[str] = []
    for index, token in enumerate(value):
        if not isinstance(token, str) or not token:
            raise ConfigError("qemu.launch_argv[%d] must be a non-empty string" %
                              index)
        if "\x00" in token:
            raise ConfigError("qemu.launch_argv[%d] must not contain NUL" % index)
        tokens.append(token)
    argv = tuple(tokens)
    if posixpath.basename(argv[0]) == "sudo":
        raise ConfigError("qemu.launch_argv must not invoke sudo")

    image_occurrences = sum(token.count("{image}") for token in argv)
    serial_occurrences = sum(token.count("{serial_log}") for token in argv)
    exact_image_tokens = sum(1 for token in argv if token == "{image}")
    if image_occurrences != 1 or exact_image_tokens != 1:
        raise ConfigError(
            "qemu.launch_argv must contain exactly one standalone {image} token")
    if serial_occurrences != 1:
        raise ConfigError("qemu.launch_argv must contain {serial_log} exactly once")

    serial_indices = [index for index, token in enumerate(argv)
                      if token == "-serial" or token.startswith("-serial=")]
    if len(serial_indices) != 1:
        raise ConfigError(
            "qemu.launch_argv must have exactly one -serial argument")
    serial_index = serial_indices[0]
    if argv[serial_index] != "-serial" or \
            serial_index + 1 >= len(argv) or \
            argv[serial_index + 1] != "file:{serial_log}":
        raise ConfigError(
            "qemu.launch_argv must use '-serial file:{serial_log}' for serial output")

    for index, token in enumerate(argv):
        if token == "-snapshot" or token.startswith("-snapshot="):
            raise ConfigError("qemu.launch_argv must not use -snapshot")
        if token == "stdio" and index > 0 and argv[index - 1] == "-serial":
            raise ConfigError("qemu.launch_argv must not use '-serial stdio'")
        if token.startswith("file:stdio") or token.startswith("-serial=stdio"):
            raise ConfigError("qemu.launch_argv must not use serial stdio")
        if token == "-chardev" and index + 1 < len(argv) and \
                argv[index + 1].split(",", 1)[0].strip() == "stdio":
            raise ConfigError("qemu.launch_argv must not use a stdio chardev")
        if token.startswith("-chardev=") and \
                token.split("=", 1)[1].split(",", 1)[0].strip() == "stdio":
            raise ConfigError("qemu.launch_argv must not use a stdio chardev")
    return argv


CORE_CONFIG_FIELDS = (
    "name",
    "host_log_dir",
    "qemu",
    "ssh",
    "probe",
    "recovery",
)


def parse_common_config(
    payload: Any,
    *,
    required_extra_fields: Sequence[str] = (),
    optional_extra_fields: Sequence[str] = (),
) -> Tuple[VmWatchdogConfig, Dict[str, Any]]:
    """Validate and return the DFS-agnostic configuration sections.

    DFS entrypoints pass their extra top-level section names (for example
    ``required_extra_fields=("campaign",)``) and parse the returned raw
    extra payloads with their own backend validators.
    """

    obj = require_object(payload, "config")
    extra_required = tuple(required_extra_fields)
    extra_optional = tuple(optional_extra_fields)
    core_fields = set(CORE_CONFIG_FIELDS)
    if (set(extra_required) | set(extra_optional)) & core_fields:
        raise ConfigError("extra config fields must not conflict with core fields")
    if set(extra_required) & set(extra_optional):
        raise ConfigError("extra config fields must not overlap")
    extra_allowed = extra_required + extra_optional
    require_exact_fields(
        obj,
        list(CORE_CONFIG_FIELDS) + list(extra_allowed),
        list(CORE_CONFIG_FIELDS) + list(extra_required),
        "config",
    )
    name = plain_string(obj["name"], "name")
    if not NAME_RE.match(name):
        raise ConfigError(
            "name must match ^[A-Za-z0-9][A-Za-z0-9._-]*$: %r" % name)
    host_log_dir = abs_path(obj["host_log_dir"], "host_log_dir")

    qobj = require_object(obj["qemu"], "qemu")
    require_exact_fields(
        qobj,
        ["workdir", "image", "pid_file", "lock_file", "serial_log_dir", "launch_argv"],
        ["workdir", "image", "pid_file", "lock_file", "serial_log_dir", "launch_argv"],
        "qemu",
    )
    qemu = QemuConfig(
        workdir=abs_path(qobj["workdir"], "qemu.workdir"),
        image=abs_path(qobj["image"], "qemu.image"),
        pid_file=abs_path(qobj["pid_file"], "qemu.pid_file"),
        lock_file=abs_path(qobj["lock_file"], "qemu.lock_file"),
        serial_log_dir=abs_path(qobj["serial_log_dir"], "qemu.serial_log_dir"),
        launch_argv=_parse_launch_argv(qobj["launch_argv"]),
    )
    if qemu.pid_file == qemu.lock_file:
        raise ConfigError("qemu.pid_file and qemu.lock_file must be distinct paths")

    sobj = require_object(obj["ssh"], "ssh")
    require_exact_fields(
        sobj,
        ["host", "port", "user", "password", "options"],
        ["host", "port", "user"],
        "ssh",
    )
    ssh_host = plain_string(sobj["host"], "ssh.host")
    if re.search(r"\s", ssh_host):
        raise ConfigError("ssh.host must not contain whitespace")
    ssh_port = integer(sobj["port"], "ssh.port", minimum=1, maximum=65535)
    ssh_user = plain_string(sobj["user"], "ssh.user")
    if ssh_user != "root":
        raise ConfigError("ssh.user must be 'root'")
    raw_password = sobj.get("password", "")
    if raw_password is None:
        raw_password = ""
    if not isinstance(raw_password, str):
        raise ConfigError("ssh.password must be a string")
    if "\x00" in raw_password:
        raise ConfigError("ssh.password must not contain NUL")
    raw_options = sobj.get("options", [])
    if not isinstance(raw_options, list) or not all(
            isinstance(item, str) for item in raw_options):
        raise ConfigError("ssh.options must be an array of strings")
    options: List[str] = []
    for index, item in enumerate(raw_options):
        if not item or "\x00" in item or "\n" in item or "\r" in item:
            raise ConfigError(
                "ssh.options[%d] must be a non-empty single-line string" % index)
        options.append(item)
    ssh = SshConfig(host=ssh_host, port=ssh_port, user=ssh_user,
                    password=raw_password, options=tuple(options))

    pobj = require_object(obj["probe"], "probe")
    require_exact_fields(
        pobj,
        ["interval_sec", "timeout_sec", "failure_threshold", "boot_timeout_sec"],
        ["interval_sec", "timeout_sec", "failure_threshold", "boot_timeout_sec"],
        "probe",
    )
    probe = ProbeConfig(
        interval_sec=number(pobj["interval_sec"], "probe.interval_sec",
                            strictly_positive=True),
        timeout_sec=number(pobj["timeout_sec"], "probe.timeout_sec",
                           strictly_positive=True),
        failure_threshold=integer(pobj["failure_threshold"],
                                  "probe.failure_threshold", minimum=1),
        boot_timeout_sec=number(pobj["boot_timeout_sec"],
                                "probe.boot_timeout_sec",
                                strictly_positive=True),
    )

    robj = require_object(obj["recovery"], "recovery")
    require_exact_fields(
        robj,
        ["command_timeout_sec", "max_attempts", "retry_delay_sec"],
        ["command_timeout_sec", "max_attempts", "retry_delay_sec"],
        "recovery",
    )
    recovery = RecoveryConfig(
        command_timeout_sec=number(robj["command_timeout_sec"],
                                   "recovery.command_timeout_sec",
                                   strictly_positive=True),
        max_attempts=integer(robj["max_attempts"], "recovery.max_attempts",
                             minimum=1),
        retry_delay_sec=number(robj["retry_delay_sec"],
                               "recovery.retry_delay_sec", minimum=0.0),
    )

    extras = {field: obj[field] for field in extra_allowed if field in obj}
    config = VmWatchdogConfig(
        name=name,
        host_log_dir=host_log_dir,
        qemu=qemu,
        ssh=ssh,
        probe=probe,
        recovery=recovery,
    )
    return config, extras


def read_config_payload(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConfigError("cannot read config %s: %s" % (path, exc)) from exc


def resolve_qemu_executable(token: str, *,
                            workdir: Optional[str] = None) -> str:
    if os.path.isabs(token):
        candidate = token
    elif os.path.dirname(token) or "/" in token or "\\" in token:
        base = workdir if workdir is not None else os.getcwd()
        candidate = os.path.join(base, token)
    else:
        candidate = shutil.which(token) or ""
    if not candidate:
        raise ConfigError("cannot resolve QEMU executable: %s" % token)
    if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
        raise ConfigError("QEMU executable is not an executable file: %s" % token)
    return os.path.realpath(candidate)


# ---------------------------------------------------------------------------
# Logging, atomic files, locking
# ---------------------------------------------------------------------------


class EventLog:
    """Append-only event log with timestamped lines; never logs passwords."""

    def __init__(self, path: str, *, stream: Any = sys.stderr) -> None:
        self.path = path
        self.stream = stream

    def __call__(self, message: str) -> None:
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        line = "[%s] %s\n" % (stamp, message)
        parent = os.path.dirname(self.path) or "."
        try:
            os.makedirs(parent, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        except OSError:
            pass
        if self.stream is not None:
            try:
                self.stream.write(line)
                self.stream.flush()
            except (OSError, ValueError, AttributeError):
                pass


def atomic_write_text(path: str, text: str) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, payload: Mapping[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, sort_keys=True, indent=2) + "\n")


class FileLock:
    """Per-VM exclusive non-blocking flock held for the process lifetime."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.handle: Any = None

    def acquire(self) -> None:
        if fcntl is None:
            raise WatchdogError("POSIX fcntl.flock is unavailable")
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise WatchdogError("lock is busy or cannot be acquired: %s: %s" %
                                (self.path, exc)) from exc
        try:
            handle.seek(0)
            handle.truncate()
            handle.write("%d\n" % os.getpid())
            handle.flush()
        except OSError:
            pass
        self.handle = handle

    def release(self) -> None:
        if self.handle is not None:
            try:
                self.handle.close()
            except OSError:
                pass
            self.handle = None

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Environment preflight
# ---------------------------------------------------------------------------


def validate_recovery_invocation(invocation: RecoveryInvocation) -> None:
    if not isinstance(invocation, RecoveryInvocation):
        raise ConfigError("invalid recovery invocation")
    path = invocation.script_path
    if not isinstance(path, str) or not path:
        raise ConfigError("guest recovery script path must be a non-empty string")
    if "\x00" in path:
        raise ConfigError("guest recovery script path must not contain NUL")
    if not os.path.isabs(path):
        raise ConfigError(
            "guest recovery script path must be absolute: %s" % path)
    if not os.path.isfile(path):
        raise ConfigError("guest recovery script not found: %s" % path)
    if not os.access(path, os.R_OK):
        raise ConfigError("guest recovery script is not readable: %s" % path)
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise ConfigError("cannot stat guest recovery script %s: %s" %
                          (path, exc)) from exc
    if size <= 0:
        raise ConfigError("guest recovery script is empty: %s" % path)
    if not all(isinstance(arg, str) for arg in invocation.args):
        raise ConfigError("guest recovery arguments must be strings")


def validate_environment(config: VmWatchdogConfig, *, require_root: bool = True,
                         require_posix: bool = True) -> None:
    if require_posix and os.name != "posix":
        raise ConfigError("watchdog requires a Linux/POSIX host")
    if require_root:
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None or geteuid() != 0:
            raise ConfigError("watchdog must run as root")
    if fcntl is None:
        raise ConfigError("POSIX fcntl.flock is unavailable")
    if shutil.which("ssh") is None:
        raise ConfigError("ssh command not found in PATH")
    if config.ssh.password and shutil.which("sshpass") is None:
        raise ConfigError("sshpass not found in PATH but ssh.password is set")

    resolve_qemu_executable(config.qemu.launch_argv[0],
                            workdir=config.qemu.workdir)
    if not os.path.isdir(config.qemu.workdir):
        raise ConfigError("qemu.workdir does not exist: %s" % config.qemu.workdir)
    if not os.path.isfile(config.qemu.image):
        raise ConfigError("qemu.image does not exist: %s" % config.qemu.image)
    argv = config.qemu.launch_argv
    if "-kernel" in argv:
        index = argv.index("-kernel")
        if index + 1 >= len(argv):
            raise ConfigError("qemu.launch_argv has -kernel without a value")
        kernel = argv[index + 1]
        kernel_path = kernel if posixpath.isabs(kernel) else \
            posixpath.join(config.qemu.workdir, kernel)
        if not os.path.isfile(kernel_path):
            raise ConfigError("QEMU kernel not found: %s" % kernel_path)

    for directory in (config.host_log_dir, config.qemu.serial_log_dir):
        os.makedirs(directory, exist_ok=True)
        if not os.access(directory, os.W_OK):
            raise ConfigError("directory is not writable: %s" % directory)
    for path in (config.qemu.pid_file, config.qemu.lock_file):
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        if not os.access(parent, os.W_OK):
            raise ConfigError("parent directory is not writable: %s" % parent)


# ---------------------------------------------------------------------------
# /proc process discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcRecord:
    pid: int
    argv: Tuple[str, ...]
    exe: str
    state: str


def parse_stat_state(stat_text: str) -> str:
    close = stat_text.rfind(")")
    if close < 0:
        return ""
    rest = stat_text[close + 1:].strip().split()
    return rest[0] if rest else ""


class ProcScanner:
    def __init__(self, proc_root: str = "/proc") -> None:
        self.proc_root = proc_root

    def list_pids(self) -> List[int]:
        try:
            names = os.listdir(self.proc_root)
        except OSError:
            return []
        pids: List[int] = []
        for name in names:
            if name.isdigit():
                pids.append(int(name))
        pids.sort()
        return pids

    def read_record(self, pid: int) -> Optional[ProcRecord]:
        base = os.path.join(self.proc_root, str(pid))
        try:
            with open(os.path.join(base, "cmdline"), "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        if not raw:
            return None
        argv = tuple(part.decode("utf-8", "surrogateescape")
                     for part in raw.split(b"\x00") if part)
        if not argv:
            return None
        try:
            exe = os.readlink(os.path.join(base, "exe"))
        except OSError:
            exe = ""
        try:
            with open(os.path.join(base, "stat"), "r", encoding="utf-8",
                      errors="replace") as handle:
                state = parse_stat_state(handle.read())
        except OSError:
            state = ""
        return ProcRecord(pid=pid, argv=argv, exe=exe, state=state)


def discover_qemu_pids(config: VmWatchdogConfig, scanner: ProcScanner,
                       qemu_exe: str) -> List[int]:
    expected_exe = os.path.realpath(qemu_exe)
    matches: List[int] = []
    for pid in scanner.list_pids():
        record = scanner.read_record(pid)
        if record is None:
            continue
        if record.state in ("Z", "X", "x"):
            continue
        if config.qemu.image not in record.argv:
            continue
        if not record.exe:
            continue
        if os.path.realpath(record.exe) != expected_exe:
            continue
        matches.append(pid)
    return sorted(matches)


# ---------------------------------------------------------------------------
# QEMU launch and boot state
# ---------------------------------------------------------------------------


@dataclass
class LaunchResult:
    pid: int
    proc: Any
    serial_log: str
    qemu_log: str
    argv: Tuple[str, ...]
    started_at: float


def replace_launch_placeholders(argv: Sequence[str], image: str,
                                serial_log: str) -> Tuple[str, ...]:
    return tuple(token.replace("{image}", image).replace("{serial_log}", serial_log)
                 for token in argv)


def allocate_boot_log_paths(config: VmWatchdogConfig,
                            now: Optional[float] = None) -> Tuple[str, str]:
    stamp = time.strftime("%Y%m%d-%H%M%S",
                          time.localtime(time.time() if now is None else now))
    suffix = ""
    serial_dir = config.qemu.serial_log_dir
    host_dir = config.host_log_dir
    candidate_serial = os.path.join(serial_dir, "serial-%s.log" % stamp)
    candidate_qemu = os.path.join(host_dir, "qemu-%s.log" % stamp)
    index = 0
    while os.path.exists(candidate_serial) or os.path.exists(candidate_qemu):
        index += 1
        suffix = "-%d" % index
        candidate_serial = os.path.join(serial_dir, "serial-%s%s.log" %
                                        (stamp, suffix))
        candidate_qemu = os.path.join(host_dir, "qemu-%s%s.log" %
                                      (stamp, suffix))
    return candidate_serial, candidate_qemu


def tail_text_from_file(path: str, max_chars: int = LOG_TAIL_CHARS) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_chars))
            data = handle.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return ""


def format_command(argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(token) for token in argv)


def spawn_qemu(config: VmWatchdogConfig, log: Callable[[str], None]) -> LaunchResult:
    serial_log, qemu_log = allocate_boot_log_paths(config)
    argv = replace_launch_placeholders(config.qemu.launch_argv,
                                       config.qemu.image, serial_log)
    for directory in (config.host_log_dir, config.qemu.serial_log_dir):
        os.makedirs(directory, exist_ok=True)
    for path in (config.qemu.pid_file, config.qemu.lock_file):
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)

    log("qemu launch: %s" % format_command(argv))
    log("qemu cwd=%s serial_log=%s qemu_log=%s" %
        (config.qemu.workdir, serial_log, qemu_log))
    try:
        with open(qemu_log, "xb") as output:
            proc = subprocess.Popen(
                list(argv),
                cwd=config.qemu.workdir,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        raise WatchdogError("cannot launch QEMU: %s" % exc) from exc
    return LaunchResult(pid=proc.pid, proc=proc, serial_log=serial_log,
                        qemu_log=qemu_log, argv=argv, started_at=time.time())


def record_current_boot(config: VmWatchdogConfig, result: LaunchResult) -> None:
    write_pid_file(config, result.pid)
    atomic_write_json(os.path.join(config.host_log_dir, "current-boot.json"), {
        "qemu_pid": int(result.pid),
        "started_at": float(result.started_at),
        "serial_log": result.serial_log,
        "qemu_log": result.qemu_log,
    })


def write_pid_file(config: VmWatchdogConfig, pid: int) -> None:
    atomic_write_text(config.qemu.pid_file, "%d\n" % int(pid))


def read_current_boot(config: VmWatchdogConfig) -> Optional[Dict[str, Any]]:
    path = os.path.join(config.host_log_dir, "current-boot.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    pid = payload.get("qemu_pid")
    serial_log = payload.get("serial_log")
    qemu_log = payload.get("qemu_log")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if not isinstance(serial_log, str) or not isinstance(qemu_log, str):
        return None
    return payload


# ---------------------------------------------------------------------------
# SSH client and probe
# ---------------------------------------------------------------------------


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def parse_uptime(text: str) -> Optional[float]:
    parts = text.strip().split()
    if not parts:
        return None
    try:
        value = float(parts[0])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _decode_output(data: Any) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    if isinstance(data, str):
        return data
    return ""


def _kill_process_group(proc: Any) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (AttributeError, OSError):
            pass


def _one_line_tail(text: str, max_chars: int = 300) -> str:
    cleaned = " | ".join(part.strip() for part in text.strip().splitlines()
                         if part.strip())
    if len(cleaned) > max_chars:
        cleaned = cleaned[-max_chars:]
    return cleaned


class SshClient:
    """Runs SSH probes/recovery commands with bounded subprocess timeouts."""

    def __init__(self, config: VmWatchdogConfig,
                 log: Optional[Callable[[str], None]] = None,
                 popen: Optional[Callable[..., Any]] = None) -> None:
        self.config = config
        self.log = log or (lambda _message: None)
        self.popen = popen if popen is not None else subprocess.Popen

    def base_argv(self) -> List[str]:
        argv: List[str] = []
        if self.config.ssh.password:
            argv.extend(["sshpass", "-e"])
        argv.extend(["ssh", "-p", str(self.config.ssh.port)])
        argv.extend(SSH_SAFE_OPTIONS)
        if not self.config.ssh.password:
            argv.extend(["-o", "BatchMode=yes"])
        argv.extend(self.config.ssh.options)
        argv.append("%s@%s" % (self.config.ssh.user, self.config.ssh.host))
        return argv

    def run(self, argv: Sequence[str], timeout: float,
            stdin_data: Optional[bytes] = None) -> CommandResult:
        env = os.environ.copy()
        if self.config.ssh.password:
            env["SSHPASS"] = self.config.ssh.password
        else:
            env.pop("SSHPASS", None)
        try:
            proc = self.popen(
                list(argv),
                stdin=subprocess.PIPE if stdin_data is not None
                else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise WatchdogError("cannot start ssh command: %s" % exc) from exc
        try:
            if stdin_data is not None:
                stdout, stderr = proc.communicate(input=stdin_data, timeout=timeout)
            else:
                stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_group(proc)
            partial_stdout = _decode_output(getattr(exc, "output", b""))
            partial_stderr = _decode_output(getattr(exc, "stderr", b""))
            try:
                final_out, final_err = proc.communicate(timeout=5.0)
                captured_out = _decode_output(final_out) or partial_stdout
                captured_err = _decode_output(final_err) or partial_stderr
            except Exception:
                captured_out = partial_stdout
                captured_err = partial_stderr
            raise CommandTimeout(
                "ssh command timed out after %gs" % float(timeout),
                stdout=captured_out, stderr=captured_err) from exc
        except BaseException:
            _kill_process_group(proc)
            try:
                proc.communicate(timeout=5.0)
            except Exception:
                pass
            raise
        return CommandResult(returncode=int(proc.returncode),
                             stdout=_decode_output(stdout),
                             stderr=_decode_output(stderr))

    def probe(self, timeout: float) -> Tuple[bool, str]:
        argv = self.base_argv() + ["cat /proc/uptime"]
        try:
            result = self.run(argv, timeout)
        except CommandTimeout:
            return False, "ssh probe timeout after %gs" % timeout
        except (WatchdogError, OSError) as exc:
            return False, _one_line_tail(str(exc))
        if result.returncode != 0:
            detail = _one_line_tail(result.stderr or result.stdout)
            return False, "ssh rc=%d%s" % (
                result.returncode, (": " + detail) if detail else "")
        uptime = parse_uptime(result.stdout)
        if uptime is None:
            return False, "invalid /proc/uptime output: %s" % \
                _one_line_tail(result.stdout)
        return True, "uptime=%gs" % uptime

    def run_recovery(self, args: Sequence[str], script_bytes: bytes,
                     timeout: float) -> CommandResult:
        quoted = " ".join(shlex.quote(str(arg)) for arg in args)
        remote_command = "bash -s -- " + quoted
        argv = self.base_argv() + [remote_command]
        return self.run(argv, timeout, stdin_data=script_bytes)


# ---------------------------------------------------------------------------
# Watchdog core
# ---------------------------------------------------------------------------


class Watchdog:
    def __init__(
        self,
        config: VmWatchdogConfig,
        *,
        log: Callable[[str], None],
        recovery_invocation: Optional[RecoveryInvocation] = None,
        proc_scanner: Optional[ProcScanner] = None,
        ssh: Optional[SshClient] = None,
        qemu_exe: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        confirm_seconds: float = LAUNCH_CONFIRM_SEC,
    ) -> None:
        self.config = config
        self.log = log
        self.recovery_invocation = recovery_invocation
        self.proc_scanner = proc_scanner or ProcScanner()
        self.qemu_exe = qemu_exe
        self.ssh = ssh or SshClient(config, log)
        self.sleep = sleep
        self.clock = clock
        self.wall_clock = wall_clock
        self.confirm_seconds = confirm_seconds
        self.current_pid: Optional[int] = None
        self.current_serial_log = "unknown"
        self.current_qemu_log = "unknown"
        self.qemu_proc: Any = None
        self.qemu_started_at: Optional[float] = None

    # -- process discovery / verification ---------------------------------

    def expected_qemu_exe(self) -> str:
        if self.qemu_exe is None:
            self.qemu_exe = resolve_qemu_executable(
                self.config.qemu.launch_argv[0],
                workdir=self.config.qemu.workdir)
        return self.qemu_exe

    def discover_qemu_pids(self) -> List[int]:
        if self.qemu_proc is not None:
            try:
                if self.qemu_proc.poll() is not None:
                    self.qemu_proc = None
            except Exception:
                pass
        return discover_qemu_pids(self.config, self.proc_scanner,
                                  self.expected_qemu_exe())

    def _reap_child_if_needed(self, pid: int) -> None:
        proc = self.qemu_proc
        if proc is not None and getattr(proc, "pid", None) == pid:
            try:
                proc.poll()
            except Exception:
                pass

    def pid_matches(self, pid: int) -> bool:
        self._reap_child_if_needed(pid)
        record = self.proc_scanner.read_record(pid)
        if record is None:
            return False
        if record.state in ("Z", "X", "x"):
            return False
        if record.pid != pid:
            return False
        if self.config.qemu.image not in record.argv:
            return False
        if not record.exe:
            return False
        return os.path.realpath(record.exe) == \
            os.path.realpath(self.expected_qemu_exe())

    # -- ssh / sleep wrappers ---------------------------------------------

    def probe_ssh(self, timeout: Optional[float] = None) -> Tuple[bool, str]:
        value = self.config.probe.timeout_sec if timeout is None else timeout
        try:
            return self.ssh.probe(max(0.1, float(value)))
        except Exception as exc:  # defensive: probe failure never crashes loop
            return False, _one_line_tail("probe exception: %s" % exc)

    # -- attach existing VM ------------------------------------------------

    def _refresh_boot_paths(self, pid: int) -> bool:
        payload = read_current_boot(self.config)
        if payload is not None and payload.get("qemu_pid") == pid:
            self.current_serial_log = str(payload["serial_log"])
            self.current_qemu_log = str(payload["qemu_log"])
            return True
        self.current_serial_log = "unknown"
        self.current_qemu_log = "unknown"
        return False

    def attach_existing(self) -> int:
        pids = self.discover_qemu_pids()
        if len(pids) > 1:
            raise FatalIsolationError(
                "multiple QEMU processes match %s: %s" %
                (self.config.qemu.image, ", ".join(str(p) for p in pids)))
        if not pids:
            raise WatchdogError(
                "no running QEMU process matches %s; start the VM with "
                "--launch-vm-only (or manually) before normal takeover" %
                self.config.qemu.image)
        pid = pids[0]
        self.current_pid = pid
        if self._refresh_boot_paths(pid):
            self.log("attached pid=%d serial_log=%s qemu_log=%s" %
                     (pid, self.current_serial_log, self.current_qemu_log))
        else:
            self.log("attached pid=%d current-boot.json missing/mismatched; "
                     "serial_log=unknown qemu_log=unknown" % pid)
        return pid

    # -- stop / launch / boot wait ----------------------------------------

    def _kill_pid(self, pid: int, sig: int) -> None:
        os.kill(pid, sig)

    def _wait_pid_gone(self, pid: int, timeout: float) -> bool:
        deadline = self.clock() + float(timeout)
        while True:
            if not self.pid_matches(pid):
                return True
            remaining = deadline - self.clock()
            if remaining <= 0:
                return False
            self.sleep(min(STOP_POLL_INTERVAL_SEC, remaining))

    def _rescan_verified_target(self, pid: int, phase: str) -> bool:
        pids = self.discover_qemu_pids()
        if len(pids) > 1:
            raise FatalIsolationError(
                "multiple QEMU processes match %s during %s: %s" %
                (self.config.qemu.image, phase,
                 ", ".join(str(p) for p in pids)))
        if pid not in pids:
            self.log("stop pid=%d: already absent during %s" % (pid, phase))
            return False
        return True

    def stop_verified_pid(self, pid: int) -> bool:
        self.log("stop pid=%d: serial_log=%s qemu_log=%s" %
                 (pid, self.current_serial_log, self.current_qemu_log))
        if not self._rescan_verified_target(pid, "pre-SIGTERM"):
            return True
        self.log("stop pid=%d: sending SIGTERM (term grace %gs)" %
                 (pid, TERM_GRACE_SEC))
        try:
            self._kill_pid(pid, SIGTERM)
        except ProcessLookupError:
            return True
        except OSError as exc:
            self.log("stop pid=%d: SIGTERM failed: %s" % (pid, exc))
            return False
        if self._wait_pid_gone(pid, TERM_GRACE_SEC):
            self.log("stop pid=%d: exited after SIGTERM" % pid)
            return True

        if not self._rescan_verified_target(pid, "pre-SIGKILL"):
            return True
        self.log("stop pid=%d: SIGTERM grace elapsed, sending SIGKILL" % pid)
        try:
            self._kill_pid(pid, SIGKILL)
        except ProcessLookupError:
            return True
        except OSError as exc:
            self.log("stop pid=%d: SIGKILL failed: %s" % (pid, exc))
            return False
        if self._wait_pid_gone(pid, KILL_GRACE_SEC):
            self.log("stop pid=%d: exited after SIGKILL" % pid)
            return True
        self.log("stop pid=%d: failed to confirm exit after SIGKILL" % pid)
        return False

    def _log_qemu_tail(self, path: str) -> None:
        tail = tail_text_from_file(path)
        if tail.strip():
            self.log("qemu log tail (%s): %s" %
                     (path, _one_line_tail(tail, 1500)))

    def launch_new_qemu(self) -> bool:
        pids = self.discover_qemu_pids()
        if len(pids) > 1:
            raise FatalIsolationError(
                "multiple QEMU processes match %s before launch: %s" %
                (self.config.qemu.image, ", ".join(str(p) for p in pids)))
        if pids:
            self.log("QEMU launch refused: existing matching pid(s): %s" %
                     ", ".join(str(p) for p in pids))
            return False
        try:
            result = spawn_qemu(self.config, self.log)
        except (WatchdogError, OSError) as exc:
            self.log("QEMU launch failed: %s" % exc)
            return False
        self.qemu_proc = result.proc
        self.current_pid = result.pid
        self.current_serial_log = result.serial_log
        self.current_qemu_log = result.qemu_log
        self.qemu_started_at = result.started_at
        try:
            record_current_boot(self.config, result)
        except OSError as exc:
            self.log("warning: cannot write pid/current-boot state: %s" % exc)
        self.log("qemu launched pid=%d serial_log=%s qemu_log=%s" %
                 (result.pid, result.serial_log, result.qemu_log))
        return True

    def wait_ssh_ready(self, pid: int, timeout: float) -> bool:
        deadline = self.clock() + float(timeout)
        while True:
            self._reap_child_if_needed(pid)
            pids = self.discover_qemu_pids()
            if len(pids) > 1:
                raise FatalIsolationError(
                    "multiple QEMU processes match %s during boot wait: %s" %
                    (self.config.qemu.image,
                     ", ".join(str(item) for item in pids)))
            if not pids or pids[0] != pid:
                self.log("boot pid=%d: QEMU exited or PID mismatch during "
                         "SSH wait" % pid)
                return False
            remaining = deadline - self.clock()
            if remaining <= 0:
                self.log("boot pid=%d: SSH not ready within %gs" %
                         (pid, float(timeout)))
                return False
            ok, detail = self.probe_ssh(min(self.config.probe.timeout_sec,
                                            remaining))
            if ok:
                self.log("boot pid=%d: SSH ready (%s)" % (pid, detail))
                return True
            remaining = deadline - self.clock()
            if remaining <= 0:
                self.log("boot pid=%d: SSH not ready within %gs (last: %s)" %
                         (pid, float(timeout), detail))
                return False
            self.sleep(min(BOOT_POLL_INTERVAL_SEC, remaining))

    def launch_and_wait_ssh(self) -> bool:
        if not self.launch_new_qemu():
            return False
        pid = self.current_pid
        assert pid is not None
        if self.wait_ssh_ready(pid, self.config.probe.boot_timeout_sec):
            return True
        self.log("boot failed pid=%d; stopping new QEMU" % pid)
        self._log_qemu_tail(self.current_qemu_log)
        if not self.stop_verified_pid(pid):
            self.log("cannot confirm new QEMU pid=%d stopped; refusing to "
                     "launch a duplicate" % pid)
        return False

    # -- guest recovery ----------------------------------------------------

    def run_guest_recovery(self) -> bool:
        invocation = self.recovery_invocation
        if invocation is None:
            self.log("guest recovery invocation is not configured")
            return False
        script_path = invocation.script_path
        try:
            with open(script_path, "rb") as handle:
                script_bytes = handle.read()
        except OSError as exc:
            self.log("guest recovery script unreadable (%s): %s" %
                     (script_path, exc))
            return False
        if not script_bytes.strip():
            self.log("guest recovery script is empty: %s" % script_path)
            return False
        args = list(invocation.args)
        try:
            result = self.ssh.run_recovery(
                args, script_bytes, self.config.recovery.command_timeout_sec)
        except CommandTimeout as exc:
            self.log("guest recovery timed out: %s" % exc)
            if exc.stdout:
                self.log("guest recovery timeout stdout tail: %s" %
                         _one_line_tail(exc.stdout, 1500))
            if exc.stderr:
                self.log("guest recovery timeout stderr tail: %s" %
                         _one_line_tail(exc.stderr, 1500))
            return False
        except (WatchdogError, OSError) as exc:
            self.log("guest recovery SSH failed: %s" % exc)
            return False
        stdout = result.stdout.strip()
        stderr = result.stderr.strip()
        if result.returncode != 0:
            detail = _one_line_tail(stderr or stdout, 1500)
            self.log("guest recovery failed rc=%d%s" %
                     (result.returncode, (": " + detail) if detail else ""))
            if stderr and stdout:
                self.log("guest recovery stdout tail: %s" %
                         _one_line_tail(stdout, 1000))
            return False
        status_values = []
        for line in result.stdout.splitlines():
            text = line.strip()
            if text.startswith("status="):
                status_values.append(text.split("=", 1)[1].strip())
        allowed = {"already_running", "already_complete", "started"}
        if not status_values or status_values[-1] not in allowed:
            self.log("guest recovery returned invalid/missing status line: %s" %
                     _one_line_tail(stdout or stderr or "<empty>", 1000))
            return False
        self.log("guest recovery succeeded: %s" %
                 _one_line_tail(stdout, 800))
        if stderr:
            self.log("guest recovery stderr tail: %s" %
                     _one_line_tail(stderr, 1000))
        return True

    # -- recovery state machine -------------------------------------------

    def ensure_vm_ready_for_recovery(self) -> bool:
        pids = self.discover_qemu_pids()
        if len(pids) > 1:
            raise FatalIsolationError(
                "multiple QEMU processes match %s: %s" %
                (self.config.qemu.image, ", ".join(str(p) for p in pids)))
        if len(pids) == 1:
            pid = pids[0]
            if pid != self.current_pid:
                self.current_pid = pid
                self._refresh_boot_paths(pid)
            ok, detail = self.probe_ssh()
            if ok:
                self.log("recovery check: VM healthy pid=%d ssh=%s" %
                         (pid, detail))
                return True
            self.log("recovery check: pid=%d not SSH-ready (%s); stopping it" %
                     (pid, detail))
            if not self.stop_verified_pid(pid):
                self.log("recovery check: cannot confirm pid=%d stopped" % pid)
                return False
            self.log("recovery check: no QEMU PID found; launching a new VM")
        else:
            self.log("recovery check: no QEMU PID found; launching a new VM")
        return self.launch_and_wait_ssh()

    def recover_from_dead(self, reason: str) -> None:
        max_attempts = self.config.recovery.max_attempts
        attempt = 0
        while True:
            attempt += 1
            self.log("recovery attempt %d/%d start: reason=%s serial_log=%s "
                     "qemu_log=%s" %
                     (attempt, max_attempts, reason,
                      self.current_serial_log, self.current_qemu_log))
            try:
                ready = self.ensure_vm_ready_for_recovery()
                if ready and self.run_guest_recovery():
                    self.log("recovery attempt %d/%d succeeded" %
                             (attempt, max_attempts))
                    return
                self.log("recovery attempt %d/%d failed" %
                         (attempt, max_attempts))
            except FatalIsolationError:
                raise
            except (WatchdogError, OSError) as exc:
                self.log("recovery attempt %d/%d error: %s" %
                         (attempt, max_attempts, exc))
            if attempt >= max_attempts:
                message = "recovery attempts exhausted after %d attempt(s)" % attempt
                self.log("VM recovery exhausted: %s" % message)
                raise RecoveryExhausted(message)
            delay = self.config.recovery.retry_delay_sec
            self.log("waiting %gs before recovery retry" % delay)
            self.sleep(delay)

    # -- normal monitoring loop -------------------------------------------

    def monitor_until_dead(self) -> str:
        failure_count = 0
        threshold = self.config.probe.failure_threshold
        while True:
            pids = self.discover_qemu_pids()
            if len(pids) > 1:
                raise FatalIsolationError(
                    "multiple QEMU processes match %s: %s" %
                    (self.config.qemu.image,
                     ", ".join(str(p) for p in pids)))
            if not pids:
                self.log("VM dead: no QEMU process matching configured image "
                         "image=%s" % self.config.qemu.image)
                return "qemu_missing"
            pid = pids[0]
            if pid != self.current_pid:
                self.current_pid = pid
                failure_count = 0
                self._refresh_boot_paths(pid)
                self.log("monitor attached QEMU pid=%d serial_log=%s qemu_log=%s" %
                         (pid, self.current_serial_log, self.current_qemu_log))
            ok, detail = self.probe_ssh()
            if ok:
                if failure_count:
                    self.log("probe ok pid=%d ssh=ok after %d failure(s)" %
                             (pid, failure_count))
                else:
                    self.log("probe ok pid=%d ssh=ok (%s)" % (pid, detail))
                failure_count = 0
                self.sleep(self.config.probe.interval_sec)
                continue
            failure_count += 1
            self.log("probe fail pid=%d count=%d/%d: %s" %
                     (pid, failure_count, threshold, detail))
            if failure_count >= threshold:
                self.log("VM dead: SSH failed %d consecutive time(s)" %
                         failure_count)
                return "ssh_unreachable"
            self.sleep(self.config.probe.interval_sec)

    def run_monitor_loop(self) -> None:
        while True:
            reason = self.monitor_until_dead()
            self.log("VM dead detected: reason=%s pid=%s serial_log=%s "
                     "qemu_log=%s" %
                     (reason, self.current_pid,
                      self.current_serial_log, self.current_qemu_log))
            self.recover_from_dead(reason)


# ---------------------------------------------------------------------------
# Entry points and CLI
# ---------------------------------------------------------------------------


def _install_signal_handlers() -> Dict[int, Any]:
    previous: Dict[int, Any] = {}

    def _handler(signum: int, _frame: Any) -> None:
        raise StopRequested("signal %d received" % signum)

    for sig in (getattr(signal, "SIGINT", None),
                getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
        except (OSError, ValueError):
            continue
    return previous


def _restore_signal_handlers(previous: Dict[int, Any]) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            continue


def run_launch_vm_only(config: VmWatchdogConfig) -> int:
    validate_environment(config)
    log = EventLog(os.path.join(config.host_log_dir, "watchdog.log"))
    lock = FileLock(config.qemu.lock_file)
    try:
        lock.acquire()
    except (WatchdogError, OSError) as exc:
        log("startup lock failed: %s" % exc)
        raise
    try:
        watchdog = Watchdog(config, log=log)
        pids = watchdog.discover_qemu_pids()
        if pids:
            raise WatchdogError(
                "QEMU already running for %s: pid(s) %s" %
                (config.qemu.image, ", ".join(str(p) for p in pids)))
        result = spawn_qemu(config, log)
        try:
            time.sleep(LAUNCH_CONFIRM_SEC)
        except BaseException:
            if result.proc.poll() is None:
                try:
                    record_current_boot(config, result)
                    log("launch interrupted after QEMU start; recorded pid=%d "
                        "serial_log=%s qemu_log=%s" %
                        (result.pid, result.serial_log, result.qemu_log))
                except OSError as exc:
                    log("launch interrupted; cannot write pid/state: %s" % exc)
            raise
        if result.proc.poll() is not None:
            detail = tail_text_from_file(result.qemu_log)
            log("QEMU exited immediately rc=%s" % result.proc.returncode)
            if detail:
                log("qemu log tail: %s" % _one_line_tail(detail, 1500))
            print("ERROR: QEMU exited immediately (rc=%s); see %s" %
                  (result.proc.returncode, result.qemu_log), file=sys.stderr)
            return EXIT_FATAL
        record_current_boot(config, result)
        log("launch-vm-only pid=%d serial_log=%s qemu_log=%s" %
            (result.pid, result.serial_log, result.qemu_log))
        print("pid=%d" % result.pid)
        print("serial_log=%s" % result.serial_log)
        print("qemu_log=%s" % result.qemu_log)
        return EXIT_OK
    finally:
        lock.release()


def run_watchdog(config: VmWatchdogConfig,
                 recovery_invocation: RecoveryInvocation) -> int:
    validate_environment(config)
    log = EventLog(os.path.join(config.host_log_dir, "watchdog.log"))
    try:
        validate_recovery_invocation(recovery_invocation)
    except ConfigError as exc:
        log("startup recovery validation failed: %s" % exc)
        raise
    lock = FileLock(config.qemu.lock_file)
    try:
        lock.acquire()
    except (WatchdogError, OSError) as exc:
        log("startup lock failed: %s" % exc)
        raise
    previous_signals = _install_signal_handlers()
    try:
        watchdog = Watchdog(config, log=log,
                            recovery_invocation=recovery_invocation)
        watchdog.attach_existing()
        log("watchdog started name=%s pid=%d" %
            (config.name, watchdog.current_pid or -1))
        watchdog.run_monitor_loop()
        return EXIT_OK
    except StopRequested as exc:
        log("stop requested (%s); leaving QEMU/VM untouched" % exc)
        return EXIT_OK
    except (FatalIsolationError, RecoveryExhausted, WatchdogError, OSError) as exc:
        log("fatal exit: %s: %s" % (type(exc).__name__, exc))
        raise
    finally:
        _restore_signal_handlers(previous_signals)
        lock.release()


def build_arg_parser(
    description: str = "Host-side VM crash watchdog",
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", required=True,
                        help="path to per-VM JSON configuration")
    parser.add_argument("--launch-vm-only", action="store_true",
                        help="launch the configured VM once and exit")
    return parser


def run_cli(
    argv: Optional[Sequence[str]],
    *,
    description: str,
    load_config_fn: Callable[[str], Any],
    recovery_builder: Callable[[Any], RecoveryInvocation],
) -> int:
    args = build_arg_parser(description).parse_args(argv)
    try:
        config = load_config_fn(args.config)
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    try:
        if args.launch_vm_only:
            return run_launch_vm_only(config)
        recovery_invocation = recovery_builder(config)
        return run_watchdog(config, recovery_invocation)
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    except FatalIsolationError as exc:
        print("fatal isolation error: %s" % exc, file=sys.stderr)
        return EXIT_FATAL
    except RecoveryExhausted as exc:
        print("recovery exhausted: %s" % exc, file=sys.stderr)
        return EXIT_RECOVERY
    except WatchdogError as exc:
        print("watchdog error: %s" % exc, file=sys.stderr)
        return EXIT_FATAL
    except OSError as exc:
        print("host I/O error: %s" % exc, file=sys.stderr)
        return EXIT_FATAL
    except KeyboardInterrupt:
        return EXIT_FATAL
