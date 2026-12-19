#!/usr/bin/env python3
"""Host-side single-VM watchdog for NFS Horcrux campaigns.

The watchdog is intentionally limited to VM-level crash detection and
recovery:

* normal monitoring checks ONLY the configured QEMU process (image/cmdline
  and executable) and an SSH liveness probe;
* VM death triggers targeted SIGTERM/SIGKILL of the verified QEMU PID,
  restart through the configured launch template, SSH readiness wait, and
  one idempotent VM-internal recovery script call;
* it never inspects Horcrux campaign progress during normal monitoring.

See ``docs/horcrux-vm-watchdog.md`` for the authoritative contract.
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
    """Host-side SSH command timeout."""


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
class CampaignConfig:
    run_dir: str
    feedback_dir: str
    fuzzer_config: str
    mounts: Tuple[str, str, str]
    server_ips: Tuple[str, str, str]
    hostnames: Tuple[str, str, str]
    export_top: str
    baseline: str
    top_marker: str
    mount_opts: str
    segment_sec: str
    total_fuzz_sec: str
    hard_mount_age_sec: float
    stall_timeout_sec: float
    fuzz_checkpoint_interval_sec: float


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
class WatchdogConfig:
    name: str
    host_log_dir: str
    qemu: QemuConfig
    ssh: SshConfig
    campaign: CampaignConfig
    probe: ProbeConfig
    recovery: RecoveryConfig


def _require_object(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError("%s must be a JSON object" % field)
    return value


def _require_exact_fields(obj: Mapping[str, Any], allowed: Sequence[str],
                          required: Sequence[str], context: str) -> None:
    unknown = sorted(set(obj) - set(allowed))
    if unknown:
        raise ConfigError("%s has unknown field(s): %s" %
                          (context, ", ".join(unknown)))
    missing = sorted(set(required) - set(obj))
    if missing:
        raise ConfigError("%s is missing required field(s): %s" %
                          (context, ", ".join(missing)))


def _plain_string(value: Any, field: str, *, allow_empty: bool = False,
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


def _abs_path(value: Any, field: str) -> str:
    text = _plain_string(value, field)
    if not posixpath.isabs(text):
        raise ConfigError("%s must be an absolute path: %s" % (field, text))
    return text


def _number(value: Any, field: str, *, minimum: Optional[float] = None,
            strictly_positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s must be a number" % field)
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError("%s must be finite" % field)
    if strictly_positive and number <= 0:
        raise ConfigError("%s must be > 0" % field)
    if minimum is not None and number < minimum:
        raise ConfigError("%s must be >= %s" % (field, minimum))
    return number


def _integer(value: Any, field: str, *, minimum: Optional[int] = None,
             maximum: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer" % field)
    if minimum is not None and value < minimum:
        raise ConfigError("%s must be >= %d" % (field, minimum))
    if maximum is not None and value > maximum:
        raise ConfigError("%s must be <= %d" % (field, maximum))
    return value


def _three_distinct_strings(value: Any, field: str) -> Tuple[str, str, str]:
    if not isinstance(value, list) or len(value) != 3:
        raise ConfigError("%s must be an array of exactly 3 strings" % field)
    items = tuple(_plain_string(item, "%s[%d]" % (field, index))
                  for index, item in enumerate(value))
    if len(set(items)) != 3:
        raise ConfigError("%s values must be distinct" % field)
    return items  # type: ignore[return-value]


def _path_within(parent: str, child: str) -> bool:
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
    if image_occurrences != 1:
        raise ConfigError("qemu.launch_argv must contain {image} exactly once")
    if serial_occurrences != 1:
        raise ConfigError("qemu.launch_argv must contain {serial_log} exactly once")

    serial_index = next(index for index, token in enumerate(argv)
                        if "{serial_log}" in token)
    if serial_index == 0 or argv[serial_index - 1] != "-serial" or \
            argv[serial_index] != "file:{serial_log}":
        raise ConfigError(
            "qemu.launch_argv must use '-serial file:{serial_log}' for serial output")

    for index, token in enumerate(argv):
        if token == "-snapshot" or token.startswith("-snapshot="):
            raise ConfigError("qemu.launch_argv must not use -snapshot")
        if token == "stdio" and index > 0 and argv[index - 1] == "-serial":
            raise ConfigError("qemu.launch_argv must not use '-serial stdio'")
        if token == "file:stdio" or token.startswith("-serial=stdio"):
            raise ConfigError("qemu.launch_argv must not use serial stdio")
    return argv


def _parse_config_payload(payload: Any) -> WatchdogConfig:
    obj = _require_object(payload, "config")
    _require_exact_fields(
        obj,
        ["name", "host_log_dir", "qemu", "ssh", "campaign", "probe", "recovery"],
        ["name", "host_log_dir", "qemu", "ssh", "campaign", "probe", "recovery"],
        "config",
    )
    name = _plain_string(obj["name"], "name")
    if not NAME_RE.match(name):
        raise ConfigError(
            "name must match ^[A-Za-z0-9][A-Za-z0-9._-]*$: %r" % name)
    host_log_dir = _abs_path(obj["host_log_dir"], "host_log_dir")

    qobj = _require_object(obj["qemu"], "qemu")
    _require_exact_fields(
        qobj,
        ["workdir", "image", "pid_file", "lock_file", "serial_log_dir", "launch_argv"],
        ["workdir", "image", "pid_file", "lock_file", "serial_log_dir", "launch_argv"],
        "qemu",
    )
    qemu = QemuConfig(
        workdir=_abs_path(qobj["workdir"], "qemu.workdir"),
        image=_abs_path(qobj["image"], "qemu.image"),
        pid_file=_abs_path(qobj["pid_file"], "qemu.pid_file"),
        lock_file=_abs_path(qobj["lock_file"], "qemu.lock_file"),
        serial_log_dir=_abs_path(qobj["serial_log_dir"], "qemu.serial_log_dir"),
        launch_argv=_parse_launch_argv(qobj["launch_argv"]),
    )

    sobj = _require_object(obj["ssh"], "ssh")
    _require_exact_fields(
        sobj,
        ["host", "port", "user", "password", "options"],
        ["host", "port", "user"],
        "ssh",
    )
    ssh_host = _plain_string(sobj["host"], "ssh.host")
    if re.search(r"\s", ssh_host):
        raise ConfigError("ssh.host must not contain whitespace")
    ssh_port = _integer(sobj["port"], "ssh.port", minimum=1, maximum=65535)
    ssh_user = _plain_string(sobj["user"], "ssh.user")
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

    cobj = _require_object(obj["campaign"], "campaign")
    _require_exact_fields(
        cobj,
        [
            "run_dir", "feedback_dir", "fuzzer_config", "mounts", "server_ips",
            "hostnames", "export_top", "baseline", "top_marker", "mount_opts",
            "segment_sec", "total_fuzz_sec", "hard_mount_age_sec",
            "stall_timeout_sec", "fuzz_checkpoint_interval_sec",
        ],
        [
            "run_dir", "feedback_dir", "fuzzer_config", "mounts", "server_ips",
            "hostnames", "export_top", "baseline", "top_marker", "mount_opts",
            "segment_sec", "total_fuzz_sec", "hard_mount_age_sec",
            "stall_timeout_sec", "fuzz_checkpoint_interval_sec",
        ],
        "campaign",
    )
    mounts = _three_distinct_strings(cobj["mounts"], "campaign.mounts")
    server_ips = _three_distinct_strings(cobj["server_ips"], "campaign.server_ips")
    hostnames = _three_distinct_strings(cobj["hostnames"], "campaign.hostnames")
    export_top = _abs_path(cobj["export_top"], "campaign.export_top")
    baseline = _abs_path(cobj["baseline"], "campaign.baseline")
    if posixpath.normpath(export_top) == "/" or posixpath.normpath(baseline) == "/":
        raise ConfigError("campaign.export_top/baseline must not be /")
    if _path_within(export_top, baseline) or _path_within(baseline, export_top):
        raise ConfigError(
            "campaign.export_top and campaign.baseline must not contain each other")
    top_marker = _plain_string(cobj["top_marker"], "campaign.top_marker")
    if "/" in top_marker or top_marker in (".", ".."):
        raise ConfigError("campaign.top_marker must be a single path component")
    if top_marker not in export_top:
        raise ConfigError("campaign.export_top must contain campaign.top_marker")
    mount_opts = _plain_string(cobj["mount_opts"], "campaign.mount_opts")
    segment_sec = _plain_string(cobj["segment_sec"], "campaign.segment_sec")
    total_fuzz_sec = _plain_string(cobj["total_fuzz_sec"], "campaign.total_fuzz_sec")
    campaign = CampaignConfig(
        run_dir=_abs_path(cobj["run_dir"], "campaign.run_dir"),
        feedback_dir=_abs_path(cobj["feedback_dir"], "campaign.feedback_dir"),
        fuzzer_config=_abs_path(cobj["fuzzer_config"], "campaign.fuzzer_config"),
        mounts=mounts,
        server_ips=server_ips,
        hostnames=hostnames,
        export_top=export_top,
        baseline=baseline,
        top_marker=top_marker,
        mount_opts=mount_opts,
        segment_sec=segment_sec,
        total_fuzz_sec=total_fuzz_sec,
        hard_mount_age_sec=_number(cobj["hard_mount_age_sec"],
                                   "campaign.hard_mount_age_sec", minimum=0.0),
        stall_timeout_sec=_number(cobj["stall_timeout_sec"],
                                  "campaign.stall_timeout_sec", minimum=0.0),
        fuzz_checkpoint_interval_sec=_number(
            cobj["fuzz_checkpoint_interval_sec"],
            "campaign.fuzz_checkpoint_interval_sec", minimum=0.0),
    )

    pobj = _require_object(obj["probe"], "probe")
    _require_exact_fields(
        pobj,
        ["interval_sec", "timeout_sec", "failure_threshold", "boot_timeout_sec"],
        ["interval_sec", "timeout_sec", "failure_threshold", "boot_timeout_sec"],
        "probe",
    )
    probe = ProbeConfig(
        interval_sec=_number(pobj["interval_sec"], "probe.interval_sec",
                             strictly_positive=True),
        timeout_sec=_number(pobj["timeout_sec"], "probe.timeout_sec",
                            strictly_positive=True),
        failure_threshold=_integer(pobj["failure_threshold"],
                                   "probe.failure_threshold", minimum=1),
        boot_timeout_sec=_number(pobj["boot_timeout_sec"],
                                 "probe.boot_timeout_sec",
                                 strictly_positive=True),
    )

    robj = _require_object(obj["recovery"], "recovery")
    _require_exact_fields(
        robj,
        ["command_timeout_sec", "max_attempts", "retry_delay_sec"],
        ["command_timeout_sec", "max_attempts", "retry_delay_sec"],
        "recovery",
    )
    recovery = RecoveryConfig(
        command_timeout_sec=_number(robj["command_timeout_sec"],
                                    "recovery.command_timeout_sec",
                                    strictly_positive=True),
        max_attempts=_integer(robj["max_attempts"], "recovery.max_attempts",
                              minimum=1),
        retry_delay_sec=_number(robj["retry_delay_sec"],
                                "recovery.retry_delay_sec", minimum=0.0),
    )

    return WatchdogConfig(
        name=name,
        host_log_dir=host_log_dir,
        qemu=qemu,
        ssh=ssh,
        campaign=campaign,
        probe=probe,
        recovery=recovery,
    )


def load_config(path: str) -> WatchdogConfig:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConfigError("cannot read config %s: %s" % (path, exc)) from exc
    return _parse_config_payload(payload)


def resolve_qemu_executable(token: str) -> str:
    if os.path.dirname(token) or "/" in token or "\\" in token:
        candidate = token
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


def validate_environment(config: WatchdogConfig, *, require_root: bool = True,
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

    resolve_qemu_executable(config.qemu.launch_argv[0])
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


def discover_qemu_pids(config: WatchdogConfig, scanner: ProcScanner,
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


def allocate_boot_log_paths(config: WatchdogConfig,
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


def spawn_qemu(config: WatchdogConfig, log: Callable[[str], None]) -> LaunchResult:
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


def record_current_boot(config: WatchdogConfig, result: LaunchResult) -> None:
    write_pid_file(config, result.pid)
    atomic_write_json(os.path.join(config.host_log_dir, "current-boot.json"), {
        "qemu_pid": int(result.pid),
        "started_at": float(result.started_at),
        "serial_log": result.serial_log,
        "qemu_log": result.qemu_log,
    })


def write_pid_file(config: WatchdogConfig, pid: int) -> None:
    atomic_write_text(config.qemu.pid_file, "%d\n" % int(pid))


def read_current_boot(config: WatchdogConfig) -> Optional[Dict[str, Any]]:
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

    def __init__(self, config: WatchdogConfig,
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
            try:
                proc.communicate(timeout=5.0)
            except Exception:
                pass
            raise CommandTimeout(
                "ssh command timed out after %gs" % float(timeout)) from exc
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


def _number_arg(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return format(number, ".15g")


class Watchdog:
    def __init__(
        self,
        config: WatchdogConfig,
        *,
        log: Callable[[str], None],
        proc_scanner: Optional[ProcScanner] = None,
        ssh: Optional[SshClient] = None,
        qemu_exe: Optional[str] = None,
        guest_script_path: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        confirm_seconds: float = LAUNCH_CONFIRM_SEC,
    ) -> None:
        self.config = config
        self.log = log
        self.proc_scanner = proc_scanner or ProcScanner()
        self.qemu_exe = qemu_exe
        self.ssh = ssh or SshClient(config, log)
        self.guest_script_path = guest_script_path or os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "horcrux_vm_guest_recover.sh")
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
                self.config.qemu.launch_argv[0])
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
        payload = read_current_boot(self.config)
        if payload is not None and payload.get("qemu_pid") == pid:
            self.current_serial_log = str(payload["serial_log"])
            self.current_qemu_log = str(payload["qemu_log"])
            self.log("attached pid=%d serial_log=%s qemu_log=%s" %
                     (pid, self.current_serial_log, self.current_qemu_log))
        else:
            self.current_serial_log = "unknown"
            self.current_qemu_log = "unknown"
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

    def stop_verified_pid(self, pid: int) -> bool:
        if not self.pid_matches(pid):
            self.log("stop pid=%d: already absent" % pid)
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

        if not self.pid_matches(pid):
            self.log("stop pid=%d: exited before SIGKILL" % pid)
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

    def recovery_script_args(self) -> List[str]:
        c = self.config.campaign
        return [
            c.run_dir,
            c.feedback_dir,
            c.fuzzer_config,
            c.export_top,
            c.baseline,
            c.top_marker,
            c.mount_opts,
            c.segment_sec,
            c.total_fuzz_sec,
            _number_arg(c.hard_mount_age_sec),
            _number_arg(c.stall_timeout_sec),
            _number_arg(c.fuzz_checkpoint_interval_sec),
            c.mounts[0],
            c.mounts[1],
            c.mounts[2],
            c.server_ips[0],
            c.server_ips[1],
            c.server_ips[2],
            c.hostnames[0],
            c.hostnames[1],
            c.hostnames[2],
        ]

    def run_guest_recovery(self) -> bool:
        try:
            with open(self.guest_script_path, "rb") as handle:
                script_bytes = handle.read()
        except OSError as exc:
            self.log("guest recovery script unreadable (%s): %s" %
                     (self.guest_script_path, exc))
            return False
        args = self.recovery_script_args()
        try:
            result = self.ssh.run_recovery(
                args, script_bytes, self.config.recovery.command_timeout_sec)
        except CommandTimeout as exc:
            self.log("guest recovery timed out: %s" % exc)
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
        self.log("guest recovery succeeded: %s" %
                 _one_line_tail(stdout or stderr or "ok", 800))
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
            self.current_pid = pid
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
                raise RecoveryExhausted(
                    "recovery attempts exhausted after %d attempt(s)" % attempt)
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
                self.log("monitor attached QEMU pid=%d" % pid)
                self.current_pid = pid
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


def run_launch_vm_only(config: WatchdogConfig) -> int:
    validate_environment(config)
    log = EventLog(os.path.join(config.host_log_dir, "watchdog.log"))
    lock = FileLock(config.qemu.lock_file)
    lock.acquire()
    try:
        watchdog = Watchdog(config, log=log)
        pids = watchdog.discover_qemu_pids()
        if pids:
            raise WatchdogError(
                "QEMU already running for %s: pid(s) %s" %
                (config.qemu.image, ", ".join(str(p) for p in pids)))
        result = spawn_qemu(config, log)
        time.sleep(LAUNCH_CONFIRM_SEC)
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


def run_watchdog(config: WatchdogConfig) -> int:
    validate_environment(config)
    log = EventLog(os.path.join(config.host_log_dir, "watchdog.log"))
    lock = FileLock(config.qemu.lock_file)
    lock.acquire()
    previous_signals = _install_signal_handlers()
    try:
        watchdog = Watchdog(config, log=log)
        watchdog.attach_existing()
        log("watchdog started name=%s pid=%d" %
            (config.name, watchdog.current_pid or -1))
        watchdog.run_monitor_loop()
        return EXIT_OK
    except StopRequested as exc:
        log("stop requested (%s); leaving QEMU/VM untouched" % exc)
        return EXIT_OK
    finally:
        _restore_signal_handlers(previous_signals)
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Host-side VM crash watchdog for NFS Horcrux campaigns")
    parser.add_argument("--config", required=True,
                        help="path to per-VM JSON configuration")
    parser.add_argument("--launch-vm-only", action="store_true",
                        help="launch the configured VM once and exit")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return EXIT_CONFIG
    try:
        if args.launch_vm_only:
            return run_launch_vm_only(config)
        return run_watchdog(config)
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
        return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
