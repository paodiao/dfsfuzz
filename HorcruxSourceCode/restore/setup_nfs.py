#!/usr/bin/env python3
"""Prepare/verify the three independent NFSv4 clients.

This is the NFS equivalent of ``setup_glusterfs.py --remount`` for the
single-host NFS topology:

    1 nfsd + 1 export + 3 NFSv4 clients
    127.0.0.2/3/4 with UTS hostnames nfsA/nfsB/nfsC

The script never restarts nfsd by default.  ``restore_nfs.sh`` owns the
server-side export restore; this script only checks/mounts the clients and
can seed the export TOP + baseline for a fresh campaign.

The NFS campaign creates a fresh mount generation only for recovery.  Normal
1-hour segments leave the existing clients in place.
"""
from __future__ import annotations

import argparse
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import time

DEFAULT_MOUNTS = ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"]
DEFAULT_SERVER_IPS = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
DEFAULT_HOSTNAMES = ["nfsA", "nfsB", "nfsC"]
DEFAULT_MOUNT_OPTS = "vers=4.2,timeo=1,retrans=1,soft"
DEFAULT_TOP_NAME = "test_dfs_fuzzer"
NFS_FSTYPES = ("nfs", "nfs4")


def log(message: str) -> None:
    print("[setup-nfs] %s" % message, file=sys.stderr, flush=True)


def die(message: str) -> None:
    log("ERROR: %s" % message)
    raise SystemExit(1)


def require_root() -> None:
    if os.geteuid() != 0:
        die("setup_nfs.py must run as root")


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


def capture(command: list[str], *, timeout: float = 10.0) -> str:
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
    """Return the topmost exact /proc/self/mountinfo entry for ``path``.

    This does not stat the path, so it is safe for a dead/hung NFS mount.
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


def nfsd_threads() -> int:
    try:
        with open("/proc/fs/nfsd/threads", "r", encoding="utf-8") as handle:
            return int(handle.read().strip() or "0")
    except (OSError, ValueError):
        return 0


def nfsfs_servers_text() -> str:
    try:
        with open("/proc/fs/nfsfs/servers", "r", encoding="utf-8",
                  errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def nfsd_client_names() -> list[str]:
    names: list[str] = []
    root = "/proc/fs/nfsd/clients"
    try:
        entries = os.listdir(root)
    except OSError:
        return names
    for entry in entries:
        info = os.path.join(root, entry, "info")
        try:
            with open(info, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        match = re.search(r"^name:\s*(.+)$", text, re.MULTILINE)
        if match:
            names.append(match.group(1).strip())
    return names


def export_visible(export_top: str) -> bool:
    text = capture(["exportfs", "-v"])
    if not text:
        return False
    canonical = os.path.realpath(export_top)
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        path = os.path.realpath(fields[0].strip('"'))
        trimmed = path.rstrip("/\\")
        if canonical == trimmed or canonical.startswith(trimmed + os.sep) or \
                canonical.startswith(trimmed + "/"):
            return True
    return False


def _mount_error(mount: str, ip: str) -> str:
    mount = posixpath.normpath(mount)
    info = mountinfo_exact(mount)
    if not info or info.get("target") != mount:
        return "%s is not an exact mount entry" % mount
    if info.get("fstype") not in NFS_FSTYPES:
        return "%s is not an NFS mount (fstype=%s)" % (
            mount, info.get("fstype"))
    source = str(info.get("source") or "")
    options = str(info.get("options") or "")
    if ip not in source and ip not in options:
        return "%s does not identify server %s (source=%s)" % (
            mount, ip, source)
    return ""


def health(mounts: list[str], server_ips: list[str], *,
           export_top: str = "", check_clients: bool = False,
           check_export: bool = False, hostnames: list[str] | None = None
           ) -> tuple[bool, list[str]]:
    """Fast NFS liveness check; never stats a possibly hung mount."""
    errors: list[str] = []
    if len(mounts) != len(server_ips):
        return False, ["mount and server-ip counts differ"]
    if nfsd_threads() <= 0:
        errors.append("nfsd has no running threads")
    if export_top and check_export and not export_visible(export_top):
        errors.append("export is not visible in exportfs: %s" % export_top)
    for mount, ip in zip(mounts, server_ips):
        error = _mount_error(mount, ip)
        if error:
            errors.append(error)
    if check_clients:
        servers = nfsfs_servers_text()
        for ip in server_ips:
            if ip not in servers:
                errors.append("/proc/fs/nfsfs/servers has no %s" % ip)
        names = nfsd_client_names()
        if len(names) < len(mounts):
            errors.append("nfsd client table has %d entries, expected %d" %
                          (len(names), len(mounts)))
        if hostnames:
            for host in hostnames:
                if not any(host in name for name in names):
                    errors.append("nfsd client table has no %s" % host)
    return not errors, errors


def _umount(mount: str, timeout: float, *, allow_lazy: bool = False) -> None:
    mount = posixpath.normpath(mount)
    info = mountinfo_exact(mount)
    if not info or info.get("target") != mount:
        return
    if info.get("fstype") not in NFS_FSTYPES:
        die("refusing to unmount non-NFS mount %s (fstype=%s)" %
            (mount, info.get("fstype")))
    attempts = [["umount", "-f", mount]]
    if allow_lazy:
        attempts.append(["umount", "-l", mount])
    for index, command in enumerate(attempts):
        try:
            result = run(command, timeout=timeout, check=False)
        except RuntimeError as exc:
            log("warning: %s: %s" % (command[0], exc))
            if not is_mounted(mount):
                return
            continue
        if not is_mounted(mount):
            if index:
                log("warning: lazy-unmounted %s; old NFS state may linger"
                    % mount)
            return
        if result.returncode != 0:
            log("warning: %s returned %d (still mounted)" %
                (command[0], result.returncode))
    if not is_mounted(mount):
        return
    if not allow_lazy:
        die("failed to unmount NFS mount %s; lazy umount is disabled "
            "(pass --allow-lazy-umount to override)" % mount)
    die("failed to unmount NFS mount: %s" % mount)


def _mount_client(mount: str, ip: str, hostname: str, opts: str,
                  timeout: float) -> None:
    mount = posixpath.normpath(mount)
    if not os.path.isdir(mount):
        os.makedirs(mount, exist_ok=True)
    if is_mounted(mount):
        die("refusing to mount over existing mount: %s" % mount)
    if os.listdir(mount):
        die("mountpoint is not empty and is not mounted: %s" % mount)
    script = "hostname %s; exec mount -t nfs -o %s %s:/ %s" % (
        shlex.quote(hostname), shlex.quote(opts), shlex.quote(ip),
        shlex.quote(mount))
    run(["unshare", "--uts", "sh", "-c", script], timeout=timeout)


def _verify(mounts: list[str], ips: list[str], hostnames: list[str],
            export_top: str, timeout: float) -> None:
    deadline = time.monotonic() + max(0.0, timeout)
    last_errors: list[str] = []
    while True:
        healthy, errors = health(
            mounts, ips, export_top=export_top, check_clients=True,
            check_export=True, hostnames=hostnames)
        if healthy:
            return
        last_errors = errors
        if time.monotonic() >= deadline:
            die("NFS client verification failed: %s" % "; ".join(errors))
        time.sleep(0.5)


def remount_clients(mounts: list[str], ips: list[str],
                    hostnames: list[str], mount_opts: str,
                    export_top: str, *, mount_timeout: float = 30.0,
                    umount_timeout: float = 30.0,
                    verify_timeout: float = 15.0,
                    allow_lazy_umount: bool = False) -> None:
    if len(set(mounts)) != len(mounts):
        die("mount paths must be distinct")
    if len(set(ips)) != len(ips):
        die("server IPs must be distinct")
    if len(set(hostnames)) != len(hostnames):
        die("hostnames must be distinct")
    if nfsd_threads() <= 0:
        die("nfsd has no running threads")
    if not export_visible(export_top):
        die("NFS export is not visible: %s" % export_top)
    os.chdir("/")
    for mount in mounts:
        _umount(mount, umount_timeout, allow_lazy=allow_lazy_umount)
    for mount, ip, hostname in zip(mounts, ips, hostnames):
        _mount_client(mount, ip, hostname, mount_opts, mount_timeout)
    _verify(mounts, ips, hostnames, export_top, verify_timeout)
    log("NFS clients remounted and verified")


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
    if not os.path.isabs(path):
        die("%s must be absolute: %s" % (label, path))
    if os.path.normpath(path) == "/":
        die("%s must not be /" % label)
    if ".." in path.split(os.sep):
        die("%s must not contain '..': %s" % (label, path))
    return os.path.realpath(path)


def _path_within(parent: str, child: str) -> bool:
    parent = os.path.realpath(parent)
    child = os.path.realpath(child)
    if parent == child:
        return True
    return child.startswith(parent.rstrip(os.sep) + os.sep)


def seed_tree(export_top: str, baseline: str, top_name: str,
              seed_source: str, mounts: list[str], ips: list[str],
              hostnames: list[str], *, timeout: float = 90.0) -> None:
    source = _guard_path("seed source", seed_source)
    export_top = _guard_path("export TOP", export_top)
    baseline = _guard_path("baseline", baseline)
    if not os.path.isdir(source):
        die("seed source is not a directory: %s" % source)
    if _path_within(export_top, baseline) or \
            _path_within(baseline, export_top):
        die("export TOP and baseline must not contain each other")
    if _path_within(export_top, source) or _path_within(source, export_top):
        die("seed source and export TOP must not contain each other")
    if _path_within(baseline, source) or _path_within(source, baseline):
        die("seed source and baseline must not contain each other")
    for mount in mounts:
        if _path_within(mount, source) or _path_within(source, mount):
            die("seed source must be outside NFS mounts (mount=%s)" % mount)
    if top_name and top_name not in export_top:
        die("export TOP does not contain top marker %r: %s" %
            (top_name, export_top))
    os.makedirs(export_top, exist_ok=True)
    os.makedirs(baseline, exist_ok=True)
    for target in (export_top, baseline):
        run(["rsync", "-a", "--numeric-ids", "--delete",
             source.rstrip(os.sep) + os.sep, target.rstrip(os.sep) + os.sep],
            timeout=timeout)
    run(["sync"], timeout=30)
    expected = count_tree(export_top)
    log("seeded NFS export TOP %s: files=%d dirs=%d" %
        (export_top, expected[0], expected[1]))
    baseline_counts = count_tree(baseline)
    if baseline_counts != expected:
        die("baseline counts differ from export TOP: baseline=%s top=%s" %
            (baseline_counts, expected))
    for mount, ip, hostname in zip(mounts, ips, hostnames):
        error = _mount_error(mount, ip)
        if error:
            die("cannot verify seeded client %s: %s" % (mount, error))
        current = count_tree(os.path.join(mount, top_name))
        if current != expected:
            die("client %s tree differs: %s expected %s" %
                (mount, current, expected))
    log("all three NFS clients see the seeded tree")


def _check_or_die(mounts: list[str], ips: list[str], hostnames: list[str],
                  export_top: str) -> None:
    healthy, errors = health(
        mounts, ips, export_top=export_top, check_clients=True,
        check_export=True, hostnames=hostnames)
    if not healthy:
        die("NFS health check failed: %s" % "; ".join(errors))
    log("NFS nfsd/export/clients healthy")


def dry_run_plan(args: argparse.Namespace) -> None:
    log("dry-run: mounts=%s" % " ".join(args.mounts))
    log("dry-run: server-ips=%s" % " ".join(args.server_ips))
    log("dry-run: hostnames=%s" % " ".join(args.hostnames))
    log("dry-run: mount-opts=%s" % args.mount_opts)
    log("dry-run: export-top=%s" % args.export_top)
    log("dry-run: baseline=%s" % args.baseline)
    if args.remount:
        log("dry-run: would unmount and remount the three NFS clients")
    if args.seed_source:
        log("dry-run: would rsync %s/ -> %s/ and %s/" %
            (args.seed_source, args.export_top, args.baseline))
    log("dry-run: no changes made")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prepare/verify the three single-host NFSv4 clients")
    parser.add_argument("--mounts", nargs=3, default=list(DEFAULT_MOUNTS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--server-ips", nargs=3,
                        default=list(DEFAULT_SERVER_IPS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--hostnames", nargs=3,
                        default=list(DEFAULT_HOSTNAMES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--mount-opts", default=DEFAULT_MOUNT_OPTS)
    parser.add_argument("--export-top", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--top-name", default=DEFAULT_TOP_NAME)
    parser.add_argument("--seed-source", default="")
    parser.add_argument("--remount", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--skip-clientid-check", action="store_true")
    parser.add_argument("--allow-lazy-umount", action="store_true",
                        help="allow umount -l fallback when umount -f "
                             "leaves the mount busy")
    parser.add_argument("--mount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--umount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--verify-timeout-sec", type=float, default=15.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.top_name or "/" in args.top_name or \
            args.top_name in (".", ".."):
        parser.error("--top-name must be a single path component")
    if len(set(args.mounts)) != 3:
        parser.error("--mounts must contain three distinct paths")
    if len(set(args.server_ips)) != 3:
        parser.error("--server-ips must contain three distinct addresses")
    if len(set(args.hostnames)) != 3:
        parser.error("--hostnames must contain three distinct names")
    if not args.mount_opts or any(ch in args.mount_opts for ch in "\r\n\0"):
        parser.error("--mount-opts must be one non-empty line")
    if args.mount_timeout_sec <= 0 or args.umount_timeout_sec <= 0 or \
            args.verify_timeout_sec < 0:
        parser.error("timeouts must be positive (verify may be zero)")
    args.mounts = [posixpath.normpath(path) for path in args.mounts]
    args.export_top = posixpath.normpath(args.export_top)
    args.baseline = posixpath.normpath(args.baseline)
    if not args.dry_run:
        _guard_path("export TOP", args.export_top)
        _guard_path("baseline", args.baseline)
    if args.top_name not in args.export_top:
        parser.error("--export-top must contain --top-name %r" %
                     args.top_name)
    if args.seed_source:
        args.seed_source = posixpath.normpath(args.seed_source)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        dry_run_plan(args)
        return 0
    try:
        require_root()
        for command in ("unshare", "hostname", "mount", "umount",
                        "findmnt", "rsync", "exportfs", "sync"):
            require_command(command)
        if args.remount:
            remount_clients(
                args.mounts, args.server_ips, args.hostnames,
                args.mount_opts, args.export_top,
                mount_timeout=args.mount_timeout_sec,
                umount_timeout=args.umount_timeout_sec,
                verify_timeout=args.verify_timeout_sec,
                allow_lazy_umount=args.allow_lazy_umount)
        if args.seed_source:
            seed_tree(args.export_top, args.baseline, args.top_name,
                      args.seed_source, args.mounts, args.server_ips,
                      args.hostnames, timeout=90.0)
        if args.check or (not args.remount and not args.seed_source):
            if args.skip_clientid_check:
                healthy, errors = health(
                    args.mounts, args.server_ips, export_top=args.export_top,
                    check_export=True, check_clients=False)
                if not healthy:
                    die("NFS health check failed: %s" % "; ".join(errors))
            else:
                _check_or_die(args.mounts, args.server_ips, args.hostnames,
                              args.export_top)
        log("setup complete")
    except (RuntimeError, OSError) as exc:
        die(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
