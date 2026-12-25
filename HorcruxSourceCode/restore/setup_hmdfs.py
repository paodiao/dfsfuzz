#!/usr/bin/env python3
"""Prepare/verify the three single-host HMDFS local3 mounts and agents.

This is the HMDFS equivalent of ``setup_nfs.py`` for the single-host
three-source / three-agent topology:

    3 local sources + 3 caches + 3 HMDFS mounts + 3 hmdfs_agent_local3
    sharing 127.0.0.1 with ports base_port, base_port+1, base_port+2

``restore_hmdfs.sh`` owns per-bug and campaign recovery tree restore (stop
agents -> unmount -> rsync 3 baselines -> drop caches -> remount -> start
agents).  This helper provides:

* fast non-blocking mount + agent health checks for the campaign monitor
  loop (reads ``/proc/self/mountinfo`` and ``/proc/<pid>`` only);
* full readiness checks verifying TCP listen ports, ``merge_view``, and all
  remote peer ``device_view/<cid>`` entries plus post-online settle;
* soft remounts (preserving current sources) and initial seeding from three
  seed directories into both baselines and sources.
"""
from __future__ import annotations

import argparse
import ipaddress
import math
import os
import posixpath
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

DEFAULT_MOUNTS = [
    "/mnt/hmdfs/100/non_account",
    "/mnt/hmdfs/101/non_account",
    "/mnt/hmdfs/102/non_account",
]
DEFAULT_SOURCES = [
    "/data/service/el2/100/non_account",
    "/data/service/el2/101/non_account",
    "/data/service/el2/102/non_account",
]
DEFAULT_CACHES = [
    "/var/cache/hmdfs/100",
    "/var/cache/hmdfs/101",
    "/var/cache/hmdfs/102",
]
DEFAULT_BASELINES = [
    "/home/baseline/hmdfs/100",
    "/home/baseline/hmdfs/101",
    "/home/baseline/hmdfs/102",
]
DEFAULT_AGENT_LOGS = [
    "/var/log/hmdfs/agent0.log",
    "/var/log/hmdfs/agent1.log",
    "/var/log/hmdfs/agent2.log",
]
DEFAULT_AGENT_BIN = "/home/HorcruxSourceCode/hmdfs_agent_local3"
DEFAULT_AGENT_PATTERN = "hmdfs_agent_local3"
DEFAULT_INIT_IP = "127.0.0.1"
DEFAULT_BASE_PORT = 12345
DEFAULT_TOP_NAME = "merge_view"
HMDFS_FSTYPES = ("hmdfs",)
HMDFS_CID_SIZE = 64

SIGTERM = int(getattr(signal, "SIGTERM", 15))
SIGKILL = int(getattr(signal, "SIGKILL", 9))


def log(message: str) -> None:
    print("[setup-hmdfs] %s" % message, file=sys.stderr, flush=True)


def die(message: str) -> None:
    log("ERROR: %s" % message)
    raise SystemExit(1)


def require_root() -> None:
    if os.geteuid() != 0:
        die("setup_hmdfs.py must run as root")


def require_command(name: str) -> None:
    if shutil.which(name) is None:
        die("required command not found in PATH: %s" % name)


def run(command: list[str], *, timeout: float | None = None,
        check: bool = True) -> subprocess.CompletedProcess:
    log("+ " + " ".join(shlex.quote(part) for part in command))
    try:
        result = subprocess.run(
            command, check=False, timeout=timeout,
            stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("command timed out after %.0fs: %s" %
                           (timeout or 0, command[0])) from exc
    except OSError as exc:
        raise RuntimeError("cannot run %s: %s" % (command[0], exc)) from exc
    if check and result.returncode != 0:
        raise RuntimeError("%s exited with status %d" %
                           (command[0], result.returncode))
    return result


def parse_cids(value: str, expected: int = 3) -> list[str]:
    if not isinstance(value, str) or not value:
        raise ValueError("cids must not be empty")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("cids must be a single line without NUL")
    if "<FILL_" in value:
        raise ValueError("cids still contains a <FILL_...> placeholder")
    parts = value.split(";")
    if len(parts) != expected:
        raise ValueError("cids must contain exactly %d semicolon-separated "
                         "values (got %d)" % (expected, len(parts)))
    for index, cid in enumerate(parts):
        if not cid:
            raise ValueError("cids[%d] must not be empty" % index)
        if any(ch.isspace() for ch in cid) or "/" in cid or cid in (".", ".."):
            raise ValueError("cids[%d] has invalid characters: %r" %
                             (index, cid))
        if "<FILL_" in cid:
            raise ValueError("cids[%d] still contains a placeholder" % index)
        if len(cid.encode("utf-8")) > HMDFS_CID_SIZE:
            raise ValueError("cids[%d] exceeds %d bytes (%d)" %
                             (index, HMDFS_CID_SIZE, len(cid.encode("utf-8"))))
    if len(set(parts)) != expected:
        raise ValueError("cids values must be distinct")
    return parts


def validate_init_ip(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("init-ip must not be empty")
    try:
        parsed = ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ValueError("init-ip must be a valid IPv4 address: %r" %
                         value) from exc
    return str(parsed)


def validate_base_port(port: int, node_num: int = 3) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("base-port must be an integer")
    if port < 1 or port > 65535:
        raise ValueError("base-port must be between 1 and 65535: %d" % port)
    if port + node_num - 1 > 65535:
        raise ValueError(
            "base-port %d does not fit %d agents within 65535" %
            (port, node_num))
    return port


def validate_agent_local3(agent_bin: str, agent_pattern: str) -> None:
    if not agent_bin or not posixpath.isabs(agent_bin):
        raise ValueError("agent-bin must be an absolute path: %r" % agent_bin)
    if "<FILL_" in agent_bin:
        raise ValueError("agent-bin still contains a placeholder")
    if "local3" not in posixpath.basename(agent_bin):
        raise ValueError(
            "single-host local3 mode requires an hmdfs_agent_local3 binary: %s"
            % agent_bin)
    if not agent_pattern or any(ch in agent_pattern for ch in "\r\n\0") or \
            any(ch.isspace() for ch in agent_pattern):
        raise ValueError(
            "agent-pattern must be a non-empty single line without whitespace")
    if "<FILL_" in agent_pattern or "local3" not in agent_pattern:
        raise ValueError(
            "single-host local3 mode requires agent-pattern containing "
            "'local3': %r" % agent_pattern)


def _unescape_mountinfo(value: str) -> str:
    return (value.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def mountinfo_exact(path: str) -> dict | None:
    """Return the topmost exact /proc/self/mountinfo entry for ``path``.

    This does not stat the path, so it is safe for a dead/hung HMDFS mount.
    """
    path = posixpath.normpath(path)
    result = None
    try:
        with open("/proc/self/mountinfo", "r", encoding="utf-8",
                  errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) < 7:
            continue
        mountpoint = _unescape_mountinfo(fields[4])
        if mountpoint != path:
            continue
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if separator + 2 >= len(fields):
            continue
        result = {
            "target": mountpoint,
            "fstype": fields[separator + 1],
            "source": _unescape_mountinfo(fields[separator + 2]),
            "options": fields[5],
        }
    return result


def is_mounted(path: str) -> bool:
    path = posixpath.normpath(path)
    info = mountinfo_exact(path)
    return bool(info and info.get("target") == path)


def _parse_stat_state(stat_text: str) -> str:
    close = stat_text.rfind(")")
    if close < 0:
        return ""
    rest = stat_text[close + 1:].strip().split()
    return rest[0] if rest else ""


def _argv0_matches_pattern(argv0: str, agent_pattern: str) -> bool:
    if not argv0 or not agent_pattern:
        return False
    if "/" in agent_pattern:
        return agent_pattern in argv0
    return agent_pattern in posixpath.basename(argv0)


def _parse_agent_kv(argv: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for token in argv[1:]:
        for part in token.split():
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key:
                parsed[key] = value
    return parsed


def _iter_agent_procs(agent_pattern: str, *,
                      proc_root: str = "/proc") -> list[tuple[int, list[str], dict[str, str]]]:
    """Return live non-zombie agent processes matching ``agent_pattern`` in argv[0]."""
    try:
        names = os.listdir(proc_root)
    except OSError:
        return []
    self_pid = os.getpid()
    matches: list[tuple[int, list[str], dict[str, str]]] = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == self_pid:
            continue
        base = os.path.join(proc_root, name)
        try:
            with open(os.path.join(base, "cmdline"), "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", "surrogateescape")
                for part in raw.split(b"\x00") if part]
        if not argv or not _argv0_matches_pattern(argv[0], agent_pattern):
            continue
        try:
            with open(os.path.join(base, "stat"), "r", encoding="utf-8",
                      errors="replace") as handle:
                state = _parse_stat_state(handle.read())
        except OSError:
            continue
        if state in ("Z", "X", "x"):
            continue
        matches.append((pid, argv, _parse_agent_kv(argv)))
    matches.sort(key=lambda item: item[0])
    return matches


def all_matching_agent_pids(agent_pattern: str, *,
                            proc_root: str = "/proc") -> list[int]:
    return [pid for pid, _argv, _kv in
            _iter_agent_procs(agent_pattern, proc_root=proc_root)]


def discover_agent_pids(agent_pattern: str, mounts: list[str], *,
                        proc_root: str = "/proc") -> dict[int, list[int]]:
    norm_mounts = [posixpath.normpath(m) for m in mounts]
    result: dict[int, list[int]] = {index: [] for index in range(len(mounts))}
    for pid, _argv, kv in _iter_agent_procs(agent_pattern, proc_root=proc_root):
        raw_idx = kv.get("local_idx", "")
        if not raw_idx.isdigit():
            continue
        idx = int(raw_idx)
        if idx not in result:
            continue
        raw_mp = kv.get("mount_point", "")
        if not raw_mp or posixpath.normpath(raw_mp) != norm_mounts[idx]:
            continue
        result[idx].append(pid)
    return result


def listening_tcp_ports(*, proc_net_root: str = "/proc/net",
                        init_ip: str = "127.0.0.1") -> set[int]:
    """Read listening IPv4 TCP ports directly from /proc/net/tcp."""
    ports: set[int] = set()
    tcp_path = os.path.join(proc_net_root, "tcp")
    try:
        with open(tcp_path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()[1:]
    except OSError:
        lines = []
    for line in lines:
        fields = line.split()
        if len(fields) < 4 or fields[3].upper() != "0A":
            continue
        local = fields[1]
        if ":" not in local:
            continue
        ip_hex, port_hex = local.split(":", 1)
        try:
            ip_int = int(ip_hex, 16)
            port = int(port_hex, 16)
            addr = socket.inet_ntoa(struct.pack("=I", ip_int))
        except (ValueError, OSError, struct.error):
            continue
        if addr in ("0.0.0.0", init_ip):
            ports.add(port)
    return ports


def device_view_entries(mount: str) -> set[str] | None:
    path = os.path.join(mount, "device_view")
    try:
        return set(os.listdir(path))
    except OSError:
        return None


def _mount_error(mount: str) -> str:
    mount = posixpath.normpath(mount)
    info = mountinfo_exact(mount)
    if not info or info.get("target") != mount:
        return "%s is not an exact mount entry" % mount
    if info.get("fstype") not in HMDFS_FSTYPES:
        return "%s is not an HMDFS mount (fstype=%s)" % (
            mount, info.get("fstype"))
    return ""


def health(mounts: list[str], *, agent_pattern: str,
           cids: list[str], base_port: int,
           init_ip: str = DEFAULT_INIT_IP,
           top_name: str = DEFAULT_TOP_NAME,
           check_ports: bool = False,
           check_peers: bool = False,
           proc_root: str = "/proc",
           proc_net_root: str = "/proc/net") -> tuple[bool, list[str]]:
    """HMDFS liveness and optional peer-readiness check.

    When ``check_peers`` is False (used by the 5s campaign monitor loop), this
    only inspects ``/proc/self/mountinfo`` and ``/proc/<pid>`` and never stats
    an HMDFS mount path.
    """
    errors: list[str] = []
    if len(mounts) != len(cids):
        return False, ["mount and cid counts differ"]
    for mount in mounts:
        error = _mount_error(mount)
        if error:
            errors.append(error)
    agents = discover_agent_pids(agent_pattern, mounts, proc_root=proc_root)
    for index in range(len(mounts)):
        pids = agents.get(index, [])
        if not pids:
            errors.append("missing %s agent for local_idx=%d (%s)" %
                          (agent_pattern, index, mounts[index]))
        elif len(pids) > 1:
            errors.append("multiple %s agents for local_idx=%d: %s" %
                          (agent_pattern, index,
                           ",".join(str(p) for p in pids)))
    if check_ports:
        ports = listening_tcp_ports(proc_net_root=proc_net_root,
                                    init_ip=init_ip)
        for index in range(len(mounts)):
            expected_port = base_port + index
            if expected_port not in ports:
                errors.append("agent local_idx=%d not listening on port %d" %
                              (index, expected_port))
    if check_peers:
        for index, mount in enumerate(mounts):
            top = os.path.join(mount, top_name)
            if not os.path.isdir(top):
                errors.append("HMDFS top directory missing: %s" % top)
            entries = device_view_entries(mount)
            if entries is None:
                errors.append("cannot read device_view under %s" % mount)
                continue
            if "local" not in entries:
                errors.append("%s/device_view is missing 'local'" % mount)
            for peer_idx, peer_cid in enumerate(cids):
                if peer_idx == index:
                    continue
                if peer_cid not in entries:
                    errors.append(
                        "%s/device_view is missing peer CID %s (node %d)" %
                        (mount, peer_cid, peer_idx))
    return not errors, errors


def stop_agents(agent_pattern: str, *, exit_timeout: float = 10.0,
                kill_timeout: float = 5.0,
                proc_root: str = "/proc") -> None:
    pids = all_matching_agent_pids(agent_pattern, proc_root=proc_root)
    if not pids:
        log("no running %s agents" % agent_pattern)
        return
    log("stopping %s agent(s): %s" %
        (agent_pattern, ", ".join(str(p) for p in pids)))
    for pid in pids:
        try:
            os.kill(pid, SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log("warning: SIGTERM pid=%d failed: %s" % (pid, exc))
    deadline = time.monotonic() + max(0.0, float(exit_timeout))
    while True:
        pids = all_matching_agent_pids(agent_pattern, proc_root=proc_root)
        if not pids:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    log("sending SIGKILL to remaining %s agent(s): %s" %
        (agent_pattern, ", ".join(str(p) for p in pids)))
    for pid in pids:
        try:
            os.kill(pid, SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log("warning: SIGKILL pid=%d failed: %s" % (pid, exc))
    deadline = time.monotonic() + max(0.0, float(kill_timeout))
    while True:
        pids = all_matching_agent_pids(agent_pattern, proc_root=proc_root)
        if not pids:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            die("HMDFS agent(s) did not exit after SIGKILL: %s" %
                ", ".join(str(p) for p in pids))
        time.sleep(min(0.1, remaining))


def _umount(mount: str, timeout: float, *, allow_lazy: bool = False) -> None:
    mount = posixpath.normpath(mount)
    info = mountinfo_exact(mount)
    if not info or info.get("target") != mount:
        return
    if info.get("fstype") not in HMDFS_FSTYPES:
        die("refusing to unmount non-HMDFS mount %s (fstype=%s)" %
            (mount, info.get("fstype")))
    attempts = [["umount", mount], ["umount", "-f", mount]]
    if allow_lazy:
        attempts.append(["umount", "-l", mount])
    for index, command in enumerate(attempts):
        try:
            result = run(command, timeout=timeout, check=False)
        except RuntimeError as exc:
            log("warning: %s: %s" % (" ".join(command), exc))
            if not is_mounted(mount):
                return
            continue
        if not is_mounted(mount):
            if allow_lazy and index == len(attempts) - 1:
                log("warning: lazy-unmounted %s; old HMDFS state may linger"
                    % mount)
            return
        if result.returncode != 0:
            log("warning: %s returned %d (still mounted)" %
                (" ".join(command), result.returncode))
    if not is_mounted(mount):
        return
    if not allow_lazy:
        die("failed to unmount HMDFS mount %s; lazy umount is disabled "
            "(pass --allow-lazy-umount to override)" % mount)
    die("failed to unmount HMDFS mount: %s" % mount)


def _mount_node(source: str, mount: str, cache: str, timeout: float) -> None:
    mount = posixpath.normpath(mount)
    if not os.path.isdir(source):
        die("HMDFS source directory not found: %s" % source)
    os.makedirs(mount, exist_ok=True)
    os.makedirs(cache, exist_ok=True)
    if is_mounted(mount):
        die("refusing to mount over existing mount: %s" % mount)
    if os.listdir(mount):
        die("mountpoint is not empty and is not mounted: %s" % mount)
    opts = "merge,local_dst=%s,cache_dir=%s" % (mount, cache)
    run(["mount", "-t", "hmdfs", "-o", opts, source, mount], timeout=timeout)
    if not is_mounted(mount):
        die("HMDFS mount point not present after mount: %s" % mount)


def _start_agents(agent_bin: str, mounts: list[str], agent_logs: list[str],
                  cids_str: str, init_ip: str, base_port: int, *,
                  stagger_sec: float = 3.0) -> None:
    node_num = len(mounts)
    for index, (mount, log_file) in enumerate(zip(mounts, agent_logs)):
        parent = os.path.dirname(log_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            os.unlink(log_file)
        except FileNotFoundError:
            pass
        command = [
            agent_bin,
            "node_num=%d" % node_num,
            "init_ip=%s" % init_ip,
            "local_idx=%d" % index,
            "cids=%s" % cids_str,
            "same_ip=1",
            "base_port=%d" % base_port,
            "mount_point=%s" % mount,
            "log_file=%s" % log_file,
        ]
        log("+ " + " ".join(shlex.quote(part) for part in command))
        try:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            die("cannot start HMDFS agent %d: %s" % (index, exc))
        if stagger_sec > 0 and index + 1 < node_num:
            time.sleep(stagger_sec)


def _drop_caches() -> None:
    log("dropping Linux page/dentry/inode caches")
    try:
        with open("/proc/sys/vm/drop_caches", "w", encoding="utf-8") as handle:
            handle.write("3\n")
    except OSError as exc:
        die("failed to drop caches: %s" % exc)


def verify_ready(mounts: list[str], *, agent_pattern: str,
                 cids: list[str], base_port: int,
                 init_ip: str = DEFAULT_INIT_IP,
                 top_name: str = DEFAULT_TOP_NAME,
                 timeout: float = 45.0,
                 settle_sec: float = 0.0,
                 skip_peer_check: bool = False) -> None:
    check_peers = not skip_peer_check
    deadline = time.monotonic() + max(0.0, float(timeout))
    last_errors: list[str] = []
    while True:
        healthy, errors = health(
            mounts, agent_pattern=agent_pattern, cids=cids,
            base_port=base_port, init_ip=init_ip, top_name=top_name,
            check_ports=check_peers, check_peers=check_peers)
        if healthy:
            break
        last_errors = errors
        if time.monotonic() >= deadline:
            die("HMDFS verification failed: %s" % "; ".join(last_errors))
        time.sleep(0.5)
    if settle_sec > 0:
        log("HMDFS peers online; settling %.1fs" % settle_sec)
        time.sleep(settle_sec)
        healthy, errors = health(
            mounts, agent_pattern=agent_pattern, cids=cids,
            base_port=base_port, init_ip=init_ip, top_name=top_name,
            check_ports=check_peers, check_peers=check_peers)
        if not healthy:
            die("HMDFS verification failed after settle: %s" %
                "; ".join(errors))
    log("HMDFS mounts/agents/peers verified")


def count_tree(path: str) -> tuple[int, int]:
    files = 0
    dirs = 0
    for _, dirnames, filenames in os.walk(path):
        dirs += len(dirnames)
        files += len(filenames)
    return files, dirs


def _guard_path(label: str, path: str) -> str:
    if not path:
        die("%s is empty" % label)
    if "<FILL_" in path:
        die("%s still contains a placeholder: %s" % (label, path))
    if not os.path.isabs(path):
        die("%s must be absolute: %s" % (label, path))
    if os.path.normpath(path) == os.path.sep:
        die("%s must not be /" % label)
    if ".." in path.split(os.sep):
        die("%s must not contain '..': %s" % (label, path))
    return os.path.realpath(path)


def _guard_no_symlink_components(label: str, path: str) -> None:
    current = "/"
    for part in path.lstrip("/").split("/"):
        if not part:
            continue
        current = posixpath.join(current, part)
        if os.path.islink(current):
            die("%s contains a symlink component: %s" % (label, current))


def _path_within_posix(parent: str, child: str) -> bool:
    parent_norm = posixpath.normpath(parent).rstrip("/")
    child_norm = posixpath.normpath(child).rstrip("/")
    return child_norm == parent_norm or child_norm.startswith(parent_norm + "/")


def validate_topology_paths(mounts: list[str], sources: list[str],
                            caches: list[str], baselines: list[str],
                            agent_logs: list[str],
                            seed_sources: list[str] | None = None) -> None:
    groups = (
        ("mounts", mounts),
        ("sources", sources),
        ("caches", caches),
        ("baselines", baselines),
        ("agent-logs", agent_logs),
    )
    for label, paths in groups:
        if len(paths) != 3:
            raise ValueError("--%s must contain exactly 3 paths" % label)
        for index, raw in enumerate(paths):
            if not raw or not posixpath.isabs(raw):
                raise ValueError("--%s[%d] must be an absolute path: %r" %
                                 (label, index, raw))
            if "<FILL_" in raw:
                raise ValueError("--%s[%d] still contains a placeholder" %
                                 (label, index))
            if any(ch in raw for ch in "\r\n\0"):
                raise ValueError("--%s[%d] must be a single line" %
                                 (label, index))
            norm = posixpath.normpath(raw)
            if norm == "/" or ".." in raw.split("/"):
                raise ValueError("--%s[%d] must not be / or contain '..': %s" %
                                 (label, index, raw))
        if len({posixpath.normpath(p) for p in paths}) != 3:
            raise ValueError("--%s paths must be distinct" % label)

    disjoint_dirs: list[tuple[str, str]] = []
    for label, paths in (("mount", mounts), ("source", sources),
                         ("cache", caches), ("baseline", baselines)):
        for index, path in enumerate(paths):
            disjoint_dirs.append(("%s[%d]" % (label, index),
                                  posixpath.normpath(path)))
    for i in range(len(disjoint_dirs)):
        label_a, path_a = disjoint_dirs[i]
        for j in range(i + 1, len(disjoint_dirs)):
            label_b, path_b = disjoint_dirs[j]
            if _path_within_posix(path_a, path_b) or \
                    _path_within_posix(path_b, path_a):
                raise ValueError(
                    "%s (%s) and %s (%s) must not contain each other" %
                    (label_a, path_a, label_b, path_b))

    for i, log_path in enumerate(agent_logs):
        norm_log = posixpath.normpath(log_path)
        for label, p in disjoint_dirs:
            if _path_within_posix(p, norm_log) or \
                    _path_within_posix(norm_log, p):
                raise ValueError(
                    "agent-log[%d] (%s) must not overlap %s (%s)" %
                    (i, norm_log, label, p))

    if seed_sources:
        if len(seed_sources) != 3:
            raise ValueError("--seed-sources must contain exactly 3 paths")
        for index, raw in enumerate(seed_sources):
            if not raw or not posixpath.isabs(raw):
                raise ValueError("--seed-sources[%d] must be absolute: %r" %
                                 (index, raw))
            norm = posixpath.normpath(raw)
            if norm == "/" or ".." in raw.split("/"):
                raise ValueError(
                    "--seed-sources[%d] must not be / or contain '..': %s" %
                    (index, raw))
            for label, path in disjoint_dirs:
                if _path_within_posix(path, norm) or \
                        _path_within_posix(norm, path):
                    raise ValueError(
                        "seed-source[%d] (%s) must not overlap %s (%s)" %
                        (index, norm, label, path))


def remount_cluster(
    mounts: list[str], sources: list[str], caches: list[str],
    baselines: list[str], agent_logs: list[str],
    agent_bin: str, agent_pattern: str, cids: list[str],
    *, init_ip: str = DEFAULT_INIT_IP, base_port: int = DEFAULT_BASE_PORT,
    top_name: str = DEFAULT_TOP_NAME,
    restore_from_baseline: bool = False,
    seed_sources: list[str] | None = None,
    drop_caches: bool = True,
    agent_stagger_sec: float = 3.0,
    agent_exit_timeout: float = 10.0,
    mount_timeout: float = 30.0,
    umount_timeout: float = 30.0,
    rsync_timeout: float = 60.0,
    verify_timeout: float = 45.0,
    peer_settle_sec: float = 3.0,
    allow_lazy_umount: bool = False,
    skip_peer_check: bool = False,
) -> None:
    if not os.path.isfile(agent_bin) or not os.access(agent_bin, os.X_OK):
        die("HMDFS agent binary is not executable: %s" % agent_bin)
    for index, (src, base) in enumerate(zip(sources, baselines)):
        _guard_no_symlink_components("source[%d]" % index, src)
        _guard_no_symlink_components("baseline[%d]" % index, base)
        _guard_path("source[%d]" % index, src)
        _guard_path("baseline[%d]" % index, base)
        if not seed_sources and not os.path.isdir(src):
            die("HMDFS source directory not found: %s" % src)
        if restore_from_baseline and not os.path.isdir(base):
            die("HMDFS baseline directory not found: %s" % base)
    if seed_sources:
        for index, seed in enumerate(seed_sources):
            _guard_path("seed-source[%d]" % index, seed)
            if not os.path.isdir(seed):
                die("HMDFS seed source is not a directory: %s" % seed)

    os.chdir("/")
    stop_agents(agent_pattern, exit_timeout=agent_exit_timeout)
    for mount in mounts:
        _umount(mount, umount_timeout, allow_lazy=allow_lazy_umount)

    per_node_counts: list[tuple[int, int]] = []
    if seed_sources:
        run(["sync"], timeout=30)
        total_entries = 0
        for index, (seed, base, src) in enumerate(
                zip(seed_sources, baselines, sources)):
            os.makedirs(base, exist_ok=True)
            os.makedirs(src, exist_ok=True)
            for target in (base, src):
                run([
                    "rsync", "-a", "--numeric-ids", "--delete",
                    "--one-file-system", "--checksum",
                    seed.rstrip(os.sep) + os.sep,
                    target.rstrip(os.sep) + os.sep,
                ], timeout=rsync_timeout)
            base_counts = count_tree(base)
            src_counts = count_tree(src)
            if base_counts != src_counts:
                die("seeded baseline/source mismatch at node %d: "
                    "baseline=%s source=%s" % (index, base_counts, src_counts))
            per_node_counts.append(src_counts)
            total_entries += src_counts[0] + src_counts[1]
            log("seeded HMDFS node %d: files=%d dirs=%d" %
                (index, src_counts[0], src_counts[1]))
        if total_entries <= 0:
            die("seeded HMDFS trees are completely empty across all 3 nodes")
    elif restore_from_baseline:
        run(["sync"], timeout=30)
        for index, (base, src) in enumerate(zip(baselines, sources)):
            run([
                "rsync", "-a", "--numeric-ids", "--delete",
                "--one-file-system", "--checksum",
                base.rstrip(os.sep) + os.sep,
                src.rstrip(os.sep) + os.sep,
            ], timeout=rsync_timeout)
            log("restored HMDFS source[%d] from baseline" % index)

    run(["sync"], timeout=30)
    if drop_caches:
        _drop_caches()

    for source, mount, cache in zip(sources, mounts, caches):
        _mount_node(source, mount, cache, mount_timeout)

    cids_str = ";".join(cids)
    _start_agents(agent_bin, mounts, agent_logs, cids_str, init_ip,
                  base_port, stagger_sec=agent_stagger_sec)
    verify_ready(mounts, agent_pattern=agent_pattern, cids=cids,
                 base_port=base_port, init_ip=init_ip, top_name=top_name,
                 timeout=verify_timeout, settle_sec=peer_settle_sec,
                 skip_peer_check=skip_peer_check)

    if seed_sources and not skip_peer_check:
        expected_min_files = sum(c[0] for c in per_node_counts)
        expected_min_dirs = max((c[1] for c in per_node_counts), default=0)
        deadline = time.monotonic() + max(0.0, float(verify_timeout))
        while True:
            view_counts = [count_tree(os.path.join(m, top_name)) for m in mounts]
            ready = (
                len(set(view_counts)) == 1 and
                view_counts[0][0] + view_counts[0][1] > 0 and
                view_counts[0][0] >= expected_min_files and
                view_counts[0][1] >= expected_min_dirs
            )
            if ready:
                break
            if time.monotonic() >= deadline:
                if view_counts[0][0] + view_counts[0][1] <= 0:
                    die("HMDFS merge_view is empty after seeding: %s" %
                        mounts[0])
                if len(set(view_counts)) != 1:
                    die("HMDFS merge_view counts differ across mounts after "
                        "seeding: %s" % (view_counts,))
                die("HMDFS merge_view appears incomplete after seeding: "
                    "counts=%s expected files>=%d dirs>=%d" %
                    (view_counts, expected_min_files, expected_min_dirs))
            time.sleep(0.5)
        log("all three HMDFS mounts see the seeded merge_view: "
            "files=%d dirs=%d" % view_counts[0])


def dry_run_plan(args: argparse.Namespace) -> None:
    log("dry-run: mounts=%s" % " ".join(args.mounts))
    log("dry-run: sources=%s" % " ".join(args.sources))
    log("dry-run: caches=%s" % " ".join(args.caches))
    log("dry-run: baselines=%s" % " ".join(args.baselines))
    log("dry-run: agent-logs=%s" % " ".join(args.agent_logs))
    log("dry-run: agent-bin=%s pattern=%s init-ip=%s base-port=%d" %
        (args.agent_bin, args.agent_pattern, args.init_ip, args.base_port))
    log("dry-run: cids=%s top-name=%s" % (args.cids, args.top_name))
    if args.remount or args.seed_sources:
        log("dry-run: would stop agents and unmount the three HMDFS mounts")
    if args.seed_sources:
        for i, seed in enumerate(args.seed_sources):
            log("dry-run: would rsync %s/ -> %s/ and %s/" %
                (seed, args.baselines[i], args.sources[i]))
    elif args.restore_from_baseline:
        for i in range(3):
            log("dry-run: would rsync %s/ -> %s/" %
                (args.baselines[i], args.sources[i]))
    if args.remount or args.seed_sources:
        log("dry-run: would mount three HMDFS views, start three local3 "
            "agents, and verify peers")
    if args.check:
        log("dry-run: would verify HMDFS mounts, agents, ports, and peers")
    log("dry-run: no changes made")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prepare/verify the three single-host HMDFS local3 mounts")
    parser.add_argument("--mounts", nargs=3, default=list(DEFAULT_MOUNTS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--sources", nargs=3, default=list(DEFAULT_SOURCES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--caches", nargs=3, default=list(DEFAULT_CACHES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--baselines", nargs=3,
                        default=list(DEFAULT_BASELINES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--agent-logs", nargs=3,
                        default=list(DEFAULT_AGENT_LOGS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--agent-bin", default=DEFAULT_AGENT_BIN)
    parser.add_argument("--agent-pattern", default=DEFAULT_AGENT_PATTERN)
    parser.add_argument("--cids", required=True,
                        help="three semicolon-separated HMDFS CIDs")
    parser.add_argument("--init-ip", default=DEFAULT_INIT_IP)
    parser.add_argument("--base-port", type=int, default=DEFAULT_BASE_PORT)
    parser.add_argument("--top-name", default=DEFAULT_TOP_NAME)
    parser.add_argument("--seed-sources", nargs=3, default=None,
                        metavar=("S0", "S1", "S2"),
                        help="seed each node's baseline and source from 3 dirs")
    parser.add_argument("--restore-from-baseline", action="store_true",
                        help="rsync baselines into sources while unmounted")
    parser.add_argument("--remount", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--wait", action="store_true",
                        help="with --check, poll up to --verify-timeout-sec")
    parser.add_argument("--settle", action="store_true",
                        help="with --check, sleep --peer-settle-sec after ready")
    parser.add_argument("--skip-peer-check", action="store_true")
    parser.add_argument("--drop-caches", dest="drop_caches",
                        action="store_true", default=True)
    parser.add_argument("--no-drop-caches", dest="drop_caches",
                        action="store_false")
    parser.add_argument("--allow-lazy-umount", action="store_true",
                        help="allow umount -l fallback when umount -f "
                             "leaves the mount busy")
    parser.add_argument("--agent-stagger-sec", type=float, default=3.0)
    parser.add_argument("--agent-exit-timeout-sec", type=float, default=10.0)
    parser.add_argument("--mount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--umount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--rsync-timeout-sec", type=float, default=60.0)
    parser.add_argument("--verify-timeout-sec", type=float, default=45.0)
    parser.add_argument("--peer-settle-sec", type=float, default=3.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.top_name or "/" in args.top_name or \
            args.top_name in (".", ".."):
        parser.error("--top-name must be a single path component")
    if args.restore_from_baseline and args.seed_sources:
        parser.error("--restore-from-baseline and --seed-sources are mutually exclusive")
    if args.restore_from_baseline and not args.remount:
        parser.error("--restore-from-baseline requires --remount")
    for label, value, allow_zero in (
        ("--agent-stagger-sec", args.agent_stagger_sec, True),
        ("--agent-exit-timeout-sec", args.agent_exit_timeout_sec, False),
        ("--mount-timeout-sec", args.mount_timeout_sec, False),
        ("--umount-timeout-sec", args.umount_timeout_sec, False),
        ("--rsync-timeout-sec", args.rsync_timeout_sec, False),
        ("--verify-timeout-sec", args.verify_timeout_sec, True),
        ("--peer-settle-sec", args.peer_settle_sec, True),
    ):
        if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
            parser.error("%s must be a valid %s number" %
                         (label, "non-negative" if allow_zero else "positive"))
    try:
        args.cid_list = parse_cids(args.cids, expected=3)
        args.init_ip = validate_init_ip(args.init_ip)
        args.base_port = validate_base_port(args.base_port, node_num=3)
        validate_agent_local3(args.agent_bin, args.agent_pattern)
        validate_topology_paths(
            args.mounts, args.sources, args.caches, args.baselines,
            args.agent_logs, seed_sources=args.seed_sources)
    except ValueError as exc:
        parser.error(str(exc))

    args.mounts = [posixpath.normpath(p) for p in args.mounts]
    args.sources = [posixpath.normpath(p) for p in args.sources]
    args.caches = [posixpath.normpath(p) for p in args.caches]
    args.baselines = [posixpath.normpath(p) for p in args.baselines]
    args.agent_logs = [posixpath.normpath(p) for p in args.agent_logs]
    args.agent_bin = posixpath.normpath(args.agent_bin)
    if args.seed_sources:
        args.seed_sources = [posixpath.normpath(p) for p in args.seed_sources]
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        dry_run_plan(args)
        return 0
    try:
        require_root()
        for command in ("mount", "umount", "rsync", "sync"):
            require_command(command)
        did_remount = False
        if args.remount or args.seed_sources:
            remount_cluster(
                args.mounts, args.sources, args.caches, args.baselines,
                args.agent_logs, args.agent_bin, args.agent_pattern,
                args.cid_list,
                init_ip=args.init_ip,
                base_port=args.base_port,
                top_name=args.top_name,
                restore_from_baseline=args.restore_from_baseline,
                seed_sources=args.seed_sources,
                drop_caches=args.drop_caches,
                agent_stagger_sec=args.agent_stagger_sec,
                agent_exit_timeout=args.agent_exit_timeout_sec,
                mount_timeout=args.mount_timeout_sec,
                umount_timeout=args.umount_timeout_sec,
                rsync_timeout=args.rsync_timeout_sec,
                verify_timeout=args.verify_timeout_sec,
                peer_settle_sec=args.peer_settle_sec,
                allow_lazy_umount=args.allow_lazy_umount,
                skip_peer_check=args.skip_peer_check,
            )
            did_remount = True
        if args.check or not did_remount:
            timeout = args.verify_timeout_sec if args.wait else 0.0
            settle = args.peer_settle_sec if (args.settle and not did_remount) else 0.0
            verify_ready(
                args.mounts,
                agent_pattern=args.agent_pattern,
                cids=args.cid_list,
                base_port=args.base_port,
                init_ip=args.init_ip,
                top_name=args.top_name,
                timeout=timeout,
                settle_sec=settle,
                skip_peer_check=args.skip_peer_check,
            )
        log("setup complete")
    except (RuntimeError, OSError) as exc:
        die(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
