#!/usr/bin/env python3
"""Setup and recovery helper for the Horcrux single-host OrangeFS experiment.

Single-host topology:
  - 3 local ``pvfs2-server`` instances bound to ``127.0.0.2/3/4:3334`` with
    per-server ``DataStorageSpace``, ``MetadataStorageSpace``, and ``LogFile``,
    splitting metadata and data handle ranges across all 3 servers
    (``DistrDirServersInitial/Max = 3``).
  - 3 independent ``pvfs2fuse`` FUSE mounts (``/mnt/ofsA``, ``/mnt/ofsB``,
    ``/mnt/ofsC``) attached to the same OrangeFS cluster.
  - Horcrux ``libucov`` SysV pool + broker: servers inherit
    ``UCOV_ROLE=server``, while each ``pvfs2fuse`` client unsets ``UCOV_ROLE``
    and receives ``UCOV_SPEC_FIFO`` + ``UCOV_SPEC_SHMS``.

Modes:
  - default: verify-only health check (non-destructive).
  - ``--remount``: replace the 3 ``pvfs2fuse`` clients only; keep the 3
    ``pvfs2-server``s, ucov pool, broker, and live tree intact.
  - ``--rebootstrap``: full teardown + optional ``--reset-ucov`` + broker +
    format/start 3 ``pvfs2-server``s + mount 3 ``pvfs2fuse`` clients + optional
    ``--seed-source`` population.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time


DEFAULT_FS_NAME = "orangefs"
DEFAULT_SERVERS = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
DEFAULT_PORT = 3334
DEFAULT_MOUNTS = ["/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC"]
DEFAULT_FIFOS = [
    "/root/shmID-tid-A",
    "/root/shmID-tid-B",
    "/root/shmID-tid-C",
]
DEFAULT_SERVER_ROOT = "/var/lib/horcrux-orangefs"
DEFAULT_SERVER_BIN = "/opt/orangefs/sbin/pvfs2-server"
DEFAULT_FUSE_BIN = "/opt/orangefs/bin/pvfs2fuse"
DEFAULT_BASELINE = "/home/baseline/orangefs"
DEFAULT_TOP_NAME = "test_dfs_fuzzer"
DEFAULT_ASAN_OPTIONS = (
    "detect_leaks=0:verify_asan_link_order=0:log_path=/root/daemon-log"
)

SERVER_AREAS = 210
CLIENT_AREAS = 16
POOL_FILE = "/root/horcrux-ucov-pool.json"
AREAS_FIFO = "/root/areas"
COLLECT_FIFO = "/root/areas-collect"
BROKER_PID_FILE = "/run/horcrux-ucov-broker.pid"
BROKER_LOG_FILE = "/var/log/horcrux-ucov-broker.log"
ORANGEFS_FSTYPES = ("fuse", "fuse.pvfs2fuse", "fuse.orangefs")
LIBUCOV_MARKERS = ("UCOV_ROLE", "UCOV_SPEC_FIFO", "UCOV_SPEC_SHMS")

# Split the standard pvfs2-genconfig handle spaces evenly across 3 servers.
# RootHandle (1048576) sits in server 0's metadata handle range.
META_HANDLE_RANGES = (
    "3-1537228672809129300",
    "1537228672809129301-3074457345618258600",
    "3074457345618258601-4611686018427387904",
)
DATA_HANDLE_RANGES = (
    "4611686018427387905-6148914691236517204",
    "6148914691236517205-7686143364045646504",
    "7686143364045646505-9223372036854775806",
)


def log(message: str) -> None:
    print("[setup-orangefs] %s" % message, file=sys.stderr, flush=True)


def die(message: str) -> None:
    log("ERROR: %s" % message)
    raise SystemExit(1)


def command_path(command: str) -> str | None:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, command)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def require_command(command: str) -> None:
    if not command_path(command):
        die("required command not found in PATH: %s" % command)


def run(command: list[str], *, check: bool = True,
        env: dict[str, str] | None = None,
        stdin: int | None = None,
        stdout: object = None,
        stderr: object = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    rendered = " ".join(shlex.quote(part) for part in command)
    log("+ " + rendered)
    try:
        return subprocess.run(command, check=check, env=env, stdin=stdin,
                              stdout=stdout, stderr=stderr, timeout=timeout)
    except subprocess.TimeoutExpired:
        if check:
            die("command timed out after %ss: %s" % (timeout, rendered))
        return subprocess.CompletedProcess(command, 124)
    except subprocess.CalledProcessError as exc:
        die("command exited %d: %s" % (exc.returncode, rendered))
    except OSError as exc:
        if check:
            die("command failed (%s): %s" % (exc, rendered))
        return subprocess.CompletedProcess(command, 127)


def capture(command: list[str], *, timeout: float = 30.0) -> str:
    try:
        result = subprocess.run(
            command, check=False, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _unescape_mountinfo(value: str) -> str:
    return (value.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def mountinfo_exact(path: str) -> dict | None:
    """Return the topmost exact entry from /proc/self/mountinfo without stat."""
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


def findmnt_exact(path: str) -> dict | None:
    output = capture(["findmnt", "-M", path, "-no",
                      "TARGET,FSTYPE,SOURCE,OPTIONS"], timeout=10)
    if output:
        parts = output.split(None, 3)
        if len(parts) >= 3 and parts[0] == path:
            return {
                "target": parts[0],
                "fstype": parts[1],
                "source": parts[2],
                "options": parts[3] if len(parts) > 3 else "",
            }
    return mountinfo_exact(path)


def source_fs_name(source: str) -> str:
    if not source.startswith("pvfs2fuse#"):
        return ""
    tail = source[len("pvfs2fuse#"):].rstrip("/")
    if "/" not in tail:
        return ""
    return tail.rsplit("/", 1)[1]


def is_orangefs_mount_info(info: dict | None,
                           fs_name: str | None = None) -> bool:
    if not info:
        return False
    if info.get("fstype") not in ORANGEFS_FSTYPES:
        return False
    source = str(info.get("source") or "")
    if not source.startswith("pvfs2fuse#"):
        return False
    if fs_name is not None and source_fs_name(source) != fs_name:
        return False
    return True


def is_mounted(path: str) -> bool:
    info = mountinfo_exact(path)
    return bool(info and info["target"] == path)


def path_is_absolute(label: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        die("%s must be a non-empty absolute POSIX path" % label)
    if "<FILL_" in value:
        die("%s still contains a <FILL_...> placeholder: %s" % (label, value))
    if not value.startswith("/"):
        die("%s must be an absolute POSIX path: %s" % (label, value))
    norm = posixpath.normpath(value)
    if norm == "/":
        die("%s must not be /" % label)
    return norm


def paths_overlap(a: str, b: str) -> bool:
    a_norm = posixpath.normpath(a)
    b_norm = posixpath.normpath(b)
    return (a_norm == b_norm or
            a_norm.startswith(b_norm.rstrip("/") + "/") or
            b_norm.startswith(a_norm.rstrip("/") + "/"))


def validate_servers(servers: list[str]) -> list[str]:
    if len(servers) != 3:
        die("--servers must contain exactly 3 IPv4 addresses")
    cleaned: list[str] = []
    for raw in servers:
        text = str(raw).strip()
        try:
            addr = ipaddress.IPv4Address(text)
        except ValueError:
            die("invalid IPv4 server address: %r" % (raw,))
        cleaned.append(str(addr))
    if len(set(cleaned)) != 3:
        die("--servers must be 3 distinct IPv4 addresses: %s" % cleaned)
    return cleaned


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or \
            port < 1 or port > 65535:
        die("--port must be an integer in 1..65535 (got %r)" % (port,))
    return port


def validate_fs_name(name: str) -> str:
    if not isinstance(name, str):
        die("--fs-name must be a string (got %r)" % (name,))
    text = name
    if not text or "<FILL_" in text or text.startswith("-") or \
            text in (".", "..") or \
            not re.match(r"^[A-Za-z0-9._-]+$", text):
        die("--fs-name must be a valid filesystem name (got %r)" % (name,))
    return text


def validate_top_name(name: str) -> str:
    if not isinstance(name, str):
        die("--top-name must be a string (got %r)" % (name,))
    text = name
    if not text or "<FILL_" in text or "/" in text or \
            text in (".", "..") or text.startswith("-") or \
            any(ch.isspace() for ch in text):
        die("--top-name must be a single path component (got %r)" % (name,))
    return text


def validate_layout(mounts: list[str], fifos: list[str], server_root: str,
                    *, seed_source: str = "") -> tuple[list[str], list[str], str, str]:
    if len(mounts) != 3:
        die("--mounts must contain exactly 3 paths")
    if len(fifos) != 3:
        die("--fifos must contain exactly 3 paths")
    norm_mounts = [path_is_absolute("mount", m) for m in mounts]
    for m in norm_mounts:
        if any(ch.isspace() for ch in m):
            die("OrangeFS mount path must not contain whitespace: %r" % (m,))
    norm_fifos = [path_is_absolute("fifo", f) for f in fifos]
    norm_root = path_is_absolute("server_root", server_root)
    norm_seed = path_is_absolute("seed_source", seed_source) if seed_source else ""

    if len(set(norm_mounts)) != 3:
        die("--mounts must be 3 distinct paths")
    if len(set(norm_fifos)) != 3:
        die("--fifos must be 3 distinct paths")
    for i in range(len(norm_mounts)):
        for j in range(i + 1, len(norm_mounts)):
            if paths_overlap(norm_mounts[i], norm_mounts[j]):
                die("mounts must not overlap: %s vs %s" %
                    (norm_mounts[i], norm_mounts[j]))
    for i in range(len(norm_fifos)):
        for j in range(i + 1, len(norm_fifos)):
            if paths_overlap(norm_fifos[i], norm_fifos[j]):
                die("fifos must not overlap: %s vs %s" %
                    (norm_fifos[i], norm_fifos[j]))
    reserved = (POOL_FILE, AREAS_FIFO, COLLECT_FIFO)
    disjoint = list(norm_mounts) + [norm_root]
    for m in norm_mounts:
        if paths_overlap(m, norm_root):
            die("mount %s overlaps server_root %s" % (m, norm_root))
        for res in reserved:
            if paths_overlap(m, res):
                die("mount %s overlaps reserved ucov path %s" % (m, res))
    for res in reserved:
        if paths_overlap(norm_root, res):
            die("server_root %s overlaps reserved ucov path %s" %
                (norm_root, res))
    for fifo in norm_fifos:
        for d in disjoint:
            if paths_overlap(fifo, d):
                die("fifo %s overlaps %s" % (fifo, d))
        for res in reserved:
            if paths_overlap(fifo, res):
                die("fifo %s overlaps reserved ucov path %s" % (fifo, res))
    if norm_seed:
        for d in disjoint + list(norm_fifos) + list(reserved):
            if paths_overlap(norm_seed, d):
                die("seed_source %s overlaps %s" % (norm_seed, d))
    return norm_mounts, norm_fifos, norm_root, norm_seed


def server_conf_path(server_root: str) -> str:
    return posixpath.join(server_root, "orangefs-server.conf")


def client_tab_path(server_root: str, index: int) -> str:
    return posixpath.join(server_root, "pvfs2tab-c%d" % index)


def render_pvfs2tab(server_ip: str, port: int, fs_name: str,
                    mount: str) -> str:
    """Render a single-entry pvfs2tab so pvfs2fuse disables acache/ncache."""
    if any(ch.isspace() for ch in mount):
        die("OrangeFS mount path must not contain whitespace: %r" % (mount,))
    return "tcp://%s:%d/%s %s pvfs2 defaults,noauto 0 0\n" % (
        server_ip, port, fs_name, mount)


def server_storage_dirs(server_root: str) -> list[tuple[str, str, str]]:
    """Return [(data_dir, meta_dir, log_file), ...] for servers 0..2."""
    out: list[tuple[str, str, str]] = []
    for idx in range(3):
        out.append((
            posixpath.join(server_root, "s%d" % idx, "data"),
            posixpath.join(server_root, "s%d" % idx, "meta"),
            posixpath.join(server_root, "logs", "s%d.log" % idx),
        ))
    return out


def render_server_conf(servers: list[str], port: int, fs_name: str,
                       server_root: str) -> str:
    """Render a deterministic 3-server single-host orangefs-server.conf."""
    aliases = "\n".join(
        "\tAlias %s tcp://%s:%d" % (ip, ip, port) for ip in servers)
    opts_blocks: list[str] = []
    for ip, (data_dir, meta_dir, log_file) in zip(
            servers, server_storage_dirs(server_root)):
        opts_blocks.append(
            "<ServerOptions>\n"
            "\tServer %s\n"
            "\tDataStorageSpace %s\n"
            "\tMetadataStorageSpace %s\n"
            "\tLogFile %s\n"
            "</ServerOptions>" % (ip, data_dir, meta_dir, log_file))
    meta_ranges = "\n".join(
        "\t\tRange %s %s" % (ip, rng)
        for ip, rng in zip(servers, META_HANDLE_RANGES))
    data_ranges = "\n".join(
        "\t\tRange %s %s" % (ip, rng)
        for ip, rng in zip(servers, DATA_HANDLE_RANGES))
    default_data, default_meta, default_log = server_storage_dirs(server_root)[0]
    return (
        "<Defaults>\n"
        "\tUnexpectedRequests 50\n"
        "\tEventLogging none\n"
        "\tEnableTracing no\n"
        "\tLogStamp datetime\n"
        "\tBMIModules bmi_tcp\n"
        "\tFlowModules flowproto_multiqueue\n"
        "\tPerfUpdateInterval 1000\n"
        "\tServerJobBMITimeoutSecs 30\n"
        "\tServerJobFlowTimeoutSecs 30\n"
        "\tClientJobBMITimeoutSecs 300\n"
        "\tClientJobFlowTimeoutSecs 300\n"
        "\tClientRetryLimit 5\n"
        "\tClientRetryDelayMilliSecs 2000\n"
        "\tPrecreateBatchSize 0,1024,1024,1024,32,1024,0\n"
        "\tPrecreateLowThreshold 0,256,256,256,16,256,0\n"
        "\tDataStorageSpace %s\n"
        "\tMetadataStorageSpace %s\n"
        "\tLogFile %s\n"
        "\tTCPBindSpecific yes\n"
        "\t<Security>\n"
        "\t\tTurnOffTimeouts yes\n"
        "\t</Security>\n"
        "</Defaults>\n\n"
        "<Aliases>\n%s\n</Aliases>\n\n"
        "%s\n\n"
        "<FileSystem>\n"
        "\tName %s\n"
        "\tID 1342675850\n"
        "\tRootHandle 1048576\n"
        "\tFileStuffing yes\n"
        "\tDistrDirServersInitial 3\n"
        "\tDistrDirServersMax 3\n"
        "\tDistrDirSplitSize 100\n"
        "\t<MetaHandleRanges>\n%s\n\t</MetaHandleRanges>\n"
        "\t<DataHandleRanges>\n%s\n\t</DataHandleRanges>\n"
        "\t<StorageHints>\n"
        "\t\tTroveSyncMeta yes\n"
        "\t\tTroveSyncData no\n"
        "\t\tTroveMethod alt-aio\n"
        "\t</StorageHints>\n"
        "</FileSystem>\n"
        % (default_data, default_meta, default_log, aliases,
           "\n\n".join(opts_blocks), fs_name, meta_ranges, data_ranges)
    )


def fuzzer_mounts(mounts: list[str], top_name: str) -> list[str]:
    return [posixpath.join(mount, top_name) for mount in mounts]


# ---------------------------------------------------------------------------
# /proc & libucov inspection helpers (shared with run_orangefs_campaign.py)
# ---------------------------------------------------------------------------
def _proc_read(pid: int, name: str) -> bytes | None:
    try:
        with open("/proc/%d/%s" % (pid, name), "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _proc_environ(pid: int) -> dict[str, str]:
    raw = _proc_read(pid, "environ")
    if not raw:
        return {}
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _proc_cmdline(pid: int) -> list[str]:
    raw = _proc_read(pid, "cmdline")
    if not raw:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _proc_comm(pid: int) -> str:
    raw = _proc_read(pid, "comm")
    if not raw:
        return ""
    return raw.decode("utf-8", "replace").strip()


def _proc_sysv_count(pid: int) -> int:
    raw = _proc_read(pid, "maps")
    if not raw:
        return 0
    return sum(1 for line in raw.splitlines() if b"SYSV" in line)


def _proc_has_libucov(pid: int) -> bool:
    raw = _proc_read(pid, "maps")
    if not raw:
        return False
    return b"libucov" in raw


def fuse_processes_by_fifo() -> dict[str, list[int]]:
    """Map UCOV_SPEC_FIFO -> list of running pvfs2fuse PIDs."""
    result: dict[str, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return result
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if _proc_comm(pid) != "pvfs2fuse":
            continue
        fifo = _proc_environ(pid).get("UCOV_SPEC_FIFO", "")
        if fifo:
            result.setdefault(fifo, []).append(pid)
    return result


def fuse_processes_by_mount(mounts: list[str]) -> dict[str, list[int]]:
    """Map mountpoint -> list of running pvfs2fuse PIDs via cmdline."""
    result: dict[str, list[int]] = {m: [] for m in mounts}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return result
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if _proc_comm(pid) != "pvfs2fuse":
            continue
        argv = _proc_cmdline(pid)
        for mount in mounts:
            if mount in argv:
                result[mount].append(pid)
    return result


def server_processes_by_alias(conf_path: str | None = None) -> dict[str, list[int]]:
    """Map pvfs2-server -a <alias> -> list of PIDs."""
    result: dict[str, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return result
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if _proc_comm(pid) != "pvfs2-server":
            continue
        argv = _proc_cmdline(pid)
        if conf_path and conf_path not in argv:
            continue
        alias = ""
        for idx, token in enumerate(argv):
            if token == "-a" and idx + 1 < len(argv):
                alias = argv[idx + 1]
                break
            if token.startswith("-a") and len(token) > 2:
                alias = token[2:]
                break
        if alias:
            result.setdefault(alias, []).append(pid)
    return result


def broker_pid_alive(pid_file: str = BROKER_PID_FILE) -> bool:
    try:
        with open(pid_file, "r", encoding="utf-8") as handle:
            pid = int(handle.read().strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmd = " ".join(_proc_cmdline(pid))
    return "broker.py" in cmd


def _ldd_libucov_path(binary: str) -> str:
    if not os.path.isfile(binary):
        die("OrangeFS binary not found: %s" % binary)
    require_command("ldd")
    output = capture(["ldd", binary], timeout=15)
    for line in output.splitlines():
        if "libucov" not in line:
            continue
        if "not found" in line:
            die("libucov.so is missing (ldd reports not found) for %s" % binary)
        parts = line.split("=>", 1)
        if len(parts) == 2:
            candidate = parts[1].strip().split()[0]
            if candidate and os.path.isfile(candidate):
                return os.path.realpath(candidate)
    die("binary does not dynamically link libucov.so: %s" % binary)
    return ""


def check_ucov_binaries(fuse_bin: str, server_bin: str) -> str:
    """Verify pvfs2fuse and pvfs2-server resolve Horcrux's libucov.so."""
    fuse_ucov = _ldd_libucov_path(fuse_bin)
    srv_ucov = _ldd_libucov_path(server_bin)
    if fuse_ucov != srv_ucov:
        die("pvfs2fuse (%s) and pvfs2-server (%s) resolve different libucov.so" %
            (fuse_ucov, srv_ucov))
    try:
        with open(fuse_ucov, "rb") as handle:
            blob = handle.read()
    except OSError as exc:
        die("cannot read libucov.so %s: %s" % (fuse_ucov, exc))
    missing = [m for m in LIBUCOV_MARKERS if m.encode("ascii") not in blob]
    if missing:
        die("libucov.so at %s is missing Horcrux markers %s; install "
            "HorcruxSourceCode/native/ucov/libucov.so first" %
            (fuse_ucov, ", ".join(missing)))
    return fuse_ucov


def _pool_ids(pool: dict, key: str, expected: int) -> list[int]:
    raw = pool.get(key)
    if not isinstance(raw, list) or len(raw) != expected:
        die("ucov pool %s list must contain %d ids: %s" %
            (key, expected, POOL_FILE))
    ids: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            die("ucov pool %s list contains a boolean" % key)
        try:
            value = int(item)
        except (TypeError, ValueError):
            die("ucov pool %s list contains a non-integer: %r" % (key, item))
        if value < 0:
            die("ucov pool %s list contains a negative id: %d" % (key, value))
        ids.append(value)
    if len(set(ids)) != expected:
        die("ucov pool %s list contains duplicate ids: %s" % (key, POOL_FILE))
    return ids


def _require_fifo(path: str) -> None:
    try:
        st = os.stat(path)
    except OSError as exc:
        die("ucov FIFO missing (%s): %s" % (path, exc))
    if not stat.S_ISFIFO(st.st_mode):
        die("ucov FIFO path is not a FIFO: %s" % path)


def load_pool(fifos: list[str] | None = None, *,
              check_fifos: bool = False) -> dict:
    if not os.path.isfile(POOL_FILE):
        die("ucov pool not found: %s; run native/ucov/bootstrap.py first" %
            POOL_FILE)
    try:
        with open(POOL_FILE, "r", encoding="utf-8") as handle:
            pool = json.load(handle)
    except (OSError, ValueError) as exc:
        die("cannot read ucov pool %s: %s" % (POOL_FILE, exc))
    if not isinstance(pool, dict):
        die("ucov pool is not a JSON object: %s" % POOL_FILE)
    server_ids = _pool_ids(pool, "server", SERVER_AREAS)
    client_ids = _pool_ids(pool, "client", CLIENT_AREAS)
    if set(server_ids) & set(client_ids):
        die("ucov pool server and client ids overlap")
    stored = pool.get("spec_fifos")
    if fifos is not None:
        norm_expected = [posixpath.normpath(str(p)) for p in fifos]
        norm_stored = (
            [posixpath.normpath(str(p)) for p in stored]
            if isinstance(stored, list) else None)
        if norm_stored != norm_expected:
            die("ucov pool spec_fifos %r do not match %r" % (stored, fifos))
    if check_fifos:
        _require_fifo(AREAS_FIFO)
        _require_fifo(COLLECT_FIFO)
        for path in (fifos if fifos is not None else (stored or [])):
            _require_fifo(str(path))
    return {"server": server_ids, "client": client_ids, "spec_fifos": stored}


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _wait_tcp_port(ip: str, port: int, timeout_sec: float) -> bool:
    deadline = time.monotonic() + max(0.5, timeout_sec)
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            if sock.connect_ex((ip, port)) == 0:
                return True
        except OSError:
            pass
        finally:
            sock.close()
        time.sleep(0.1)
    return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # Treat zombie processes as exited.
    raw = _proc_read(pid, "stat")
    if raw:
        text = raw.decode("utf-8", "replace")
        rparen = text.rfind(")")
        if rparen >= 0:
            fields = text[rparen + 1:].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    return True


def _stop_pids(pids: list[int], label: str, timeout_sec: float = 10.0) -> None:
    alive = sorted({p for p in pids if p > 0 and p != os.getpid()})
    if not alive:
        return
    log("stopping %s PIDs: %s" % (label, alive))
    for pid in alive:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout_sec
    remaining = list(alive)
    while time.monotonic() < deadline:
        remaining = [pid for pid in alive if _pid_alive(pid)]
        if not remaining:
            return
        time.sleep(0.1)
    remaining = [pid for pid in alive if _pid_alive(pid)]
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        remaining = [pid for pid in remaining if _pid_alive(pid)]
        if not remaining:
            return
        time.sleep(0.1)
    remaining = [pid for pid in remaining if _pid_alive(pid)]
    if remaining:
        log("WARNING: %s PIDs still alive after SIGKILL: %s" %
            (label, remaining))


def _broker_pids() -> list[int]:
    pids: list[int] = []
    try:
        with open(BROKER_PID_FILE, "r", encoding="utf-8") as handle:
            pid = int(handle.read().strip())
        if pid > 0 and "broker.py" in " ".join(_proc_cmdline(pid)):
            pids.append(pid)
    except (OSError, ValueError):
        pass
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        argv = _proc_cmdline(pid)
        cmd = " ".join(argv)
        if "broker.py" in cmd and (
                POOL_FILE in cmd or AREAS_FIFO in cmd or
                BROKER_PID_FILE in cmd):
            pids.append(pid)
    return sorted(set(pids))


def stop_broker() -> None:
    pids = _broker_pids()
    if pids:
        _stop_pids(pids, "ucov broker", timeout_sec=5.0)
    try:
        os.unlink(BROKER_PID_FILE)
    except FileNotFoundError:
        pass


def start_broker() -> None:
    stop_broker()
    broker_script = os.path.join(_repo_root(), "native", "ucov", "broker.py")
    if not os.path.isfile(broker_script):
        die("ucov broker script not found: %s" % broker_script)
    os.makedirs(os.path.dirname(BROKER_LOG_FILE), exist_ok=True)
    log_handle = open(BROKER_LOG_FILE, "ab")
    try:
        proc = subprocess.Popen(
            [
                sys.executable, broker_script,
                "--pool-file", POOL_FILE,
                "--areas-fifo", AREAS_FIFO,
                "--collect-fifo", COLLECT_FIFO,
                "--pid-file", BROKER_PID_FILE,
            ],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_handle.close()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            die("ucov broker exited early (rc=%d); inspect %s" %
                (proc.returncode, BROKER_LOG_FILE))
        if broker_pid_alive():
            return
        time.sleep(0.1)
    die("ucov broker failed to start; inspect %s" % BROKER_LOG_FILE)


def run_bootstrap(fifos: list[str], *, reset: bool) -> None:
    script = os.path.join(_repo_root(), "native", "ucov", "bootstrap.py")
    if not os.path.isfile(script):
        die("ucov bootstrap script not found: %s" % script)
    cmd = [sys.executable, script, "--spec-fifos", *fifos]
    if reset:
        cmd.append("--reset")
    run(cmd, stdin=subprocess.DEVNULL, timeout=60)


def unmount_client(mount: str) -> None:
    info = mountinfo_exact(mount)
    if not info:
        return
    if not is_orangefs_mount_info(info, None):
        die("refusing to unmount non-OrangeFS mount at %s: %r" %
            (mount, info))
    for cmd in (
        ["fusermount", "-u", mount],
        ["umount", mount],
        ["umount", "-f", mount],
        ["umount", "-l", mount],
    ):
        if not command_path(cmd[0]):
            continue
        res = run(cmd, check=False, stdin=subprocess.DEVNULL, timeout=20)
        if not is_mounted(mount):
            return
        if res.returncode == 0:
            time.sleep(0.2)
            if not is_mounted(mount):
                return
        else:
            time.sleep(0.2)
    if is_mounted(mount):
        die("failed to unmount OrangeFS client: %s" % mount)


def unmount_clients(mounts: list[str], fifos: list[str]) -> None:
    pids: list[int] = []
    by_fifo = fuse_processes_by_fifo()
    for fifo in fifos:
        pids.extend(by_fifo.get(fifo, []))
    for plist in fuse_processes_by_mount(mounts).values():
        pids.extend(plist)
    # Try clean unmount first, then kill unresponsive pvfs2fuse daemons and
    # retry force/lazy unmount if any mount remains active.
    for mount in mounts:
        info = mountinfo_exact(mount)
        if not info:
            continue
        if not is_orangefs_mount_info(info, None):
            die("refusing to unmount non-OrangeFS mount at %s: %r" %
                (mount, info))
        if command_path("fusermount"):
            run(["fusermount", "-u", mount], check=False,
                stdin=subprocess.DEVNULL, timeout=15)
        if is_mounted(mount) and command_path("umount"):
            run(["umount", mount], check=False,
                stdin=subprocess.DEVNULL, timeout=15)
    if pids:
        _stop_pids(pids, "pvfs2fuse", timeout_sec=10.0)
    for mount in mounts:
        if is_mounted(mount):
            unmount_client(mount)


def mount_clients(mounts: list[str], fifos: list[str], servers: list[str],
                  port: int, fs_name: str, fuse_bin: str,
                  pool: dict, *, asan_options: str,
                  server_root: str = DEFAULT_SERVER_ROOT) -> None:
    shms = ",".join(str(x) for x in pool["client"])
    # Mount via PVFS2TAB_FILE (without -o fs_spec=...) so pvfs2fuse takes its
    # fs_spec == NULL path, which sets ACACHE_TIMEOUT_MSECS=0 and
    # NCACHE_TIMEOUT_MSECS=0 (otherwise OrangeFS defaults keep stale static
    # attrs and name->handle cache entries for 60 seconds).
    mount_opts = "entry_timeout=0,negative_timeout=0,attr_timeout=0"
    for mount in mounts:
        if any(ch.isspace() for ch in mount):
            die("OrangeFS mount path must not contain whitespace: %r" % (mount,))
        if is_mounted(mount):
            die("refusing to overmount active mountpoint: %s" % mount)
        try:
            os.makedirs(mount, exist_ok=True)
            if os.listdir(mount):
                die("refusing to mount onto non-empty directory: %s" % mount)
        except OSError as exc:
            die("cannot inspect mountpoint %s: %s" % (mount, exc))
    logs_dir = posixpath.join(server_root, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    for idx, (mount, fifo) in enumerate(zip(mounts, fifos)):
        tab_path = client_tab_path(server_root, idx)
        with open(tab_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(render_pvfs2tab(servers[0], port, fs_name, mount))
        env = dict(os.environ)
        env.pop("UCOV_ROLE", None)
        env["UCOV_SPEC_FIFO"] = fifo
        env["UCOV_SPEC_SHMS"] = shms
        env["ASAN_OPTIONS"] = asan_options
        env["PVFS2TAB_FILE"] = tab_path
        start_log = posixpath.join(logs_dir, "c%d-start.log" % idx)
        with open(start_log, "ab") as log_handle:
            run([fuse_bin, mount, "-o", mount_opts],
                env=env, stdin=subprocess.DEVNULL,
                stdout=log_handle, stderr=subprocess.STDOUT, timeout=30)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if all(is_orangefs_mount_info(mountinfo_exact(m), fs_name)
               for m in mounts):
            break
        time.sleep(0.1)
    else:
        die("OrangeFS client mounts did not become active in mountinfo")


def stop_servers(conf_path: str, servers: list[str] | None = None) -> None:
    pids: list[int] = []
    for plist in server_processes_by_alias(conf_path).values():
        pids.extend(plist)
    all_servers = server_processes_by_alias(None)
    if servers:
        for ip in servers:
            pids.extend(all_servers.get(ip, []))
    elif not pids:
        for plist in all_servers.values():
            pids.extend(plist)
    _stop_pids(pids, "pvfs2-server", timeout_sec=15.0)


def format_and_start_servers(servers: list[str], port: int, fs_name: str,
                             server_root: str, server_bin: str,
                             *, asan_options: str) -> str:
    conf = server_conf_path(server_root)
    os.makedirs(server_root, exist_ok=True)
    os.makedirs(posixpath.join(server_root, "logs"), exist_ok=True)
    for data_dir, meta_dir, _ in server_storage_dirs(server_root):
        for path in (data_dir, meta_dir):
            if os.path.exists(path):
                shutil.rmtree(path)
            os.makedirs(path, exist_ok=True)

    conf_text = render_server_conf(servers, port, fs_name, server_root)
    with open(conf, "w", encoding="utf-8") as handle:
        handle.write(conf_text)

    # Do NOT set UCOV_ROLE=server for the one-shot `-f` storage format pass,
    # otherwise formatting consumes server shmids from /root/areas before the
    # long-lived server daemons start.
    fmt_env = dict(os.environ)
    fmt_env.pop("UCOV_ROLE", None)
    fmt_env.pop("UCOV_SPEC_FIFO", None)
    fmt_env.pop("UCOV_SPEC_SHMS", None)
    fmt_env["ASAN_OPTIONS"] = asan_options

    srv_env = dict(fmt_env)
    srv_env["UCOV_ROLE"] = "server"

    logs_dir = posixpath.join(server_root, "logs")
    for idx, ip in enumerate(servers):
        start_log = posixpath.join(logs_dir, "s%d-start.log" % idx)
        with open(start_log, "ab") as log_handle:
            run([server_bin, "-f", "-a", ip, conf],
                env=fmt_env, stdin=subprocess.DEVNULL,
                stdout=log_handle, stderr=subprocess.STDOUT, timeout=30)
    for idx, ip in enumerate(servers):
        start_log = posixpath.join(logs_dir, "s%d-start.log" % idx)
        with open(start_log, "ab") as log_handle:
            run([server_bin, "-a", ip, conf],
                env=srv_env, stdin=subprocess.DEVNULL,
                stdout=log_handle, stderr=subprocess.STDOUT, timeout=30)
    for ip in servers:
        if not _wait_tcp_port(ip, port, timeout_sec=15.0):
            die("pvfs2-server %s:%d did not start listening" % (ip, port))
    return conf


def seed_top_dir(mounts: list[str], top_name: str, seed_source: str) -> None:
    top = posixpath.join(mounts[0], top_name)
    os.makedirs(top, exist_ok=True)
    if seed_source:
        require_command("rsync")
        if not os.path.isdir(seed_source):
            die("--seed-source is not a directory: %s" % seed_source)
        run(["rsync", "-a", "--numeric-ids", "--delete",
             seed_source.rstrip("/") + "/", top.rstrip("/") + "/"],
            stdin=subprocess.DEVNULL, timeout=120)
        run(["sync"], stdin=subprocess.DEVNULL, timeout=30)
        expected = sorted(os.listdir(top))
        deadline = time.monotonic() + 5.0
        for peer_mount in mounts[1:]:
            peer_top = posixpath.join(peer_mount, top_name)
            while True:
                try:
                    if os.path.isdir(peer_top) and \
                            sorted(os.listdir(peer_top)) == expected:
                        break
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    die("seeded tree at %s not visible/consistent on %s" %
                        (top, peer_top))
                time.sleep(0.1)


def verify_cluster(mounts: list[str], fifos: list[str], servers: list[str],
                   port: int, fs_name: str, server_root: str,
                   top_name: str, *, check_ucov: bool = True) -> None:
    conf = server_conf_path(server_root)
    if check_ucov:
        pool = load_pool(fifos, check_fifos=True)
        expected_shms = ",".join(str(x) for x in pool["client"])
        if not broker_pid_alive():
            die("ucov broker is not running (%s)" % BROKER_PID_FILE)
    else:
        expected_shms = ""

    for mount in mounts:
        info = mountinfo_exact(mount)
        if not is_orangefs_mount_info(info, fs_name):
            die("mount %s is not an active OrangeFS (%s) pvfs2fuse mount: %r" %
                (mount, fs_name, info))
        top = posixpath.join(mount, top_name)
        try:
            # Trigger a FUSE + server request before inspecting lazy SYSV maps.
            os.stat(mount)
            os.listdir(mount)
        except OSError as exc:
            die("mount %s is unreadable: %s" % (mount, exc))
        if not os.path.isdir(top):
            die("OrangeFS TOP directory missing: %s" % top)
        try:
            os.listdir(top)
        except OSError as exc:
            die("OrangeFS TOP %s is unreadable: %s" % (top, exc))

    srv_map = server_processes_by_alias(conf)
    for ip in servers:
        pids = srv_map.get(ip, [])
        if len(pids) != 1:
            die("expected 1 pvfs2-server for %s (conf=%s), found %s" %
                (ip, conf, pids))
        if not _wait_tcp_port(ip, port, timeout_sec=2.0):
            die("pvfs2-server %s:%d is not listening" % (ip, port))
        if check_ucov:
            pid = pids[0]
            env = _proc_environ(pid)
            if env.get("UCOV_ROLE") != "server":
                die("pvfs2-server pid=%d missing UCOV_ROLE=server" % pid)
            if not _proc_has_libucov(pid):
                die("pvfs2-server pid=%d does not map libucov" % pid)
            deadline = time.monotonic() + 5.0
            while _proc_sysv_count(pid) <= 0:
                if time.monotonic() >= deadline:
                    die("pvfs2-server pid=%d has 0 SYSV ucov areas" % pid)
                try:
                    os.listdir(mounts[0])
                except OSError:
                    pass
                time.sleep(0.1)

    if check_ucov:
        by_fifo = fuse_processes_by_fifo()
        for mount, fifo in zip(mounts, fifos):
            pids = by_fifo.get(fifo, [])
            if len(pids) != 1:
                die("expected 1 pvfs2fuse process for %s (fifo=%s), found %s" %
                    (mount, fifo, pids))
            pid = pids[0]
            argv = _proc_cmdline(pid)
            env = _proc_environ(pid)
            if mount not in argv:
                die("pvfs2fuse pid=%d (fifo=%s) cmdline %r does not match mount %s" %
                    (pid, fifo, argv, mount))
            if not env.get("PVFS2TAB_FILE"):
                die("pvfs2fuse pid=%d missing PVFS2TAB_FILE "
                    "(acache/ncache may still be at 60s default)" % pid)
            if any("fs_spec=" in tok for tok in argv):
                die("pvfs2fuse pid=%d must not use -o fs_spec= "
                    "(use PVFS2TAB_FILE so acache/ncache=0)" % pid)
            joined_argv = ",".join(argv)
            for opt in ("entry_timeout=0", "negative_timeout=0", "attr_timeout=0"):
                if opt not in joined_argv:
                    die("pvfs2fuse pid=%d missing mount option %s in %r" %
                        (pid, opt, argv))
            if env.get("UCOV_ROLE") == "server":
                die("pvfs2fuse pid=%d must not have UCOV_ROLE=server" % pid)
            if env.get("UCOV_SPEC_SHMS") != expected_shms:
                die("pvfs2fuse pid=%d UCOV_SPEC_SHMS mismatch" % pid)
            if not _proc_has_libucov(pid):
                die("pvfs2fuse pid=%d does not map libucov" % pid)
            deadline = time.monotonic() + 5.0
            while True:
                sysv_cnt = _proc_sysv_count(pid)
                if sysv_cnt >= CLIENT_AREAS:
                    break
                if time.monotonic() >= deadline:
                    die("pvfs2fuse pid=%d mapped %d SYSV areas (expected >= %d)" %
                        (pid, sysv_cnt, CLIENT_AREAS))
                try:
                    os.stat(mount)
                except OSError:
                    pass
                time.sleep(0.1)


def _ensure_no_fuzzer_running() -> None:
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        cmd = " ".join(_proc_cmdline(pid))
        if "dfsFuzzer.py" in cmd and (
                "--dfs-type orangefs" in cmd or "--dfs-type=orangefs" in cmd):
            die("refusing setup while dfsFuzzer.py (orangefs) is running (pid=%d)" % pid)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Single-host 3-server / 3-client OrangeFS Horcrux setup")
    parser.add_argument("--mounts", nargs=3, default=list(DEFAULT_MOUNTS))
    parser.add_argument("--fifos", nargs=3, default=list(DEFAULT_FIFOS))
    parser.add_argument("--servers", nargs=3, default=list(DEFAULT_SERVERS))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--fs-name", default=DEFAULT_FS_NAME)
    parser.add_argument("--server-root", default=DEFAULT_SERVER_ROOT)
    parser.add_argument("--server-bin", default=DEFAULT_SERVER_BIN)
    parser.add_argument("--fuse-bin", default=DEFAULT_FUSE_BIN)
    parser.add_argument("--top-name", default=DEFAULT_TOP_NAME)
    parser.add_argument("--seed-source", default="")
    parser.add_argument("--asan-options", default=DEFAULT_ASAN_OPTIONS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--remount", action="store_true",
                      help="replace the 3 pvfs2fuse clients only")
    mode.add_argument("--rebootstrap", action="store_true",
                      help="full teardown, ucov bootstrap/broker, 3 servers, "
                           "and 3 clients")
    parser.add_argument("--reset-ucov", action="store_true",
                        help="pass --reset to native/ucov/bootstrap.py "
                             "(only with --rebootstrap)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate arguments and print plan without "
                             "modifying the host")
    args = parser.parse_args(argv)
    if args.reset_ucov and not args.rebootstrap:
        parser.error("--reset-ucov requires --rebootstrap")
    if args.seed_source and not args.rebootstrap:
        parser.error("--seed-source requires --rebootstrap")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    servers = validate_servers(args.servers)
    port = validate_port(args.port)
    fs_name = validate_fs_name(args.fs_name)
    top_name = validate_top_name(args.top_name)
    mounts, fifos, server_root, seed_source = validate_layout(
        args.mounts, args.fifos, args.server_root,
        seed_source=args.seed_source)
    server_bin = path_is_absolute("server_bin", args.server_bin)
    fuse_bin = path_is_absolute("fuse_bin", args.fuse_bin)

    if args.dry_run:
        log("DRY-RUN validated: servers=%s port=%d fs=%s mounts=%s fifos=%s "
            "server_root=%s mode=%s reset_ucov=%s" % (
                servers, port, fs_name, mounts, fifos, server_root,
                "rebootstrap" if args.rebootstrap else (
                    "remount" if args.remount else "verify"),
                args.reset_ucov))
        return 0

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        die("must run as root")

    if seed_source and not os.path.isdir(seed_source):
        die("--seed-source is not a directory: %s" % seed_source)

    try:
        os.chdir("/")
    except OSError:
        pass

    check_ucov_binaries(fuse_bin, server_bin)

    if args.remount:
        _ensure_no_fuzzer_running()
        pool = load_pool(fifos, check_fifos=True)
        if not broker_pid_alive():
            die("ucov broker is not running; use --rebootstrap instead")
        unmount_clients(mounts, fifos)
        mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                      asan_options=args.asan_options,
                      server_root=server_root)
        verify_cluster(mounts, fifos, servers, port, fs_name, server_root,
                       top_name, check_ucov=True)
        log("remount complete")
        return 0

    if args.rebootstrap:
        _ensure_no_fuzzer_running()
        unmount_clients(mounts, fifos)
        stop_servers(server_conf_path(server_root), servers=servers)
        stop_broker()
        run_bootstrap(fifos, reset=bool(args.reset_ucov))
        pool = load_pool(fifos, check_fifos=True)
        start_broker()
        format_and_start_servers(servers, port, fs_name, server_root,
                                 server_bin, asan_options=args.asan_options)
        mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                      asan_options=args.asan_options,
                      server_root=server_root)
        seed_top_dir(mounts, top_name, seed_source)
        verify_cluster(mounts, fifos, servers, port, fs_name, server_root,
                       top_name, check_ucov=True)
        log("rebootstrap complete; fuzzer mounts: %s" %
            " ".join(fuzzer_mounts(mounts, top_name)))
        return 0

    verify_cluster(mounts, fifos, servers, port, fs_name, server_root,
                   top_name, check_ucov=True)
    log("verify passed; fuzzer mounts: %s" %
        " ".join(fuzzer_mounts(mounts, top_name)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
