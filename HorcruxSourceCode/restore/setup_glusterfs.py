#!/usr/bin/env python3
"""One-time setup for the Horcrux single-host GlusterFS experiment.

This script prepares the three FUSE mounts used by the fuzzer.  It is not
part of the per-round restore path: normal restore only clears and rsyncs
the first TOP, and must never remount the clients.

Run it as root on the GlusterFS VM.  The volume and its bricks are expected
to exist already; this script does not create or delete a volume.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shlex
import signal
import stat
import subprocess
import sys
import time


DEFAULT_VOLUME = "horcrux-test-volume"
DEFAULT_MOUNTS = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
DEFAULT_FIFOS = [
    "/root/shmID-tid-A",
    "/root/shmID-tid-B",
    "/root/shmID-tid-C",
]
DEFAULT_BASELINE = "/home/baseline/glusterfs"
DEFAULT_TOP_NAME = "test_dfs_fuzzer"
SERVER_AREAS = 210
CLIENT_AREAS = 16
POOL_FILE = "/root/horcrux-ucov-pool.json"
AREAS_FIFO = "/root/areas"
COLLECT_FIFO = "/root/areas-collect"
BROKER_PID_FILE = "/run/horcrux-ucov-broker.pid"
BROKER_LOG_FILE = "/var/log/horcrux-ucov-broker.log"
GLUSTER_FSTYPES = ("fuse.glusterfs", "glusterfs")
LIBUCOV_MARKERS = ("UCOV_ROLE", "UCOV_SPEC_FIFO", "UCOV_SPEC_SHMS")


def log(message: str) -> None:
    print("[setup-glusterfs] %s" % message, file=sys.stderr, flush=True)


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
        stdin: int | None = None,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    log("+ " + " ".join(shlex.quote(part) for part in command))
    return subprocess.run(command, check=check, stdin=stdin, timeout=timeout)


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


def capture_merged(command: list[str], *, timeout: float = 30.0) -> str:
    try:
        result = subprocess.run(
            command, check=False, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (result.stdout or "").strip()


def findmnt_info(path: str) -> dict | None:
    output = capture(["findmnt", "-T", path, "-no",
                      "TARGET,FSTYPE,SOURCE,OPTIONS"], timeout=10)
    if not output:
        return None
    parts = output.split(None, 3)
    if len(parts) < 3:
        return None
    return {
        "target": parts[0],
        "fstype": parts[1],
        "source": parts[2],
        "options": parts[3] if len(parts) > 3 else "",
    }


def _unescape_mountinfo(value: str) -> str:
    # /proc/self/mountinfo escapes space, tab, newline and backslash.
    return (value.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def mountinfo_exact(path: str) -> dict | None:
    """Return the topmost exact entry from /proc/self/mountinfo.

    Unlike ``findmnt -M/-T`` this does not resolve or stat the path, so it is
    safe for a periodic liveness check even when a FUSE mount is dead or
    hung.  If a mountpoint is overmounted, the last entry is the visible one.
    """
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


def _mountinfo_entry(path: str) -> dict | None:
    return mountinfo_exact(path)


def findmnt_exact(path: str) -> dict | None:
    """Return the exact mount entry, never a parent mount.

    ``findmnt -T`` resolves a missing mountpoint to its parent.  A dead FUSE
    mount can also make the userspace helper fail, so try the exact
    ``-M`` form and finally /proc/self/mountinfo.
    """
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
    info = findmnt_info(path)
    if info and info["target"] == path:
        return info
    return mountinfo_exact(path)


def is_mounted(path: str) -> bool:
    info = findmnt_exact(path)
    return bool(info and info["target"] == path)


def source_volume(source: str) -> str:
    if ":" not in source:
        return source.strip("/")
    return source.rsplit(":", 1)[1].strip("/")


def is_within(parent: str, child: str) -> bool:
    parent = os.path.realpath(parent)
    child = os.path.realpath(child)
    if child == parent:
        return True
    return child.startswith(parent.rstrip(os.sep) + os.sep)


def path_is_absolute(label: str, value: str) -> None:
    # The setup script targets Linux; use POSIX path semantics even when
    # running a dry-run on a non-Linux workstation.
    if not value.startswith("/"):
        die("%s must be an absolute POSIX path: %s" % (label, value))
    if value == "/":
        die("%s must not be /" % label)


def fuzzer_mounts(mounts: list[str], top_name: str) -> list[str]:
    return [posixpath.join(mount, top_name) for mount in mounts]


def _pool_ids(pool: dict, key: str, expected: int) -> list[int]:
    raw = pool.get(key)
    if not isinstance(raw, list) or len(raw) != expected:
        die("ucov pool %s list must contain %d ids: %s" %
            (key, expected, POOL_FILE))
    ids: list[int] = []
    for item in raw:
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


def load_pool(fifos: list[str] | None = None) -> dict:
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
    stored = pool.get("spec_fifos")
    if not isinstance(stored, list):
        die("ucov pool has no spec_fifos list: %s" % POOL_FILE)
    if fifos is not None:
        stored_norm = [posixpath.normpath(str(path)) for path in stored]
        fifo_norm = [posixpath.normpath(path) for path in fifos]
        if stored_norm != fifo_norm:
            die("--fifos do not match the bootstrap pool: pool=%s requested=%s"
                % (stored_norm, fifo_norm))
    _pool_ids(pool, "server", SERVER_AREAS)
    _pool_ids(pool, "client", CLIENT_AREAS)
    return pool


def client_shms(pool: dict) -> str:
    return ",".join(str(shmid)
                    for shmid in _pool_ids(pool, "client", CLIENT_AREAS))


def check_pool(fifos: list[str]) -> dict:
    pool = load_pool(fifos)
    for path in [AREAS_FIFO, COLLECT_FIFO] + list(fifos):
        try:
            mode = os.stat(path).st_mode
        except OSError as exc:
            die("ucov FIFO missing: %s (%s)" % (path, exc))
        if not stat.S_ISFIFO(mode):
            die("ucov path is not a FIFO: %s" % path)
    return pool


def ldd_libucov_path(output: str) -> str | None:
    for line in output.splitlines():
        line = line.strip()
        if "libucov.so" not in line or "=>" not in line:
            continue
        value = line.split("=>", 1)[1].strip()
        if value.startswith("not found"):
            return "not found"
        path = value.split(" (", 1)[0].strip()
        if path:
            return path
    return None


def libucov_missing_markers(path: str) -> list[str]:
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        die("cannot read resolved libucov %s: %s" % (path, exc))
    return [marker for marker in LIBUCOV_MARKERS
            if marker.encode("ascii") not in data]


def check_ucov_binaries() -> None:
    """Reject stock/EIFuzz-original ucov before tearing down the setup.

    ``check_server_ucov`` runs after the restart and only checks that the
    bricks mapped some file named libucov.  The EIFuzz-original library also
    passes that check but ignores ``UCOV_ROLE``/``UCOV_SPEC_FIFO``.  Resolve
    the library used by the FUSE and brick binaries first, and require the
    Horcrux markers (including ``UCOV_SPEC_SHMS``) before unmounting or
    stopping glusterd.
    """
    require_command("ldd")
    resolved: dict[str, str] = {}
    for name in ("glusterfs", "glusterfsd"):
        binary = command_path(name)
        if not binary:
            die("required command not found: %s; install the instrumented "
                "GlusterFS build or add its sbin directory to PATH" % name)
        output = capture_merged(["ldd", binary])
        lib = ldd_libucov_path(output)
        if lib is None:
            die("%s is not linked with libucov; use the instrumented "
                "GlusterFS build" % binary)
        if lib == "not found":
            die("%s needs libucov.so but it is not resolvable; deploy the "
                "Horcrux libucov and run ldconfig" % binary)
        path = os.path.realpath(lib)
        if not os.path.isfile(path):
            die("%s resolves libucov to missing file %s" % (binary, path))
        resolved[name] = path

    paths = sorted(set(resolved.values()))
    if len(paths) != 1:
        detail = ", ".join("%s=%s" % (name, path)
                           for name, path in sorted(resolved.items()))
        die("glusterfs and glusterfsd resolve different libucov copies: %s"
            % detail)

    lib = paths[0]
    missing = libucov_missing_markers(lib)
    if missing:
        die("libucov %s is missing Horcrux markers %s; install "
            "HorcruxSourceCode/native/ucov/libucov.so before --rebootstrap"
            % (lib, ", ".join(missing)))
    log("ucov preflight ok: %s" % lib)


def is_service_active(name: str, timeout: float = 30.0) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", name],
            check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def service_environment(name: str) -> str:
    return capture(["systemctl", "show", name, "-p", "Environment"])


def wait_service(name: str, active: bool, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_service_active(name) == active:
            return
        time.sleep(1.0)
    state = "active" if active else "inactive"
    die("service %s did not become %s" % (name, state))


def running_brick_pids() -> list[int]:
    pids: list[int] = []
    for pid_text in capture(["pgrep", "-f", "glusterfsd"]).split():
        if not pid_text.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid_text, "rb") as handle:
                cmdline = handle.read()
        except OSError:
            continue
        if b"--brick-name" in cmdline:
            pids.append(int(pid_text))
    return pids


def running_glusterfsd_pids() -> list[int]:
    pids: list[int] = []
    for name in ("glusterfsd", "glustershd"):
        pids.extend(int(pid) for pid in
                    capture(["pgrep", "-x", name]).split()
                    if pid.isdigit())
    return sorted(set(pids))


def running_fuse_client_pids(fifos: list[str]) -> list[int]:
    mapping = fuse_processes_by_fifo()
    return sorted({pid for fifo in fifos for pid in mapping.get(fifo, [])})


def wait_no_fuse_clients(fifos: list[str], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not running_fuse_client_pids(fifos):
            return
        time.sleep(1.0)
    die("configured glusterfs FUSE client processes are still running; "
        "unmount them before re-bootstrapping the ucov pool")


def wait_for_no_glusterfsd(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if not running_glusterfsd_pids():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def stop_leftover_glusterfsd(wait_timeout: float = 30.0,
                             term_timeout: float = 10.0,
                             kill_timeout: float = 5.0) -> None:
    if wait_for_no_glusterfsd(wait_timeout):
        return
    log("warning: glusterfsd/glustershd still running; sending TERM")
    # glustershd may be an independent systemd unit; stop it first so it is
    # not respawned while we signal the remaining processes.
    try:
        subprocess.run(
            ["systemctl", "stop", "glustershd"],
            check=False, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("warning: systemctl stop glustershd failed: %s" % exc)
    run(["pkill", "-TERM", "-x", "glustershd"], check=False)
    run(["pkill", "-TERM", "-x", "glusterfsd"], check=False)
    if wait_for_no_glusterfsd(term_timeout):
        return
    log("warning: glusterfsd/glustershd still running; sending KILL")
    run(["pkill", "-KILL", "-x", "glustershd"], check=False)
    run(["pkill", "-KILL", "-x", "glusterfsd"], check=False)
    if wait_for_no_glusterfsd(kill_timeout):
        return
    die("glusterfsd/brick/shd processes are still running; stop them "
        "before re-bootstrapping the ucov pool")


def fuzzer_running() -> bool:
    try:
        result = subprocess.run(
            ["pgrep", "-f", "dfsFuzzer.py"], check=False, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except subprocess.TimeoutExpired:
        log("warning: pgrep timed out; assuming dfsFuzzer.py is running")
        return True
    except OSError:
        return False
    return bool((result.stdout or "").strip())


def broker_path() -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "native", "ucov", "broker.py")


def proc_cmdline(pid: int) -> bytes:
    with open("/proc/%d/cmdline" % pid, "rb") as handle:
        return handle.read()


def _is_broker_pid(pid: int) -> bool:
    try:
        cmdline = proc_cmdline(pid)
        if b"broker.py" not in cmdline or b"--pid-file" not in cmdline:
            return False
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def broker_pids() -> list[int]:
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    pids: list[int] = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if _is_broker_pid(pid):
            pids.append(pid)
    return sorted(set(pids))


def broker_pid(pid_file: str = BROKER_PID_FILE) -> int | None:
    try:
        with open(pid_file, "r", encoding="ascii") as handle:
            pid = int(handle.read().strip())
    except (OSError, ValueError):
        pid = 0
    if pid > 0 and _is_broker_pid(pid):
        return pid
    pids = broker_pids()
    if len(pids) == 1:
        return pids[0]
    return None


def tail_file(path: str, lines: int = 20) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.readlines()
    except OSError:
        return ""
    return "".join(content[-lines:]).strip()


def stop_broker(pid_file: str = BROKER_PID_FILE) -> None:
    pids = set(broker_pids())
    pid = broker_pid(pid_file)
    if pid:
        pids.add(pid)
    if not pids:
        try:
            os.unlink(pid_file)
        except FileNotFoundError:
            pass
        return
    for pid in sorted(pids):
        log("stopping ucov broker %d" % pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not any(_is_broker_pid(pid) for pid in pids):
            break
        time.sleep(0.1)
    for pid in sorted(pids):
        if not _is_broker_pid(pid):
            continue
        log("warning: ucov broker %d did not stop; sending KILL" % pid)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    time.sleep(0.2)
    try:
        os.unlink(pid_file)
    except FileNotFoundError:
        pass


def start_broker(pid_file: str = BROKER_PID_FILE) -> int:
    pids = broker_pids()
    if len(pids) > 1:
        die("multiple ucov brokers are running: %s" %
            ", ".join(str(pid) for pid in pids))
    if pids:
        pid = pids[0]
        log("ucov broker already running: pid %d" % pid)
        return pid
    pid = broker_pid(pid_file)
    if pid:
        log("ucov broker already running: pid %d" % pid)
        return pid
    broker = broker_path()
    if not os.path.isfile(broker):
        die("ucov broker helper not found: %s" % broker)
    try:
        os.unlink(pid_file)
    except FileNotFoundError:
        pass
    log("+ start ucov broker %s" % broker)
    try:
        log_handle = open(BROKER_LOG_FILE, "ab", buffering=0)
    except OSError as exc:
        die("cannot open ucov broker log %s: %s" % (BROKER_LOG_FILE, exc))
    try:
        process = subprocess.Popen(
            [sys.executable, broker,
             "--pool-file", POOL_FILE,
             "--areas-fifo", AREAS_FIFO,
             "--collect-fifo", COLLECT_FIFO,
             "--pid-file", pid_file],
            stdout=log_handle, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, close_fds=True,
            start_new_session=True)
    except OSError as exc:
        die("cannot start ucov broker: %s" % exc)
    finally:
        log_handle.close()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pid = broker_pid(pid_file)
        if pid:
            log("ucov broker started: pid %d" % pid)
            return pid
        if process.poll() is not None:
            detail = tail_file(BROKER_LOG_FILE)
            die("ucov broker exited with status %s%s" %
                (process.returncode, (": " + detail) if detail else ""))
        time.sleep(0.05)
    die("ucov broker did not become ready; see %s" % BROKER_LOG_FILE)


def ensure_broker(pid_file: str = BROKER_PID_FILE) -> int:
    pid = broker_pid(pid_file)
    if pid:
        return pid
    log("warning: ucov broker is not running; starting it now")
    return start_broker(pid_file)


def prepare_mountpoint(mount: str) -> None:
    if os.path.isdir(mount):
        if not is_mounted(mount) and os.listdir(mount):
            die("mountpoint is not empty and is not mounted: %s" % mount)
        return
    if os.path.exists(mount):
        die("mount path is not a directory: %s" % mount)
    run(["mkdir", "-p", mount])


def validate_mountpoints(mounts: list[str]) -> None:
    for mount in mounts:
        if is_mounted(mount):
            continue
        if os.path.isdir(mount) and os.listdir(mount):
            die("mountpoint is not empty and is not mounted: %s" % mount)
        if os.path.exists(mount) and not os.path.isdir(mount):
            die("mount path is not a directory: %s" % mount)


def unmount_glusterfs(mount: str, *, volume: str | None = None,
                      allow_dead: bool = False) -> None:
    info = findmnt_exact(mount)
    if not info or info["target"] != mount:
        # Only an exact target is a mountpoint we may unmount.
        return
    source = info.get("source", "")
    options = info.get("options", "")
    actual_volume = source_volume(source) if source else ""
    if info["fstype"] not in GLUSTER_FSTYPES:
        if not allow_dead:
            die("refusing to unmount non-GlusterFS mount: %s (%s)" %
                (mount, info["fstype"]))
        # A dead FUSE mount may report an empty/unknown fstype.  Allow it
        # only when the exact entry still identifies our Gluster volume.
        if volume:
            if actual_volume != volume and not (
                    "glusterfs" in source or "glusterfs" in options):
                die("refusing to unmount %s: volume %r != %r" %
                    (mount, actual_volume, volume))
        elif not ("glusterfs" in source or "glusterfs" in options):
            die("refusing to unmount non-GlusterFS mount: %s (%s)" %
                (mount, info["fstype"]))
    elif volume and actual_volume != volume:
        die("refusing to unmount %s: volume %r != %r" %
            (mount, actual_volume, volume))

    def try_umount(args: list[str]) -> None:
        try:
            run(args, check=False, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log("warning: %s did not finish: %s" %
                (" ".join(shlex.quote(part) for part in args), exc))

    try_umount(["umount", mount])
    if is_mounted(mount):
        try_umount(["umount", "-f", mount])
    if is_mounted(mount):
        try_umount(["umount", "-l", mount])
    if is_mounted(mount):
        die("failed to unmount GlusterFS mount: %s" % mount)


def force_stop_fuse_clients(fifos: list[str], timeout: float = 10.0) -> bool:
    """Terminate only FUSE clients that carry our per-mount ucov FIFO."""
    pids = running_fuse_client_pids(fifos)
    if not pids:
        return True
    log("warning: forcing FUSE client exit: %s" %
        ", ".join(str(pid) for pid in pids))
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not running_fuse_client_pids(fifos):
            return True
        time.sleep(0.1)
    for pid in running_fuse_client_pids(fifos):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not running_fuse_client_pids(fifos):
            return True
        time.sleep(0.1)
    return not running_fuse_client_pids(fifos)


def volume_info(volume: str, timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = capture(["gluster", "volume", "info", volume])
        if info:
            return info
        time.sleep(1.0)
    die("GlusterFS volume not found or glusterd not ready: %s" % volume)


def validate_volume(volume: str) -> None:
    info = volume_info(volume)
    if not re.search(r"^Type:\s*Replicate\s*$", info, re.MULTILINE):
        die("volume %s is not a Replicate volume" % volume)
    if not re.search(r"^Number of Bricks:\s*1\s*x\s*3(?:\s*=\s*3)?\s*$",
                     info, re.MULTILINE):
        die("volume %s is not 1 x 3 replica 3" % volume)


def ensure_volume_started(volume: str) -> None:
    info = volume_info(volume)
    started = bool(re.search(r"^Status:\s*Started\s*$", info, re.MULTILINE))
    if not started:
        run(["gluster", "volume", "start", volume, "force"])
        return
    if wait_for_bricks(volume):
        return
    log("volume %s is started but not all bricks are online; restarting"
        % volume)
    run(["gluster", "volume", "stop", volume, "force",
         "--mode=script"], check=False, stdin=subprocess.DEVNULL)
    run(["gluster", "volume", "start", volume, "force"])


def stop_volume(volume: str) -> None:
    if not is_service_active("glusterd"):
        log("glusterd inactive; skip graceful volume stop")
        return
    log("stopping volume %s before glusterd" % volume)
    try:
        result = subprocess.run(
            ["gluster", "volume", "stop", volume, "force",
             "--mode=script"],
            check=False, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            timeout=60)
    except subprocess.TimeoutExpired as exc:
        detail = exc.stdout or exc.stderr or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        detail = detail.strip()
        log("warning: gluster volume stop timed out after 60s%s" %
            (": " + detail if detail else ""))
        return
    except OSError as exc:
        log("warning: gluster volume stop failed: %s" % exc)
        return
    output = (result.stdout or "").strip()
    if result.returncode == 0:
        log("volume %s stopped" % volume)
    elif ("not started" in output.lower() or
          "not in started" in output.lower() or
          "already stopped" in output.lower()):
        log("volume %s already stopped" % volume)
    else:
        log("warning: gluster volume stop %s failed: %s" % (volume, output))


def brick_pids(volume: str) -> list[int]:
    pids: list[int] = []
    output = capture(["gluster", "volume", "status", volume])
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[0] != "Brick":
            continue
        if parts[4] not in ("Y", "y"):
            continue
        if parts[-1].isdigit():
            pids.append(int(parts[-1]))
    if pids:
        return pids
    # Some GlusterFS versions print a different status table.  Fall back
    # to glusterfsd processes that carry a brick name, not the shd.
    return running_brick_pids()


def wait_for_bricks(volume: str, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if len(set(brick_pids(volume))) == 3:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def check_server_ucov(volume: str) -> None:
    glusterd = [int(pid) for pid in
                capture(["pgrep", "-x", "glusterd"]).split()
                if pid.isdigit()]
    deadline = time.monotonic() + 30.0
    bricks: list[int] = []
    while time.monotonic() < deadline:
        bricks = sorted(set(brick_pids(volume)))
        if len(bricks) == 3:
            break
        time.sleep(1.0)
    if not glusterd:
        die("glusterd process not found")
    if len(bricks) != 3:
        die("volume %s has %d online brick PIDs, expected 3" %
            (volume, len(bricks)))

    shd = [int(pid) for pid in
           capture(["pgrep", "-x", "glustershd"]).split()
           if pid.isdigit()]
    if not shd:
        log("warning: glustershd not running; skipping its "
            "server-role check")

    for pid in sorted(set(glusterd + bricks + shd)):
        try:
            environ = proc_environ(pid)
        except OSError:
            continue
        if b"UCOV_ROLE=server" not in environ:
            die("process %d is missing UCOV_ROLE=server; configure the "
                "glusterd/brick/shd systemd drop-in and restart" % pid)
    for pid in sorted(set(bricks)):
        try:
            maps = proc_maps(pid)
        except OSError:
            continue
        if "libucov" not in maps:
            die("brick process %d is not mapped with libucov; deploy the "
                "instrumented GlusterFS/libucov or set LD_PRELOAD" % pid)
    # glusterd may be a thin controller and need not execute instrumented
    # file operations itself, but the bricks must carry the runtime.
    for pid in sorted(set(glusterd)):
        try:
            maps = proc_maps(pid)
        except OSError:
            continue
        if "libucov" not in maps:
            log("warning: glusterd %d is not mapped with libucov; "
                "brick mappings are authoritative for server coverage" % pid)
    # The self-heal daemon is a server-side process too.  Its role check is
    # mandatory when it is running; its coverage is optional because some
    # images may not instrument shd.
    for pid in sorted(set(shd)):
        try:
            maps = proc_maps(pid)
        except OSError:
            continue
        if "libucov" not in maps:
            log("warning: glustershd %d is not mapped with libucov; "
                "shd server coverage will be empty" % pid)


def check_server_areas(volume: str, timeout: float = 10.0) -> None:
    """Wait until at least one brick thread has attached a server area.

    The broker seeds ``/root/areas`` before glusterd starts, so a brick
    that has served an instrumented request should have a ``SYSV`` mapping.
    A zero count means the broker did not seed the FIFO, the brick is the
    wrong binary, or the brick never read an area.
    """
    deadline = time.monotonic() + timeout
    last: dict[int, int] = {}
    while True:
        counts: dict[int, int] = {}
        bricks = sorted(set(brick_pids(volume)))
        if len(bricks) == 3:
            for pid in bricks:
                try:
                    maps = proc_maps(pid)
                except OSError:
                    continue
                counts[pid] = sum(1 for line in maps.splitlines()
                                  if "SYSV" in line)
            last = counts
            positive = [pid for pid, count in counts.items() if count > 0]
            if len(counts) == 3 and positive:
                detail = ", ".join("%d=%d areas" % (pid, counts[pid])
                                   for pid in sorted(counts))
                if len(positive) == len(counts):
                    log("server ucov ok: " + detail)
                else:
                    log("warning: server ucov is partial: " + detail)
                return
        if time.monotonic() >= deadline:
            detail = ", ".join("%d=%d" % (pid, count)
                               for pid, count in sorted(last.items()))
            die("server ucov areas are empty (%s); ensure the ucov broker "
                "is running and rerun --rebootstrap" %
                (detail or "no brick maps"))
        time.sleep(0.2)


def mount_one(server: str, volume: str, mount: str, fifo: str,
              shms: str = "") -> None:
    prepare_mountpoint(mount)
    env_args = ["env", "-u", "UCOV_ROLE", "UCOV_SPEC_FIFO=%s" % fifo]
    if shms:
        env_args.append("UCOV_SPEC_SHMS=%s" % shms)
    try:
        run(env_args + [
            "mount", "-t", "glusterfs",
            "-o", "attribute-timeout=0,entry-timeout=0",
            "%s:%s" % (server, volume), mount,
        ], timeout=120)
    except subprocess.TimeoutExpired:
        die("mount timed out after 120s for %s" % mount)


def verify_mounts(mounts: list[str], volume: str) -> None:
    first_volume = None
    for mount in mounts:
        info = findmnt_info(mount)
        if not info:
            die("TOP is not mounted: %s" % mount)
        if info["target"] != mount:
            die("TOP %s is not a mountpoint (findmnt target=%s)" %
                (mount, info["target"]))
        if info["fstype"] not in GLUSTER_FSTYPES:
            die("TOP %s is not a GlusterFS mount (fstype=%s)" %
                (mount, info["fstype"]))
        # attribute-timeout/entry-timeout are GlusterFS userspace mount
        # options.  They are consumed by mount.glusterfs and are not exposed
        # by findmnt or /proc/mounts, so do not require them here.
        current_volume = source_volume(info["source"])
        if first_volume is None:
            first_volume = current_volume
        elif current_volume != first_volume:
            die("TOP %s is on volume %s, expected %s" %
                (mount, current_volume, first_volume))
        if current_volume != volume:
            die("TOP %s is on volume %s, expected %s" %
                (mount, current_volume, volume))
        log("mount ok: %s source=%s options=%s" %
            (mount, info["source"], info["options"]))
        log("verify FUSE FIFO for %s: "
            "tr '\\0' '\\n' < /proc/<fuse-pid>/environ | "
            "grep -E 'UCOV_SPEC_FIFO|UCOV_SPEC_SHMS'"
            % mount)


def proc_comm(pid: int) -> str:
    with open("/proc/%d/comm" % pid, "r", encoding="utf-8",
              errors="replace") as handle:
        return handle.read().strip()


def proc_environ(pid: int) -> list[bytes]:
    with open("/proc/%d/environ" % pid, "rb") as handle:
        return handle.read().split(b"\0")


def proc_maps(pid: int) -> str:
    with open("/proc/%d/maps" % pid, "r", encoding="utf-8",
              errors="replace") as handle:
        return handle.read()


def fuse_processes_by_fifo() -> dict[str, list[int]]:
    """Map UCOV_SPEC_FIFO to FUSE client PIDs.

    mountinfo cannot identify a per-mount FUSE client on a single host:
    every process in the shared mount namespace sees all three mounts, and
    bricks/shd are named glusterfsd.  The per-mount environment variable is
    the identity used by libucov itself.
    """
    result: dict[str, list[int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            if proc_comm(pid) != "glusterfs":
                continue
            environ = proc_environ(pid)
        except OSError:
            continue
        for entry in environ:
            if entry.startswith(b"UCOV_SPEC_FIFO="):
                fifo = entry.split(b"=", 1)[1].decode(
                    "utf-8", errors="replace")
                result.setdefault(fifo, []).append(pid)
                break
    return result


def trigger_fuse_request(mount: str) -> None:
    """Touch the mount so fuse_dispatch runs at least once.

    libucov attaches the client areas lazily, when the first FUSE request
    reaches the daemon.  A fresh mount therefore has zero SYSV mappings
    until someone stats or lists the mountpoint.
    """
    errors = []
    successes = 0
    for action in (getattr(os, "statvfs", None), os.stat):
        if action is None:
            continue
        try:
            action(mount)
            successes += 1
        except OSError as exc:
            errors.append(str(exc))
    if not successes:
        log("warning: cannot trigger a FUSE request for %s: %s" %
            (mount, "; ".join(errors) if errors else "no stat action"))


def check_fuse_fifos(mounts: list[str], fifos: list[str],
                     timeout: float = 5.0,
                     expected_shms: str | None = None) -> None:
    for mount, fifo in zip(mounts, fifos):
        deadline = time.monotonic() + timeout
        last: dict[int, tuple[int, bool, bool]] = {}
        while True:
            trigger_fuse_request(mount)
            by_fifo = fuse_processes_by_fifo()
            pids = by_fifo.get(fifo, [])
            last = {}
            ok = False
            for pid in pids:
                try:
                    environ = proc_environ(pid)
                    maps = proc_maps(pid)
                except OSError:
                    continue
                if b"UCOV_ROLE=server" in environ:
                    die("FUSE process %d for %s must not have "
                        "UCOV_ROLE=server" % (pid, mount))
                count = sum(1 for line in maps.splitlines() if "SYSV" in line)
                has_lib = "libucov" in maps
                shms_ok = True
                if expected_shms is not None:
                    shms_ok = any(
                        entry.startswith(b"UCOV_SPEC_SHMS=") and
                        entry.split(b"=", 1)[1].decode(
                            "utf-8", errors="replace") == expected_shms
                        for entry in environ)
                last[pid] = (count, has_lib, shms_ok)
                if count == 16 and shms_ok:
                    ok = True
            if ok:
                log("FUSE fifo ok: %s -> %s (pid %s)" %
                    (mount, fifo,
                     ",".join(str(pid)
                              for pid, (count, _, shms_ok) in last.items()
                              if count == 16 and shms_ok)))
                break
            if time.monotonic() >= deadline:
                if not pids:
                    die("no FUSE client process found with "
                        "UCOV_SPEC_FIFO=%s for %s" % (fifo, mount))
                detail = []
                for pid, (count, has_lib, shms_ok) in sorted(last.items()):
                    fields = ["SYSV=%d" % count,
                              "libucov=%s" % ("yes" if has_lib else "no")]
                    if expected_shms is not None:
                        fields.append("shms=%s" %
                                      ("yes" if shms_ok else "no"))
                    detail.append("%d %s" % (pid, " ".join(fields)))
                die("FUSE client for %s (FIFO=%s) has no process with 16 "
                    "ucov client areas after %.1fs: %s" %
                    (mount, fifo, timeout,
                     "; ".join(detail) or "no inspectable pid"))
            time.sleep(0.1)


def count_tree(path: str) -> tuple[int, int]:
    files = 0
    dirs = 0
    for _, dirnames, filenames in os.walk(path):
        dirs += len(dirnames)
        files += len(filenames)
    return files, dirs


def seed_tree(mounts: list[str], baseline: str, top_name: str,
              seed_source: str, volume: str) -> None:
    source = os.path.abspath(os.path.expanduser(seed_source))
    if not os.path.isdir(source):
        die("seed source is not a directory: %s" % source)
    if is_within(source, baseline) or is_within(baseline, source):
        die("seed source and baseline must be separate paths")
    for mount in mounts:
        if is_within(mount, source) or is_within(source, mount):
            die("seed source must be outside the GlusterFS mounts: %s" %
                source)
    for mount in mounts:
        if is_within(mount, baseline) or is_within(baseline, mount):
            die("baseline must be outside the GlusterFS mounts: %s" %
                baseline)

    top = os.path.join(mounts[0], top_name)
    run(["mkdir", "-p", top, baseline])
    source_arg = source.rstrip(os.sep) + os.sep
    run(["rsync", "-a", "--numeric-ids", "--delete",
         source_arg, top.rstrip(os.sep) + os.sep])
    run(["rsync", "-a", "--numeric-ids", "--delete",
         source_arg, baseline.rstrip(os.sep) + os.sep])
    run(["sync"])

    expected = count_tree(top)
    log("seeded TOP %s: files=%d dirs=%d" %
        (top, expected[0], expected[1]))
    deadline = time.monotonic() + 10.0
    while True:
        mismatches = []
        for mount in mounts:
            current = count_tree(os.path.join(mount, top_name))
            if current != expected:
                mismatches.append((mount, current))
        if not mismatches:
            break
        if time.monotonic() >= deadline:
            mount, current = mismatches[0]
            die("TOP views disagree after seed: %s has files=%d dirs=%d, "
                "expected files=%d dirs=%d" %
                (mount, current[0], current[1], expected[0], expected[1]))
        time.sleep(1.0)
    baseline_counts = count_tree(baseline)
    if baseline_counts != expected:
        die("baseline counts differ from TOP: baseline files=%d dirs=%d, "
            "TOP files=%d dirs=%d" %
            (baseline_counts[0], baseline_counts[1],
             expected[0], expected[1]))
    log("baseline %s matches TOP counts" % baseline)


def volume_started(volume: str) -> bool:
    info = volume_info(volume)
    return bool(re.search(r"^Status:\s*Started\s*$", info, re.MULTILINE))


def remount_clients(args: argparse.Namespace) -> None:
    """Replace the three FUSE clients without touching the server side."""
    if not args.server:
        die("--remount requires --server")
    if fuzzer_running():
        die("dfsFuzzer.py is running; stop it before --remount")
    require_command("findmnt")
    require_command("gluster")
    require_command("systemctl")
    require_command("mount")
    require_command("umount")
    require_command("mkdir")
    require_command("pgrep")
    check_ucov_binaries()
    # Kill the old FUSE generation before potentially slow server/ucov
    # validation.  Otherwise a dead/hung client can keep its 600s ASan idle
    # worker alive while validation waits for bricks or helper timeouts.
    if not force_stop_fuse_clients(args.fifos):
        die("failed to stop existing FUSE clients")
    if not is_service_active("glusterd"):
        die("glusterd is inactive; use --rebootstrap")
    validate_volume(args.volume)
    if not volume_started(args.volume):
        die("volume %s is not started; use --rebootstrap" % args.volume)
    if not wait_for_bricks(args.volume):
        die("volume %s has offline bricks; use --rebootstrap" % args.volume)
    pool = check_pool(args.fifos)
    if broker_pid() is None:
        die("ucov broker is not running; use --rebootstrap")
    check_server_ucov(args.volume)
    check_server_areas(args.volume)
    shms = client_shms(pool)
    validate_mountpoints(args.mounts)
    for mount in args.mounts:
        unmount_glusterfs(mount, volume=args.volume, allow_dead=True)
    wait_no_fuse_clients(args.fifos)
    for mount, fifo in zip(args.mounts, args.fifos):
        mount_one(args.server, args.volume, mount, fifo, shms)
    verify_mounts(args.mounts, args.volume)
    check_fuse_fifos(args.mounts, args.fifos, timeout=10.0,
                     expected_shms=shms)
    log("remount complete; server side was not restarted")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="One-time mount/bootstrap setup for Horcrux GlusterFS")
    parser.add_argument("--volume", default=DEFAULT_VOLUME)
    parser.add_argument(
        "--server", default="",
        help="client mount endpoint (e.g. 192.168.0.59); 127.0.0.1 is "
             "valid for a client mount, not for brick creation")
    parser.add_argument("--mounts", nargs=3, default=list(DEFAULT_MOUNTS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--fifos", nargs=3, default=list(DEFAULT_FIFOS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--baseline", default=DEFAULT_BASELINE)
    parser.add_argument("--top-name", default=DEFAULT_TOP_NAME)
    parser.add_argument("--seed-source", default="")
    parser.add_argument("--rebootstrap", action="store_true",
                        help="unmount, stop glusterd, rebuild the ucov pool, "
                             "start glusterd/volume, and remount")
    parser.add_argument("--remount", action="store_true",
                        help="replace only the three FUSE clients; keep "
                             "glusterd, bricks, broker and ucov pool")
    parser.add_argument("--reset-ucov", action="store_true",
                        help="pass --reset to native/ucov/bootstrap.py; "
                             "requires --rebootstrap")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the planned actions without changing "
                             "mounts or services")
    args = parser.parse_args(argv)

    if args.remount and args.rebootstrap:
        parser.error("--remount and --rebootstrap are mutually exclusive")
    if args.remount and args.reset_ucov:
        parser.error("--reset-ucov is not valid with --remount")
    if args.remount and args.seed_source:
        parser.error("--seed-source is not valid with --remount")
    if args.remount and not args.server:
        parser.error("--remount requires --server")
    if args.reset_ucov and not args.rebootstrap:
        parser.error("--reset-ucov requires --rebootstrap")
    if not args.volume or "/" in args.volume:
        parser.error("--volume must be a volume name, not a path")
    if args.server and "/" in args.server:
        parser.error("--server must be a host, not a path")
    if "/" in args.top_name or not args.top_name or args.top_name in (".", ".."):
        parser.error("--top-name must be a single path component")
    if len(set(args.mounts)) != 3:
        parser.error("--mounts entries must be distinct")
    if len(set(args.fifos)) != 3:
        parser.error("--fifos entries must be distinct")
    args.mounts = [posixpath.normpath(path) for path in args.mounts]
    args.fifos = [posixpath.normpath(path) for path in args.fifos]
    args.baseline = posixpath.normpath(args.baseline)
    if args.seed_source:
        args.seed_source = posixpath.normpath(args.seed_source)
    if len(set(args.mounts)) != 3:
        parser.error("--mounts entries must be distinct after normalization")
    if len(set(args.fifos)) != 3:
        parser.error("--fifos entries must be distinct after normalization")
    path_is_absolute("--baseline", args.baseline)
    for mount in args.mounts:
        path_is_absolute("--mounts", mount)
    for fifo in args.fifos:
        path_is_absolute("--fifos", fifo)
    if args.seed_source:
        path_is_absolute("--seed-source", args.seed_source)
    return args


def dry_run_plan(args: argparse.Namespace) -> None:
    server = args.server or "<detect-or-pass-server>"
    log("dry-run: volume=%s server=%s" % (args.volume, server))
    log("dry-run: mounts=%s" % " ".join(args.mounts))
    log("dry-run: fifos=%s" % " ".join(args.fifos))
    log("dry-run: baseline=%s top=%s/%s" %
        (args.baseline, args.mounts[0], args.top_name))
    log("dry-run: fuzzer --mounts=%s" %
        " ".join(fuzzer_mounts(args.mounts, args.top_name)))
    if args.remount:
        log("dry-run: would require glusterd, a started volume and three "
            "online bricks; verify the ucov pool and broker; unmount A/B/C "
            "and remount them with the existing UCOV_SPEC_SHMS")
    elif args.rebootstrap:
        log("dry-run: would require glusterfs/glusterfsd to resolve a "
            "Horcrux libucov (UCOV_ROLE/UCOV_SPEC_FIFO/UCOV_SPEC_SHMS) "
            "before teardown")
        log("dry-run: would unmount A/B/C, stop glusterd, stop the ucov "
            "broker, run bootstrap.py%s, start the broker, start "
            "glusterd, start volume, then mount with UCOV_SPEC_SHMS" %
            (" --reset" if args.reset_ucov else ""))
    else:
        log("dry-run: would verify existing GlusterFS mounts and ensure "
            "the ucov broker is running; use --rebootstrap to create/"
            "replace them")
    if args.seed_source:
        log("dry-run: would rsync %s/ -> %s/%s/ and %s/" %
            (args.seed_source, args.mounts[0], args.top_name,
             args.baseline))
    log("dry-run: no changes made")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        dry_run_plan(args)
        return 0

    if os.geteuid() != 0:
        die("setup_glusterfs.py must run as root")
    # Avoid keeping a FUSE mount busy if the operator started in a mount.
    os.chdir("/")
    require_command("findmnt")
    require_command("gluster")
    require_command("systemctl")
    require_command("mount")
    require_command("umount")
    require_command("mkdir")
    require_command("rsync")
    require_command("pgrep")
    if args.rebootstrap:
        require_command("python3")
        require_command("pkill")

    if not args.server:
        info = findmnt_info(args.mounts[0])
        if info and ":" in info["source"]:
            args.server = info["source"].split(":", 1)[0]
        else:
            die("pass --server (for example 192.168.0.59); 127.0.0.1 is "
                "valid for a client mount")

    if getattr(args, "remount", False) is True:
        remount_clients(args)
        return 0

    if not args.rebootstrap:
        validate_volume(args.volume)
        ensure_volume_started(args.volume)

    bootstrap = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "native", "ucov", "bootstrap.py")
    pool = None
    if args.rebootstrap:
        if not os.path.isfile(bootstrap):
            die("ucov bootstrap helper not found: %s" % bootstrap)
        if fuzzer_running():
            die("dfsFuzzer.py is running; stop it before --rebootstrap")
        check_ucov_binaries()
        # Stop our old FUSE clients before validation waits on glusterd,
        # bricks, ucov helpers, or unmount path resolution.
        if not force_stop_fuse_clients(args.fifos):
            die("failed to stop existing FUSE clients")
        if is_service_active("glusterd"):
            validate_volume(args.volume)
        if "UCOV_ROLE=server" not in service_environment("glusterd"):
            die("glusterd unit is missing UCOV_ROLE=server; configure the "
                "systemd drop-in and rerun")
        validate_mountpoints(args.mounts)
        for mount in args.mounts:
            unmount_glusterfs(mount, volume=args.volume, allow_dead=True)
        wait_no_fuse_clients(args.fifos)
        stop_volume(args.volume)
        run(["systemctl", "stop", "glusterd"])
        wait_service("glusterd", active=False)
        stop_leftover_glusterfsd()
        stop_broker()
        bootstrap_cmd = ["python3", bootstrap, "--spec-fifos"]
        bootstrap_cmd.extend(args.fifos)
        if args.reset_ucov:
            bootstrap_cmd.append("--reset")
        run(bootstrap_cmd)
        pool = check_pool(args.fifos)
        start_broker()
        run(["systemctl", "start", "glusterd"])
        wait_service("glusterd", active=True)
        validate_volume(args.volume)
        ensure_volume_started(args.volume)
        check_server_ucov(args.volume)

    if not args.rebootstrap:
        for mount in args.mounts:
            info = findmnt_info(mount)
            if not info:
                die("TOP is not mounted: %s; run with --rebootstrap" % mount)
        pool = check_pool(args.fifos)
        ensure_broker()
        shms = client_shms(pool)
        verify_mounts(args.mounts, args.volume)
        check_fuse_fifos(args.mounts, args.fifos,
                         expected_shms=shms)
        check_server_ucov(args.volume)
        check_server_areas(args.volume)
    else:
        shms = client_shms(pool)
        for mount, fifo in zip(args.mounts, args.fifos):
            mount_one(args.server, args.volume, mount, fifo, shms)
        verify_mounts(args.mounts, args.volume)
        check_fuse_fifos(args.mounts, args.fifos,
                         expected_shms=shms)
        check_server_areas(args.volume)

    if args.seed_source:
        seed_tree(args.mounts, args.baseline, args.top_name,
                  args.seed_source, args.volume)

    log("setup complete")
    log("fuzzer --mounts: %s" %
        " ".join(fuzzer_mounts(args.mounts, args.top_name)))
    log("TOP: %s" % os.path.join(args.mounts[0], args.top_name))
    log("baseline: %s" % args.baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
