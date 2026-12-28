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
import contextlib
import errno
import hashlib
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
import struct
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows unit tests
    fcntl = None

try:
    import resource
except ImportError:  # pragma: no cover - Windows unit tests
    resource = None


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


def _raise_nofile_limit(target: int = 65536) -> None:
    """Best-effort raise RLIMIT_NOFILE for spawned pvfs2-server daemons."""
    if resource is None:
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        new_hard = hard if hard == resource.RLIM_INFINITY else max(hard, target)
        new_soft = max(soft, target)
        if new_hard != resource.RLIM_INFINITY:
            new_soft = min(new_soft, new_hard)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, new_hard))
        except (OSError, ValueError):
            if hard != resource.RLIM_INFINITY:
                resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, min(target, hard)), hard))
    except (OSError, ValueError):
        pass


def run(command: list[str], *, check: bool = True,
        env: dict[str, str] | None = None,
        stdin: int | None = None,
        stdout: object = None,
        stderr: object = None,
        timeout: float | None = None,
        preexec_fn: object = None) -> subprocess.CompletedProcess:
    rendered = " ".join(shlex.quote(part) for part in command)
    log("+ " + rendered)
    kwargs: dict[str, object] = {
        "check": check,
        "env": env,
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "timeout": timeout,
    }
    if preexec_fn is not None:
        kwargs["preexec_fn"] = preexec_fn
    try:
        return subprocess.run(command, **kwargs)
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


def cluster_meta_path(server_root: str) -> str:
    return posixpath.join(server_root, "cluster_meta.json")


def storage_snapshot_dir(server_root: str) -> str:
    return posixpath.join(server_root, "storage-baseline")


def storage_stamp_path(snapshot_dir: str) -> str:
    return posixpath.join(snapshot_dir, ".snapshot.stamp")


def restore_lock_path(server_root: str) -> str:
    return posixpath.join(server_root, "restore.lock")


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


def _remove_path(path: str) -> None:
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path)


def _atomic_write_text(path: str, content: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def write_cluster_meta(server_root: str, *,
                       mounts: list[str], fifos: list[str],
                       servers: list[str], port: int, fs_name: str,
                       server_bin: str, fuse_bin: str, top_name: str,
                       asan_options: str) -> str:
    path = cluster_meta_path(server_root)
    payload = {
        "version": 1,
        "mounts": list(mounts),
        "fifos": list(fifos),
        "servers": list(servers),
        "port": int(port),
        "fs_name": fs_name,
        "server_root": server_root,
        "server_bin": server_bin,
        "fuse_bin": fuse_bin,
        "top_name": top_name,
        "asan_options": asan_options,
    }
    _atomic_write_text(
        path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path


def load_cluster_meta(server_root: str) -> dict | None:
    path = cluster_meta_path(server_root)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        die("cannot read OrangeFS cluster metadata %s: %s" % (path, exc))
    if not isinstance(data, dict):
        die("OrangeFS cluster metadata is not a JSON object: %s" % path)
    return data


def compute_snapshot_stamp(conf_text: str, top_name: str,
                           baseline_dir: str) -> str:
    """Deterministic fingerprint of server conf + top_name + baseline tree."""
    hasher = hashlib.sha256()
    hasher.update(b"orangefs-storage-snapshot-v1\n")
    hasher.update(conf_text.encode("utf-8"))
    hasher.update(b"\n---top---\n")
    hasher.update(top_name.encode("utf-8"))
    hasher.update(b"\n---baseline---\n")
    base = os.path.abspath(baseline_dir)
    for root, dirs, files in os.walk(base, followlinks=False):
        dirs.sort()
        files.sort()
        rel_root = os.path.relpath(root, base).replace(os.sep, "/")
        if rel_root != ".":
            st = os.lstat(root)
            hasher.update(
                ("D %s %o\n" % (rel_root, stat.S_IMODE(st.st_mode)))
                .encode("utf-8", "surrogateescape"))
        # os.walk(followlinks=False) places symlinks-to-directories into dirs;
        # hash them explicitly and prune them so they are neither ignored nor
        # recursed into.
        kept_dirs: list[str] = []
        for name in dirs:
            full = os.path.join(root, name)
            rel = name if rel_root == "." else ("%s/%s" % (rel_root, name))
            if os.path.islink(full):
                st = os.lstat(full)
                target = os.readlink(full)
                entry = "L %s %o %s\n" % (
                    rel, stat.S_IMODE(st.st_mode), target)
                hasher.update(entry.encode("utf-8", "surrogateescape"))
            else:
                kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in files:
            full = os.path.join(root, name)
            rel = name if rel_root == "." else ("%s/%s" % (rel_root, name))
            st = os.lstat(full)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                entry = "L %s %o %s\n" % (rel, mode, target)
            else:
                entry = "F %s %o %d %d\n" % (
                    rel, mode, st.st_size, st.st_mtime_ns)
            hasher.update(entry.encode("utf-8", "surrogateescape"))
    return "v1:" + hasher.hexdigest()


@contextlib.contextmanager
def acquire_restore_lock(server_root: str, *, timeout_sec: float = 30.0):
    """Hold an exclusive flock while offline Trove restore is running."""
    os.makedirs(server_root, exist_ok=True)
    path = restore_lock_path(server_root)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    locked = False
    try:
        if fcntl is not None:
            deadline = time.monotonic() + max(0.0, timeout_sec)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    pass
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                if time.monotonic() >= deadline:
                    die("timed out waiting %.1fs for OrangeFS restore lock: %s"
                        % (timeout_sec, path))
                time.sleep(0.05)
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, ("%d\n" % os.getpid()).encode("ascii"))
        except OSError:
            pass
        yield path
    finally:
        if fcntl is not None and locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def is_restore_in_progress(server_root: str) -> bool:
    """Return True iff another process currently holds server_root/restore.lock."""
    if fcntl is None:
        return False
    path = restore_lock_path(server_root)
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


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


def _stop_pids(pids: list[int], label: str, timeout_sec: float = 10.0, *,
               allow_sigkill: bool = True) -> bool:
    alive = sorted({p for p in pids if p > 0 and p != os.getpid()})
    if not alive:
        return True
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
            return True
        time.sleep(0.1)
    remaining = [pid for pid in alive if _pid_alive(pid)]
    if not remaining:
        return True
    if not allow_sigkill:
        log("ERROR: %s PIDs did not exit cleanly on SIGTERM: %s" %
            (label, remaining))
        return False
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        remaining = [pid for pid in remaining if _pid_alive(pid)]
        if not remaining:
            return False
        time.sleep(0.1)
    remaining = [pid for pid in remaining if _pid_alive(pid)]
    if remaining:
        log("WARNING: %s PIDs still alive after SIGKILL: %s" %
            (label, remaining))
    return False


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


def stop_servers(conf_path: str, servers: list[str] | None = None, *,
                 strict: bool = False) -> None:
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
    clean = _stop_pids(
        pids, "pvfs2-server", timeout_sec=15.0, allow_sigkill=not strict)
    if strict and not clean:
        die("pvfs2-server did not exit cleanly on SIGTERM; refusing to snapshot")


def start_servers(servers: list[str], port: int, fs_name: str,
                  server_root: str, server_bin: str,
                  *, asan_options: str, enable_ucov: bool = True) -> str:
    """Start the 3 pvfs2-server instances on existing Trove storage (no -f)."""
    conf = server_conf_path(server_root)
    if not os.path.isfile(conf):
        die("OrangeFS server config missing: %s" % conf)
    logs_dir = posixpath.join(server_root, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    srv_env = dict(os.environ)
    srv_env.pop("UCOV_ROLE", None)
    srv_env.pop("UCOV_SPEC_FIFO", None)
    srv_env.pop("UCOV_SPEC_SHMS", None)
    srv_env["ASAN_OPTIONS"] = asan_options
    if enable_ucov:
        srv_env["UCOV_ROLE"] = "server"

    for idx, ip in enumerate(servers):
        start_log = posixpath.join(logs_dir, "s%d-start.log" % idx)
        with open(start_log, "ab") as log_handle:
            run([server_bin, "-a", ip, conf],
                env=srv_env, stdin=subprocess.DEVNULL,
                stdout=log_handle, stderr=subprocess.STDOUT, timeout=30,
                preexec_fn=_raise_nofile_limit if resource is not None else None)
    for ip in servers:
        if not _wait_tcp_port(ip, port, timeout_sec=15.0):
            die("pvfs2-server %s:%d did not start listening" % (ip, port))
    return conf


def format_and_start_servers(servers: list[str], port: int, fs_name: str,
                             server_root: str, server_bin: str,
                             *, asan_options: str,
                             enable_ucov: bool = True) -> str:
    conf = server_conf_path(server_root)
    os.makedirs(server_root, exist_ok=True)
    os.makedirs(posixpath.join(server_root, "logs"), exist_ok=True)
    for data_dir, meta_dir, _ in server_storage_dirs(server_root):
        for path in (data_dir, meta_dir):
            if os.path.lexists(path):
                _remove_path(path)
            os.makedirs(path, exist_ok=True)

    conf_text = render_server_conf(servers, port, fs_name, server_root)
    _atomic_write_text(conf, conf_text)

    # Do NOT set UCOV_ROLE=server for the one-shot `-f` storage format pass,
    # otherwise formatting consumes server shmids from /root/areas before the
    # long-lived server daemons start.
    fmt_env = dict(os.environ)
    fmt_env.pop("UCOV_ROLE", None)
    fmt_env.pop("UCOV_SPEC_FIFO", None)
    fmt_env.pop("UCOV_SPEC_SHMS", None)
    fmt_env["ASAN_OPTIONS"] = asan_options

    logs_dir = posixpath.join(server_root, "logs")
    for idx, ip in enumerate(servers):
        start_log = posixpath.join(logs_dir, "s%d-start.log" % idx)
        with open(start_log, "ab") as log_handle:
            run([server_bin, "-f", "-a", ip, conf],
                env=fmt_env, stdin=subprocess.DEVNULL,
                stdout=log_handle, stderr=subprocess.STDOUT, timeout=30)
    return start_servers(servers, port, fs_name, server_root, server_bin,
                         asan_options=asan_options, enable_ucov=enable_ucov)


def _drain_fifo_nonblock(fd: int) -> None:
    while True:
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                if exc.errno == errno.EINTR:
                    continue
                return
            raise
        if not data:
            return


def refill_server_ucov_areas(pool: dict, *, settle_sec: float = 0.05,
                             areas_fifo: str = AREAS_FIFO,
                             collect_fifo: str = COLLECT_FIFO) -> None:
    """Reset /root/areas to the exact 210 unique server shmids while servers are down.

    Drains collect_fifo FIRST so UcovServer._drain cannot keep forwarding
    queued shmids, then sleeps settle_sec for at most one in-flight write to
    settle before draining both FIFOs and writing the exact unique pool.
    """
    fd_collect = os.open(collect_fifo, os.O_RDWR | os.O_NONBLOCK)
    fd_areas = os.open(areas_fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        _drain_fifo_nonblock(fd_collect)
        if settle_sec > 0:
            time.sleep(settle_sec)
        _drain_fifo_nonblock(fd_collect)
        _drain_fifo_nonblock(fd_areas)
        payload = b"".join(struct.pack("i", int(s)) for s in pool["server"])
        view = memoryview(payload)
        while view:
            try:
                written = os.write(fd_areas, view)
            except BlockingIOError:
                time.sleep(0.001)
                continue
            except InterruptedError:
                continue
            if written <= 0:
                die("short write while refilling %s" % areas_fifo)
            view = view[written:]
    finally:
        for fd in (fd_collect, fd_areas):
            try:
                os.close(fd)
            except OSError:
                pass


def build_storage_snapshot(servers: list[str], port: int, fs_name: str,
                           server_root: str, server_bin: str, fuse_bin: str,
                           top_name: str, baseline_dir: str, pool: dict,
                           *, asan_options: str,
                           snapshot_dir: str | None = None) -> str:
    """Format fresh Trove storage, seed TOP once via fast temp mount, stop
    servers cleanly on SIGTERM, and atomically snapshot s0/s1/s2 using
    sparse-preserving cp (LMDB data.mdb files are 512 MiB sparse files)."""
    require_command("rsync")
    require_command("cp")
    if not os.path.isdir(baseline_dir):
        die("OrangeFS baseline directory not found: %s" % baseline_dir)
    snap_dir = posixpath.normpath(
        snapshot_dir or storage_snapshot_dir(server_root))
    conf_text = render_server_conf(servers, port, fs_name, server_root)
    stamp = compute_snapshot_stamp(conf_text, top_name, baseline_dir)

    seed_mnt = posixpath.join(server_root, "seed-mnt")
    servers_started = False
    try:
        # Mark started before format_and_start_servers so partial startup
        # (e.g. servers 0/1 up, server 2 failed) is still torn down on error.
        # Leave UCOV_ROLE unset for temporary seeding servers so they never
        # touch /root/areas or /root/areas-collect.
        servers_started = True
        conf = format_and_start_servers(
            servers, port, fs_name, server_root, server_bin,
            asan_options=asan_options, enable_ucov=False)

        if is_mounted(seed_mnt):
            unmount_client(seed_mnt)
        if os.path.lexists(seed_mnt):
            _remove_path(seed_mnt)
        os.makedirs(seed_mnt, exist_ok=True)

        # Single-client one-time seed mount: -o fs_spec=... keeps ncache enabled
        # so initial population finishes quickly. Real fuzzing mounts use
        # PVFS2TAB_FILE (0ms acache/ncache). UCOV_ROLE is unset (client role)
        # and UCOV_SPEC_SHMS is supplied so libucov never touches /root/areas.
        seed_env = dict(os.environ)
        seed_env.pop("UCOV_ROLE", None)
        seed_env["UCOV_SPEC_SHMS"] = ",".join(str(x) for x in pool["client"])
        seed_env["ASAN_OPTIONS"] = asan_options
        logs_dir = posixpath.join(server_root, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        seed_log = posixpath.join(logs_dir, "seed-mount.log")
        fs_spec = "fs_spec=tcp://%s:%d/%s" % (servers[0], port, fs_name)
        try:
            with open(seed_log, "ab") as log_handle:
                run([fuse_bin, seed_mnt, "-o", fs_spec],
                    env=seed_env, stdin=subprocess.DEVNULL,
                    stdout=log_handle, stderr=subprocess.STDOUT, timeout=30)
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if is_orangefs_mount_info(mountinfo_exact(seed_mnt), fs_name):
                    break
                time.sleep(0.1)
            else:
                die("temporary OrangeFS seed mount did not become active: %s" %
                    seed_mnt)

            seed_top = posixpath.join(seed_mnt, top_name)
            os.makedirs(seed_top, exist_ok=True)
            run(["rsync", "-a", "--numeric-ids", "--delete", "--one-file-system",
                 baseline_dir.rstrip("/") + "/", seed_top.rstrip("/") + "/"],
                stdin=subprocess.DEVNULL, timeout=180)
            run(["sync"], stdin=subprocess.DEVNULL, timeout=30)
        finally:
            if is_mounted(seed_mnt):
                unmount_client(seed_mnt)
            seed_pids = fuse_processes_by_mount([seed_mnt]).get(seed_mnt, [])
            if seed_pids:
                _stop_pids(seed_pids, "pvfs2fuse(seed)", timeout_sec=10.0)
            if not is_mounted(seed_mnt) and os.path.lexists(seed_mnt):
                try:
                    _remove_path(seed_mnt)
                except OSError:
                    pass

        # Strictly require clean SIGTERM exit before snapshotting LMDB/BDB.
        stop_servers(conf, servers=servers, strict=True)
        servers_started = False
        run(["sync"], stdin=subprocess.DEVNULL, timeout=30)
    except BaseException:
        if servers_started:
            try:
                stop_servers(
                    server_conf_path(server_root),
                    servers=servers, strict=False)
            except BaseException:
                pass
        raise

    tmp_snap = "%s.tmp.%d" % (snap_dir, os.getpid())
    old_snap = "%s.old.%d" % (snap_dir, os.getpid())
    if os.path.lexists(tmp_snap):
        _remove_path(tmp_snap)
    if os.path.lexists(old_snap):
        _remove_path(old_snap)
    os.makedirs(tmp_snap, exist_ok=True)
    moved_old = False
    swapped = False
    try:
        for idx in range(3):
            src_s = posixpath.join(server_root, "s%d" % idx)
            dst_s = posixpath.join(tmp_snap, "s%d" % idx)
            os.makedirs(dst_s, exist_ok=True)
            run(["cp", "-a", "--sparse=always",
                 posixpath.join(src_s, "."), dst_s],
                stdin=subprocess.DEVNULL, timeout=60)
        _atomic_write_text(storage_stamp_path(tmp_snap), stamp + "\n")
        run(["sync"], stdin=subprocess.DEVNULL, timeout=30)
        if os.path.lexists(snap_dir):
            os.rename(snap_dir, old_snap)
            moved_old = True
        os.rename(tmp_snap, snap_dir)
        swapped = True
    except BaseException:
        if moved_old and not swapped and \
                not os.path.lexists(snap_dir) and os.path.lexists(old_snap):
            try:
                os.rename(old_snap, snap_dir)
            except OSError:
                pass
        if os.path.lexists(tmp_snap):
            try:
                _remove_path(tmp_snap)
            except OSError:
                pass
        raise
    if moved_old and os.path.lexists(old_snap):
        try:
            _remove_path(old_snap)
        except OSError:
            pass

    log("built OrangeFS Trove storage snapshot at %s (%s)" % (snap_dir, stamp))
    return stamp


def _snapshot_valid(snapshot_dir: str, expected_stamp: str) -> bool:
    stamp_file = storage_stamp_path(snapshot_dir)
    if not os.path.isfile(stamp_file):
        return False
    try:
        with open(stamp_file, "r", encoding="utf-8") as handle:
            actual = handle.read().strip()
    except OSError:
        return False
    if actual != expected_stamp:
        return False
    for idx in range(3):
        for sub in ("data", "meta"):
            if not os.path.isdir(
                    posixpath.join(snapshot_dir, "s%d" % idx, sub)):
                return False
    return True


def restore_storage_from_snapshot(server_root: str, snapshot_dir: str, *,
                                  copy_timeout: float | None = 60.0) -> None:
    """Restore s0/s1/s2 Trove directories from the local offline snapshot.

    Uses rm + `cp -a --sparse=always` so 512 MiB sparse LMDB data.mdb files
    never expand into dense zeros and same-second in-place edits are never
    skipped by rsync quick-check.
    """
    require_command("cp")
    snap_dir = posixpath.normpath(snapshot_dir)
    for idx in range(3):
        src_s = posixpath.join(snap_dir, "s%d" % idx)
        dst_s = posixpath.join(server_root, "s%d" % idx)
        if not os.path.isdir(posixpath.join(src_s, "meta")) or \
                not os.path.isdir(posixpath.join(src_s, "data")):
            die("OrangeFS storage snapshot incomplete: %s" % src_s)
        if os.path.lexists(dst_s):
            _remove_path(dst_s)
        os.makedirs(dst_s, exist_ok=True)
        run(["cp", "-a", "--sparse=always",
             posixpath.join(src_s, "."), dst_s],
            stdin=subprocess.DEVNULL, timeout=copy_timeout)
    run(["sync"], stdin=subprocess.DEVNULL, timeout=30)


def _ensure_server_conf_matches(conf_path: str, conf_text: str) -> None:
    try:
        with open(conf_path, "r", encoding="utf-8") as handle:
            existing = handle.read()
    except OSError:
        existing = None
    if existing != conf_text:
        _atomic_write_text(conf_path, conf_text)


def restore_storage_cluster(mounts: list[str], fifos: list[str],
                            servers: list[str], port: int, fs_name: str,
                            server_root: str, server_bin: str, fuse_bin: str,
                            top_name: str, baseline_dir: str, *,
                            asan_options: str,
                            snapshot_dir: str | None = None,
                            rsync_timeout: int = 60) -> str:
    """Fast offline OrangeFS restore: unmount -> stop servers -> local sparse
    cp of Trove snapshot (building it once if missing/stale) -> refill
    /root/areas -> start servers -> remount clients -> verify."""
    if not os.path.isdir(baseline_dir):
        die("OrangeFS baseline directory not found: %s" % baseline_dir)
    pool = load_pool(fifos, check_fifos=True)
    if not broker_pid_alive():
        die("ucov broker is not running; use --rebootstrap instead")

    snap_dir = posixpath.normpath(
        snapshot_dir or storage_snapshot_dir(server_root))
    conf_text = render_server_conf(servers, port, fs_name, server_root)
    expected_stamp = compute_snapshot_stamp(conf_text, top_name, baseline_dir)
    conf = server_conf_path(server_root)
    copy_timeout: float | None = (
        None if rsync_timeout <= 0 else float(rsync_timeout))

    with acquire_restore_lock(server_root):
        unmount_clients(mounts, fifos)
        stop_servers(conf, servers=servers)

        if _snapshot_valid(snap_dir, expected_stamp):
            log("fast-path OrangeFS restore from snapshot %s" % snap_dir)
            _ensure_server_conf_matches(conf, conf_text)
            restore_storage_from_snapshot(
                server_root, snap_dir, copy_timeout=copy_timeout)
            mode_used = "snapshot"
        else:
            log("OrangeFS snapshot missing or stale; building once at %s" %
                snap_dir)
            build_storage_snapshot(
                servers, port, fs_name, server_root, server_bin, fuse_bin,
                top_name, baseline_dir, pool, asan_options=asan_options,
                snapshot_dir=snap_dir)
            mode_used = "built"

        refill_server_ucov_areas(pool)
        start_servers(servers, port, fs_name, server_root, server_bin,
                      asan_options=asan_options)
        mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                      asan_options=asan_options, server_root=server_root)
        verify_cluster(mounts, fifos, servers, port, fs_name, server_root,
                       top_name, check_ucov=True)
    log("storage restore complete (mode=%s)" % mode_used)
    return mode_used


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
    parser.add_argument("--mounts", nargs=3, default=None)
    parser.add_argument("--fifos", nargs=3, default=None)
    parser.add_argument("--servers", nargs=3, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--fs-name", default=None)
    parser.add_argument("--server-root", default=DEFAULT_SERVER_ROOT)
    parser.add_argument("--server-bin", default=None)
    parser.add_argument("--fuse-bin", default=None)
    parser.add_argument("--top-name", default=None)
    parser.add_argument("--seed-source", default="")
    parser.add_argument("--baseline", default="",
                        help="baseline file tree dir (required with --restore-storage)")
    parser.add_argument("--snapshot-dir", default="",
                        help="optional Trove snapshot directory override")
    parser.add_argument("--rsync-timeout", type=int, default=60)
    parser.add_argument("--asan-options", default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--remount", action="store_true",
                      help="replace the 3 pvfs2fuse clients only")
    mode.add_argument("--rebootstrap", action="store_true",
                      help="full teardown, ucov bootstrap/broker, 3 servers, "
                           "and 3 clients")
    mode.add_argument("--restore-storage", action="store_true",
                      help="fast offline Trove storage snapshot restore "
                           "(unmount, stop servers, local rsync, refill ucov, "
                           "start servers, remount)")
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
    if args.restore_storage and not args.baseline:
        parser.error("--restore-storage requires --baseline")
    if args.baseline and not args.restore_storage:
        parser.error("--baseline requires --restore-storage")
    return args


def _meta_list(meta: dict, key: str, default: list[str]) -> list[str]:
    if key not in meta:
        return list(default)
    val = meta[key]
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        die("cluster_meta.json field %r must be a list of strings" % key)
    return list(val)


def _meta_int(meta: dict, key: str, default: int) -> int:
    if key not in meta:
        return int(default)
    val = meta[key]
    if isinstance(val, bool) or not isinstance(val, int):
        die("cluster_meta.json field %r must be an integer (got %r)" %
            (key, val))
    return val


def _meta_str(meta: dict, key: str, default: str) -> str:
    if key not in meta:
        return str(default)
    val = meta[key]
    if not isinstance(val, str):
        die("cluster_meta.json field %r must be a string (got %r)" %
            (key, val))
    return val


def _resolve_cluster_args(args: argparse.Namespace) -> dict:
    server_root = path_is_absolute("server_root", args.server_root)
    meta = load_cluster_meta(server_root) if args.restore_storage else None
    meta = meta or {}
    return {
        "mounts": list(args.mounts) if args.mounts is not None else _meta_list(meta, "mounts", DEFAULT_MOUNTS),
        "fifos": list(args.fifos) if args.fifos is not None else _meta_list(meta, "fifos", DEFAULT_FIFOS),
        "servers": list(args.servers) if args.servers is not None else _meta_list(meta, "servers", DEFAULT_SERVERS),
        "port": args.port if args.port is not None else _meta_int(meta, "port", DEFAULT_PORT),
        "fs_name": args.fs_name if args.fs_name is not None else _meta_str(meta, "fs_name", DEFAULT_FS_NAME),
        "server_root": server_root,
        "server_bin": args.server_bin if args.server_bin is not None else _meta_str(meta, "server_bin", DEFAULT_SERVER_BIN),
        "fuse_bin": args.fuse_bin if args.fuse_bin is not None else _meta_str(meta, "fuse_bin", DEFAULT_FUSE_BIN),
        "top_name": args.top_name if args.top_name is not None else _meta_str(meta, "top_name", DEFAULT_TOP_NAME),
        "asan_options": args.asan_options if args.asan_options is not None else _meta_str(meta, "asan_options", DEFAULT_ASAN_OPTIONS),
    }


def _safe_realpath_for_mount(mount: str) -> str:
    """Resolve only the parent directory of a FUSE mountpoint without stat-ing it."""
    norm = posixpath.normpath(mount)
    parent = posixpath.dirname(norm)
    base = posixpath.basename(norm)
    return posixpath.join(os.path.realpath(parent), base)


def _validate_snapshot_dir(snapshot_dir: str, server_root: str,
                           mounts: list[str], fifos: list[str],
                           baseline_or_seed: str) -> None:
    if os.path.islink(snapshot_dir):
        die("snapshot_dir must not be a symlink: %s" % snapshot_dir)
    if snapshot_dir == server_root:
        die("snapshot_dir must not equal server_root: %s" % snapshot_dir)
    real_snap = os.path.realpath(snapshot_dir)
    real_srv = os.path.realpath(server_root)
    if real_snap == real_srv:
        die("snapshot_dir resolves to server_root: %s -> %s" %
            (snapshot_dir, real_snap))
    mount_set = set(mounts)
    forbidden = (
        list(mounts) + list(fifos)
        + [POOL_FILE, AREAS_FIFO, COLLECT_FIFO]
        + ([baseline_or_seed] if baseline_or_seed else [])
        + [
            posixpath.join(server_root, "s0"),
            posixpath.join(server_root, "s1"),
            posixpath.join(server_root, "s2"),
            posixpath.join(server_root, "logs"),
            posixpath.join(server_root, "seed-mnt"),
            server_conf_path(server_root),
            cluster_meta_path(server_root),
            restore_lock_path(server_root),
            client_tab_path(server_root, 0),
            client_tab_path(server_root, 1),
            client_tab_path(server_root, 2),
        ]
    )
    for other in forbidden:
        if paths_overlap(snapshot_dir, other):
            die("snapshot_dir %s overlaps %s" % (snapshot_dir, other))
        real_other = (
            _safe_realpath_for_mount(other)
            if other in mount_set else os.path.realpath(other))
        if paths_overlap(real_snap, real_other):
            die("snapshot_dir %s (%s) overlaps %s (%s)" %
                (snapshot_dir, real_snap, other, real_other))


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    cfg = _resolve_cluster_args(args)
    servers = validate_servers(cfg["servers"])
    port = validate_port(cfg["port"])
    fs_name = validate_fs_name(cfg["fs_name"])
    top_name = validate_top_name(cfg["top_name"])
    baseline_arg = args.baseline if args.restore_storage else args.seed_source
    mounts, fifos, server_root, baseline_or_seed = validate_layout(
        cfg["mounts"], cfg["fifos"], cfg["server_root"],
        seed_source=baseline_arg)
    server_bin = path_is_absolute("server_bin", cfg["server_bin"])
    fuse_bin = path_is_absolute("fuse_bin", cfg["fuse_bin"])
    asan_options = cfg["asan_options"]
    snapshot_dir = (path_is_absolute("snapshot_dir", args.snapshot_dir)
                    if args.snapshot_dir else storage_snapshot_dir(server_root))
    if args.snapshot_dir:
        _validate_snapshot_dir(
            snapshot_dir, server_root, mounts, fifos, baseline_or_seed)

    if args.dry_run:
        mode_name = (
            "rebootstrap" if args.rebootstrap else (
                "remount" if args.remount else (
                    "restore-storage" if args.restore_storage else "verify")))
        log("DRY-RUN validated: servers=%s port=%d fs=%s mounts=%s fifos=%s "
            "server_root=%s mode=%s reset_ucov=%s snapshot_dir=%s" % (
                servers, port, fs_name, mounts, fifos, server_root,
                mode_name, args.reset_ucov, snapshot_dir))
        return 0

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        die("must run as root")

    if baseline_or_seed and not os.path.isdir(baseline_or_seed):
        flag = "--baseline" if args.restore_storage else "--seed-source"
        die("%s is not a directory: %s" % (flag, baseline_or_seed))

    try:
        os.chdir("/")
    except OSError:
        pass

    check_ucov_binaries(fuse_bin, server_bin)

    if args.restore_storage:
        restore_storage_cluster(
            mounts, fifos, servers, port, fs_name, server_root,
            server_bin, fuse_bin, top_name, baseline_or_seed,
            asan_options=asan_options, snapshot_dir=snapshot_dir,
            rsync_timeout=int(args.rsync_timeout))
        return 0

    if args.remount:
        _ensure_no_fuzzer_running()
        pool = load_pool(fifos, check_fifos=True)
        if not broker_pid_alive():
            die("ucov broker is not running; use --rebootstrap instead")
        unmount_clients(mounts, fifos)
        mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                      asan_options=asan_options,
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
        write_cluster_meta(
            server_root, mounts=mounts, fifos=fifos, servers=servers,
            port=port, fs_name=fs_name, server_bin=server_bin,
            fuse_bin=fuse_bin, top_name=top_name, asan_options=asan_options)
        if baseline_or_seed:
            build_storage_snapshot(
                servers, port, fs_name, server_root, server_bin, fuse_bin,
                top_name, baseline_or_seed, pool, asan_options=asan_options,
                snapshot_dir=snapshot_dir)
            refill_server_ucov_areas(pool)
            start_servers(servers, port, fs_name, server_root, server_bin,
                          asan_options=asan_options)
            mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                          asan_options=asan_options,
                          server_root=server_root)
        else:
            format_and_start_servers(servers, port, fs_name, server_root,
                                     server_bin, asan_options=asan_options)
            mount_clients(mounts, fifos, servers, port, fs_name, fuse_bin, pool,
                          asan_options=asan_options,
                          server_root=server_root)
            seed_top_dir(mounts, top_name, "")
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
