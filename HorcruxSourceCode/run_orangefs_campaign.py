#!/usr/bin/env python3
"""Segmented OrangeFS campaign for the single-host 3-server / 3-client setup.

OrangeFS runs three local ``pvfs2-server`` instances (``127.0.0.2/3/4:3334``)
paired with three independent ``pvfs2fuse`` FUSE mounts and Horcrux's
``libucov`` SysV pool + broker.  A segment is a checkpoint/recovery unit with
10-second provisional ``total_fuzz_sec`` checkpoints so a VM crash loses at
most the last checkpoint interval.

Normal segments reuse the running servers, ucov pool/broker, and FUSE mounts
(unless ``--remount-each-segment`` is set).  Mount/client glitches first try a
client-only ``setup_orangefs.py --remount``; repeated failures, bugs, ASan
reports, stalls, timeouts, or startup refusals trigger full ``--rebootstrap``
recovery (with automatic ``--reset-ucov`` retry under
``--recover-reset-ucov on-ucov-failure``) followed by ``restore_orangefs.sh``.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import time

import campaign_common as common
from guidance_state import guidance_exists, guidance_path
from restore import setup_orangefs as ofs_setup

CampaignError = common.CampaignError
DEFAULT_CAMPAIGN_STATE = common.DEFAULT_CAMPAIGN_STATE
log = common.log

RESERVED_FUZZER_OPTIONS = {
    "--mounts": 3,
    "--run-dir": 1,
    "--duration": 1,
    "--resume-feedback": 0,
    "--feedback-dir": 1,
    "--max-iterations": 1,
    "--dry-run": 0,
    "--skip-initial-check": 0,
    "--stop-on-bug": 0,
    "--stop-marker": 1,
}

DEFAULT_SEGMENT_SEC = 600
DEFAULT_HARD_AGE_SEC = 720.0
DEFAULT_STALL_SEC = 300.0
DEFAULT_FUZZ_CHECKPOINT_INTERVAL_SEC = 10.0
DEFAULT_TRACE_ROOT = "test_dfs_fuzzer"
ASAN_LOG_GLOB = "/root/daemon-log.*"

UCOV_ERROR_KEYWORDS = (
    "ucov pool not found",
    "ucov pool",
    "ucov fifo missing",
    "ucov fifo",
    "existing pool is invalid",
    "pool is invalid",
    "invalid/stale",
    "use --reset",
    "ucov broker is not running",
    "ucov broker failed",
    "ucov broker exited",
    "0 sysv ucov areas",
    "sysv areas (expected",
    "ucov_spec_shms mismatch",
    "does not map libucov",
    "shmat",
    "shmget",
    "bootstrap.py",
)


def _load_fuzzer_config(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CampaignError("cannot read fuzzer config %s: %s" %
                            (path, exc)) from exc
    if not isinstance(payload, dict):
        raise CampaignError("fuzzer config must be a JSON object")
    fuzzer = payload.get("fuzzer")
    args = payload.get("args")
    if not isinstance(fuzzer, str) or not fuzzer:
        raise CampaignError("fuzzer config needs a non-empty 'fuzzer' path")
    if not isinstance(args, list) or not all(isinstance(item, str)
                                             for item in args):
        raise CampaignError("fuzzer config 'args' must be a list of strings")
    fuzzer = os.path.abspath(os.path.expanduser(fuzzer))
    if not os.path.isfile(fuzzer):
        raise CampaignError("fuzzer executable not found: %s" % fuzzer)
    if common._option_value(args, "--dfs-type") != "orangefs":
        raise CampaignError("OrangeFS campaign requires --dfs-type orangefs")
    if "--collect-feedback" not in args:
        raise CampaignError(
            "campaign requires --collect-feedback in fuzzer args")
    restore_cmd = (common._option_value(args, "--restore-cmd") or "").strip()
    restore_conf_raw = (common._option_value(args, "--restore-conf")
                        or "").strip()
    restore_conf = ""
    if restore_conf_raw:
        restore_conf = os.path.abspath(
            os.path.expanduser(restore_conf_raw))
        if not os.path.isfile(restore_conf):
            raise CampaignError("--restore-conf not found: %s" %
                                restore_conf)
    restore_timeout = common._option_float(
        args, "--restore-timeout-sec", 600.0)
    trace_bin = (common._option_value(args, "--trace-bin") or "").strip()
    dag_bin = (common._option_value(args, "--dag-bin") or "").strip()
    feedback_keep = (
        common._option_value(args, "--feedback-keep") or "raw").strip()
    if not trace_bin:
        raise CampaignError(
            "OrangeFS campaign requires --trace-bin in fuzzer config")
    if feedback_keep == "summary" and not dag_bin:
        raise CampaignError(
            "fuzzer config with --feedback-keep summary requires --dag-bin")
    index = 0
    while index < len(args):
        token = args[index]
        for reserved in RESERVED_FUZZER_OPTIONS:
            if token == reserved or token.startswith(reserved + "="):
                raise CampaignError("fuzzer config must not set %s" % reserved)
        if token == "--initial-tree":
            if index + 1 >= len(args) or args[index + 1] != "generated":
                raise CampaignError(
                    "campaign only supports --initial-tree generated")
            index += 2
            continue
        if token.startswith("--initial-tree=") and \
                token.split("=", 1)[1] != "generated":
            raise CampaignError(
                "campaign only supports --initial-tree generated")
        index += 1
    return {
        "fuzzer": fuzzer,
        "args": list(args),
        "restore_cmd": restore_cmd,
        "restore_conf": restore_conf,
        "restore_timeout": restore_timeout,
        "dfs_type": "orangefs",
        "top_marker": common._option_value(args, "--top-marker"),
        "trace_bin": trace_bin,
        "dag_bin": dag_bin,
        "orangefs_fuse_bin": common._option_value(args, "--orangefs-fuse-bin"),
        "orangefs_trace_root": common._option_value(
            args, "--orangefs-trace-root"),
    }


def _recovery_source_available(args: argparse.Namespace,
                               fuzzer_config: dict) -> bool:
    return bool(args.recovery_seed_source or args.initial_seed_source or
                fuzzer_config.get("restore_cmd"))


def _setup_log_path(run_dir: str) -> str:
    return os.path.join(common._campaign_dir(run_dir), "setup-orangefs.log")


def _setup_log_has_ucov_error(run_dir: str) -> bool:
    """Inspect only the output body (excluding the echoed '+ cmd' header) of
    the latest setup_orangefs invocation for ucov/SysV pool errors."""
    path = _setup_log_path(run_dir)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return False
    block = text.rsplit("\n+ ", 1)[-1]
    if block.startswith("+ "):
        block = block[2:]
    lines = block.splitlines()
    # Strip the top-level echoed command line (which contains setup_orangefs.py
    # and --fifos /root/shmID-tid-*), and any sub-command echo lines starting
    # with "[setup-orangefs] + " unless a real error line follows.
    body_lines = []
    for idx, line in enumerate(lines):
        if idx == 0:
            continue
        stripped = line.strip()
        if stripped.startswith("[setup-orangefs] + "):
            continue
        body_lines.append(line.lower())
    body = "\n".join(body_lines)
    return any(keyword in body for keyword in UCOV_ERROR_KEYWORDS)


def _run_setup(args: argparse.Namespace, *, remount: bool = False,
               rebootstrap: bool = False, reset_ucov: bool = False,
               seed_source: str = "") -> int:
    command = [
        sys.executable, args.setup_path,
        "--mounts", *args.mounts,
        "--fifos", *args.fifos,
        "--servers", *args.servers,
        "--port", str(args.port),
        "--fs-name", args.fs_name,
        "--server-root", args.server_root,
        "--server-bin", args.server_bin,
        "--fuse-bin", args.fuse_bin,
        "--top-name", args.top_marker,
    ]
    if remount:
        command.append("--remount")
    if rebootstrap:
        command.append("--rebootstrap")
    if reset_ucov:
        command.append("--reset-ucov")
    if seed_source:
        command.extend(["--seed-source", seed_source])
    timeout = float(args.setup_timeout_sec)
    campaign_dir = common._campaign_dir(args.run_dir)
    os.makedirs(campaign_dir, exist_ok=True)
    log_path = _setup_log_path(args.run_dir)
    rendered = " ".join(shlex.quote(part) for part in command)
    log("+ %s" % rendered)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("\n+ %s\n" % rendered)
        handle.flush()
        try:
            res = subprocess.run(
                command,
                stdout=handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            return int(res.returncode)
        except subprocess.TimeoutExpired:
            handle.write("setup_orangefs timed out after %.0fs\n" % timeout)
            handle.flush()
            return 124
        except OSError as exc:
            handle.write("setup_orangefs exec failed: %s\n" % exc)
            handle.flush()
            return 127


def _probe_cluster_live(args: argparse.Namespace) -> tuple[bool, str]:
    conf = ofs_setup.server_conf_path(args.server_root)
    srv_map = ofs_setup.server_processes_by_alias(conf)
    for ip in args.servers:
        if not srv_map.get(ip):
            return False, "pvfs2-server %s missing" % ip
    by_fifo = ofs_setup.fuse_processes_by_fifo()
    for mount, fifo in zip(args.mounts, args.fifos):
        if not by_fifo.get(fifo):
            return False, "pvfs2fuse missing for %s (%s)" % (mount, fifo)
        info = ofs_setup.mountinfo_exact(mount)
        if not ofs_setup.is_orangefs_mount_info(info, args.fs_name):
            return False, "mount %s inactive (%r)" % (mount, info)
    return True, "ok"


def _cluster_healthy(args: argparse.Namespace, *,
                     allow_restoring: bool = False) -> tuple[bool, str]:
    """Fast non-blocking liveness check for servers, broker, clients, mounts."""
    if not ofs_setup.broker_pid_alive():
        return False, "ucov broker not running"
    if allow_restoring and ofs_setup.is_restore_in_progress(args.server_root):
        return True, "restoring"
    ok, why = _probe_cluster_live(args)
    if not ok and allow_restoring and \
            ofs_setup.is_restore_in_progress(args.server_root):
        return True, "restoring"
    return ok, why


def _asan_logs_since(wall_start: float) -> list[str]:
    paths: list[str] = []
    for path in glob.glob(ASAN_LOG_GLOB):
        try:
            if os.path.getmtime(path) + 2 < wall_start:
                continue
        except OSError:
            continue
        paths.append(path)
    return sorted(paths)


def _classify_orangefs_asan_since(wall_start: float) -> str:
    """Detect real ASan/CHECK reports in pvfs2-server/pvfs2fuse daemon logs.

    Unlike GlusterFS (which has a known synctask fiber CHECK false positive),
    pvfs2fuse is single-threaded and any AddressSanitizer error or CHECK
    failure in /root/daemon-log.* is treated as a real crash.
    """
    for path in _asan_logs_since(wall_start):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if "ERROR: AddressSanitizer" in text or "CHECK failed" in text:
            return "real"
    return "none"


def _preserve_orangefs_asan_logs(run_dir: str, segment: int,
                                 wall_start: float) -> dict:
    source_paths = _asan_logs_since(wall_start)
    out_dir = os.path.join(
        common._campaign_dir(run_dir), "recovery", "asan-%06d" % segment)
    entries = []
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        return {"segment": segment, "logs": entries,
                "error": str(exc), "saved_at": time.time()}
    for source in source_paths:
        target = os.path.join(out_dir, os.path.basename(source))
        try:
            shutil.copy2(source, target)
            with open(target, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
            entries.append({
                "source": source,
                "copy": target,
                "size": os.path.getsize(target),
                "sha256": digest,
            })
        except OSError as exc:
            entries.append({"source": source, "error": str(exc)})
    return {"segment": segment, "logs": entries, "saved_at": time.time()}


def _file_signature(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _read_fuzzer_started_at(run_dir: str) -> float | None:
    path = common._started_marker_path(run_dir)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("started_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _fsync_directory(path: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_fuzz_checkpoint(args: argparse.Namespace, state: dict,
                           base_total: float, base_invocation: float,
                           elapsed: float) -> None:
    elapsed = float(elapsed)
    if not math.isfinite(elapsed):
        raise ValueError("non-finite checkpoint elapsed")
    elapsed = max(0.0, elapsed)
    try:
        previous = max(
            0.0, float(state.get("last_segment_elapsed_sec", 0) or 0))
    except (TypeError, ValueError):
        previous = 0.0
    if not math.isfinite(previous):
        previous = 0.0
    hard_age = float(args.hard_mount_age_sec or 0.0)
    if hard_age > 0:
        elapsed = min(elapsed, hard_age)
    elapsed = max(elapsed, previous)
    state["total_fuzz_sec"] = base_total + elapsed
    state["last_invocation_fuzz_sec"] = base_invocation + elapsed
    state["last_segment_elapsed_sec"] = elapsed
    common._write_campaign_state(args.run_dir, state)
    _fsync_directory(common._campaign_dir(args.run_dir))


def _run_recovery_restore(args: argparse.Namespace, fuzzer_config: dict,
                          *, reset_ucov: bool,
                          seed_source: str = "") -> None:
    effective_seed = seed_source or args.recovery_seed_source
    if not effective_seed and fuzzer_config.get("restore_cmd"):
        rc = _run_setup(args, rebootstrap=True, reset_ucov=reset_ucov)
        if rc != 0:
            raise CampaignError(
                "OrangeFS setup --rebootstrap failed (rc=%d); see %s" %
                (rc, _setup_log_path(args.run_dir)))
        common._run_fuzzer_restore(args, fuzzer_config)
        return
    if not effective_seed:
        effective_seed = args.initial_seed_source
    if effective_seed:
        rc = _run_setup(
            args, rebootstrap=True, reset_ucov=reset_ucov,
            seed_source=effective_seed)
        if rc != 0:
            raise CampaignError(
                "OrangeFS setup --rebootstrap failed (rc=%d); see %s" %
                (rc, _setup_log_path(args.run_dir)))
        return
    raise CampaignError(
        "recovery needs --recovery-seed-source, --initial-seed-source, "
        "or a fuzzer --restore-cmd")


def _perform_recovery(args: argparse.Namespace, state: dict,
                      fuzzer_config: dict, reason: str, segment: int,
                      *, seed_source: str = "") -> bool:
    common._write_pending(args.run_dir, reason, segment=segment)
    log("starting full OrangeFS recovery (reason=%s segment=%d)" %
        (reason, segment))
    t0 = time.monotonic()
    used_reset = False
    try:
        if args.recover_reset_ucov == "always":
            used_reset = True
            _run_recovery_restore(
                args, fuzzer_config, reset_ucov=True,
                seed_source=seed_source)
        else:
            try:
                _run_recovery_restore(
                    args, fuzzer_config, reset_ucov=False,
                    seed_source=seed_source)
            except CampaignError as exc:
                if args.recover_reset_ucov == "on-ucov-failure" and \
                        _setup_log_has_ucov_error(args.run_dir):
                    log("rebootstrap hit ucov error; retrying with "
                        "--reset-ucov: %s" % exc)
                    used_reset = True
                    _run_recovery_restore(
                        args, fuzzer_config, reset_ucov=True,
                        seed_source=seed_source)
                else:
                    raise
        healthy, why = _cluster_healthy(args)
        if not healthy:
            raise CampaignError(
                "OrangeFS cluster unhealthy after recovery: %s" % why)
        common._clear_pending(args.run_dir)
    except CampaignError as exc:
        elapsed = max(0.0, time.monotonic() - t0)
        state["total_recovery_sec"] = (
            float(state.get("total_recovery_sec", 0.0) or 0.0) + elapsed)
        state["total_recoveries"] = (
            int(state.get("total_recoveries", 0) or 0) + 1)
        state["consecutive_failures"] = (
            int(state.get("consecutive_failures", 0) or 0) + 1)
        state["consecutive_streak"] = (
            int(state.get("consecutive_streak", 0) or 0) + 1)
        state["last_recovery_reason"] = reason
        if used_reset:
            state["coverage_epoch"] = (
                int(state.get("coverage_epoch", 1) or 1) + 1)
        common._write_campaign_state(args.run_dir, state)
        log("OrangeFS recovery failed after %.1fs: %s" % (elapsed, exc))
        return False

    elapsed = max(0.0, time.monotonic() - t0)
    state["total_recovery_sec"] = (
        float(state.get("total_recovery_sec", 0.0) or 0.0) + elapsed)
    state["total_recoveries"] = int(state.get("total_recoveries", 0) or 0) + 1
    state["last_recovery_reason"] = reason
    state["consecutive_mount_failures"] = 0
    if used_reset:
        state["coverage_epoch"] = int(state.get("coverage_epoch", 1) or 1) + 1
    common._write_campaign_state(args.run_dir, state)
    log("OrangeFS recovery complete in %.1fs (reset_ucov=%s epoch=%d)" %
        (elapsed, used_reset, int(state.get("coverage_epoch", 1) or 1)))
    return True


def _recovery_reason_for(asan: str, new_bug: bool, outcome: str,
                         args: argparse.Namespace) -> str:
    if asan == "real" and args.recover_on_asan:
        return "asan_real"
    if new_bug and args.recover_on_bug:
        return "bug"
    if outcome == "stalled" and args.recover_on_stall:
        return "stalled"
    if outcome == "hard_timeout" and args.recover_on_timeout:
        return "hard_timeout"
    return ""


def _monitor_orangefs_fuzzer(proc: subprocess.Popen,
                             args: argparse.Namespace,
                             seg_mono: float, *,
                             state: dict | None = None,
                             base_total: float = 0.0,
                             base_invocation: float = 0.0,
                             details: dict | None = None) -> str:
    poll_sec = max(0.5, float(args.health_poll_sec))
    deadline = (seg_mono + args.hard_mount_age_sec
                if args.hard_mount_age_sec > 0 else None)
    ckpt_interval = float(args.fuzz_checkpoint_interval_sec)
    checkpointing = state is not None and ckpt_interval > 0
    csv_path = os.path.join(args.run_dir, "consistency.csv")
    started = False
    last_csv_sig = None
    last_progress_mono = seg_mono
    started_mono: float | None = None
    next_ckpt_mono: float | None = None
    checkpoint_warned = False

    while True:
        if proc.poll() is not None:
            return "exited"
        now_mono = time.monotonic()

        if deadline is not None and now_mono >= deadline:
            return "hard_timeout"

        if not started:
            if common._fuzzer_started(args.run_dir) or \
                    _read_fuzzer_started_at(args.run_dir) is not None:
                started = True
                started_mono = now_mono
                last_progress_mono = now_mono
                last_csv_sig = _file_signature(csv_path)
                if checkpointing:
                    next_ckpt_mono = now_mono + ckpt_interval
            elif args.stall_timeout_sec > 0 and \
                    (now_mono - seg_mono) >= args.stall_timeout_sec:
                return "stalled"
        else:
            csv_sig = _file_signature(csv_path)
            if csv_sig != last_csv_sig:
                last_csv_sig = csv_sig
                last_progress_mono = now_mono
            elif args.stall_timeout_sec > 0 and \
                    (now_mono - last_progress_mono) >= args.stall_timeout_sec:
                return "stalled"

        healthy, why = _cluster_healthy(args, allow_restoring=True)
        if proc.poll() is not None:
            return "exited"
        now_mono = time.monotonic()
        if deadline is not None and now_mono >= deadline:
            return "hard_timeout"
        if not healthy:
            if details is not None:
                details["unhealthy_reason"] = why
            log("cluster unhealthy while fuzzer running: %s" % why)
            return "unhealthy"

        if checkpointing and started_mono is not None and \
                next_ckpt_mono is not None and now_mono >= next_ckpt_mono:
            try:
                _write_fuzz_checkpoint(
                    args, state, base_total, base_invocation,
                    now_mono - started_mono)
            except Exception as exc:
                if not checkpoint_warned:
                    checkpoint_warned = True
                    log("warning: fuzz checkpoint write failed: %s" % exc)
            next_ckpt_mono = now_mono + ckpt_interval

        remaining = (deadline - now_mono) if deadline is not None else poll_sec
        time.sleep(max(0.0, min(poll_sec, remaining)))


def _check_positive_finite(name: str, value: float,
                           *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise CampaignError("%s must be a finite number" % name)
    if value < 0 or (value == 0 and not allow_zero):
        raise CampaignError(
            "%s must be %s" % (name, ">= 0" if allow_zero else "> 0"))
    return float(value)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_setup = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "restore", "setup_orangefs.py")
    parser = argparse.ArgumentParser(
        description="Segmented Horcrux OrangeFS campaign runner")
    parser.add_argument("--fuzzer-config", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--feedback-dir", default="")
    parser.add_argument("--mounts", nargs=3, default=list(ofs_setup.DEFAULT_MOUNTS))
    parser.add_argument("--fifos", nargs=3, default=list(ofs_setup.DEFAULT_FIFOS))
    parser.add_argument("--servers", nargs=3, default=list(ofs_setup.DEFAULT_SERVERS))
    parser.add_argument("--port", type=int, default=ofs_setup.DEFAULT_PORT)
    parser.add_argument("--fs-name", default=ofs_setup.DEFAULT_FS_NAME)
    parser.add_argument("--server-root", default=ofs_setup.DEFAULT_SERVER_ROOT)
    parser.add_argument("--server-bin", default=ofs_setup.DEFAULT_SERVER_BIN)
    parser.add_argument("--fuse-bin", default=ofs_setup.DEFAULT_FUSE_BIN)
    parser.add_argument("--top-marker", default=ofs_setup.DEFAULT_TOP_NAME)
    parser.add_argument("--setup-path", default=default_setup)
    parser.add_argument("--segment-sec", type=common._duration,
                        default=DEFAULT_SEGMENT_SEC)
    parser.add_argument("--total-fuzz-sec",
                        type=lambda v: common._duration(v, allow_zero=True),
                        default=None,
                        help="cumulative fuzzing budget persisted across "
                             "restarts (0 clears stored target; omitted keeps "
                             "it)")
    parser.add_argument("--max-segments", type=int, default=0)
    parser.add_argument("--hard-mount-age-sec", type=float,
                        default=DEFAULT_HARD_AGE_SEC)
    parser.add_argument("--stall-timeout-sec", type=float,
                        default=DEFAULT_STALL_SEC)
    parser.add_argument("--fuzz-checkpoint-interval-sec", type=float,
                        default=DEFAULT_FUZZ_CHECKPOINT_INTERVAL_SEC)
    parser.add_argument("--health-poll-sec", type=float, default=2.0)
    parser.add_argument("--stop-grace-sec", type=float, default=30.0)
    parser.add_argument("--term-grace-sec", type=float, default=15.0)
    parser.add_argument("--setup-timeout-sec", type=float, default=300.0)
    parser.add_argument("--mount-failure-escalate-after", type=int, default=2)
    parser.add_argument("--max-recovery-failures", type=int, default=3)
    parser.add_argument("--max-recovery-streak", type=int, default=5)
    parser.add_argument("--recover-reset-ucov",
                        choices=("never", "on-ucov-failure", "always"),
                        default="on-ucov-failure")
    parser.add_argument("--remount-each-segment", action="store_true")
    parser.add_argument("--initial-seed-source", default="")
    parser.add_argument("--recovery-seed-source", default="")
    parser.add_argument("--recover-on-bug", dest="recover_on_bug",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-bug", dest="recover_on_bug",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-asan", dest="recover_on_asan",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-asan", dest="recover_on_asan",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-timeout", dest="recover_on_timeout",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-timeout", dest="recover_on_timeout",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-stall", dest="recover_on_stall",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-stall", dest="recover_on_stall",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-startup-refusal",
                        dest="recover_on_startup_refusal",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-startup-refusal",
                        dest="recover_on_startup_refusal",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--allow-missing-guidance", action="store_true")
    parser.add_argument("--ignore-collector-failures", action="store_true")
    parser.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    try:
        args.servers = ofs_setup.validate_servers(args.servers)
        args.port = ofs_setup.validate_port(args.port)
        args.fs_name = ofs_setup.validate_fs_name(args.fs_name)
        args.top_marker = ofs_setup.validate_top_name(args.top_marker)
        args.mounts, args.fifos, args.server_root, _ = ofs_setup.validate_layout(
            args.mounts, args.fifos, args.server_root)
        args.server_bin = ofs_setup.path_is_absolute("server_bin", args.server_bin)
        args.fuse_bin = ofs_setup.path_is_absolute("fuse_bin", args.fuse_bin)
    except SystemExit as exc:
        raise CampaignError("invalid OrangeFS setup options") from exc

    _check_positive_finite("--hard-mount-age-sec", args.hard_mount_age_sec,
                           allow_zero=True)
    _check_positive_finite("--stall-timeout-sec", args.stall_timeout_sec,
                           allow_zero=True)
    _check_positive_finite("--fuzz-checkpoint-interval-sec",
                           args.fuzz_checkpoint_interval_sec, allow_zero=True)
    _check_positive_finite("--health-poll-sec", args.health_poll_sec)
    _check_positive_finite("--stop-grace-sec", args.stop_grace_sec,
                           allow_zero=True)
    _check_positive_finite("--term-grace-sec", args.term_grace_sec,
                           allow_zero=True)
    _check_positive_finite("--setup-timeout-sec", args.setup_timeout_sec)

    if args.hard_mount_age_sec > 0 and args.segment_sec >= args.hard_mount_age_sec:
        raise CampaignError(
            "--segment-sec (%d) must be strictly below "
            "--hard-mount-age-sec (%.1f)" %
            (args.segment_sec, args.hard_mount_age_sec))
    if args.mount_failure_escalate_after < 1:
        raise CampaignError("--mount-failure-escalate-after must be >= 1")
    if args.max_recovery_failures < 0:
        raise CampaignError("--max-recovery-failures must be >= 0")
    if args.max_recovery_streak < 0:
        raise CampaignError("--max-recovery-streak must be >= 0")

    raw_run_dir = args.run_dir
    raw_feedback_dir = args.feedback_dir
    raw_fuzzer_config = args.fuzzer_config
    args.run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    args.feedback_dir = (
        os.path.abspath(os.path.expanduser(args.feedback_dir))
        if args.feedback_dir else "")
    args.fuzzer_config = os.path.abspath(os.path.expanduser(args.fuzzer_config))
    args.setup_path = os.path.abspath(os.path.expanduser(args.setup_path))
    if not os.path.isfile(args.setup_path):
        raise CampaignError("setup script not found: %s" % args.setup_path)

    if args.initial_seed_source:
        args.initial_seed_source = os.path.abspath(
            os.path.expanduser(args.initial_seed_source))
        if not args.dry_run and not os.path.isdir(args.initial_seed_source):
            raise CampaignError(
                "--initial-seed-source is not a directory: %s" %
                args.initial_seed_source)
    if args.recovery_seed_source:
        args.recovery_seed_source = os.path.abspath(
            os.path.expanduser(args.recovery_seed_source))
        if not args.dry_run and not os.path.isdir(args.recovery_seed_source):
            raise CampaignError(
                "--recovery-seed-source is not a directory: %s" %
                args.recovery_seed_source)

    reserved = (
        ofs_setup.POOL_FILE,
        ofs_setup.AREAS_FIFO,
        ofs_setup.COLLECT_FIFO,
    )
    disjoint = (
        list(args.mounts) + [args.server_root] +
        list(args.fifos) + list(reserved))
    for label, raw_path in (
            ("--run-dir", raw_run_dir),
            ("--feedback-dir", raw_feedback_dir),
            ("--fuzzer-config", raw_fuzzer_config),
            ("--initial-seed-source", args.initial_seed_source),
            ("--recovery-seed-source", args.recovery_seed_source)):
        if not raw_path:
            continue
        if raw_path.startswith("/"):
            norm_p = ofs_setup.posixpath.normpath(raw_path)
        else:
            norm_p = os.path.abspath(
                os.path.expanduser(raw_path)).replace("\\", "/")
        for target in disjoint:
            if ofs_setup.paths_overlap(norm_p, target):
                raise CampaignError(
                    "%s (%s) overlaps OrangeFS path %s" %
                    (label, raw_path, target))
    return args


def _validate_restore_conf(restore_conf: str, server_root: str) -> None:
    """Validate optional OrangeFS storage-restore settings in restore.conf."""
    if not restore_conf or not os.path.isfile(restore_conf):
        return
    try:
        with open(restore_conf, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise CampaignError("cannot read restore.conf %s: %s" %
                            (restore_conf, exc))
    parsed: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in ("ORANGEFS_RESTORE_MODE", "ORANGEFS_SERVER_ROOT"):
            continue
        val = val.strip()
        try:
            tokens = shlex.split(val, comments=True)
            val = tokens[0] if tokens else ""
        except ValueError:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
        parsed[key] = val
    mode = parsed.get("ORANGEFS_RESTORE_MODE", "")
    if mode and mode not in ("storage", "client"):
        raise CampaignError(
            "invalid ORANGEFS_RESTORE_MODE=%r in %s" % (mode, restore_conf))
    cfg_root = parsed.get("ORANGEFS_SERVER_ROOT", "")
    if cfg_root and "$" not in cfg_root:
        if posixpath.normpath(cfg_root) != posixpath.normpath(server_root):
            raise CampaignError(
                "restore.conf ORANGEFS_SERVER_ROOT (%s) != campaign "
                "--server-root (%s)" % (cfg_root, server_root))


def _has_collector_failure(summary: dict) -> str:
    for key in ("trace_ready_failures", "collector_failures"):
        try:
            if int(summary.get(key, 0) or 0) > 0:
                return "%s=%s" % (key, summary.get(key))
        except (TypeError, ValueError):
            continue
    return ""


def _limits_reached(args: argparse.Namespace, state: dict) -> bool:
    failures = int(state.get("consecutive_failures", 0) or 0)
    streak = int(state.get("consecutive_streak", 0) or 0)
    if args.max_recovery_failures > 0 and failures >= args.max_recovery_failures:
        return True
    if args.max_recovery_streak > 0 and streak >= args.max_recovery_streak:
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        fuzzer_config = _load_fuzzer_config(args.fuzzer_config)
    except CampaignError as exc:
        log("ERROR: %s" % exc)
        return 2

    config_top = fuzzer_config.get("top_marker")
    if config_top is not None and config_top != args.top_marker:
        log("ERROR: fuzzer config --top-marker (%r) != campaign "
            "--top-marker (%r)" % (config_top, args.top_marker))
        return 2

    try:
        _validate_restore_conf(
            str(fuzzer_config.get("restore_conf") or ""), args.server_root)
    except CampaignError as exc:
        log("ERROR: %s" % exc)
        return 2

    config_fuse_bin = fuzzer_config.get("orangefs_fuse_bin")
    effective_fuse_bin = (
        posixpath.normpath(config_fuse_bin)
        if config_fuse_bin else ofs_setup.DEFAULT_FUSE_BIN)
    if effective_fuse_bin != args.fuse_bin:
        log("ERROR: fuzzer config --orangefs-fuse-bin (%r -> %r) != campaign "
            "--fuse-bin (%r)" %
            (config_fuse_bin, effective_fuse_bin, args.fuse_bin))
        return 2

    config_trace_root = fuzzer_config.get("orangefs_trace_root")
    effective_trace_root = (
        DEFAULT_TRACE_ROOT if config_trace_root is None
        else str(config_trace_root).strip("/"))
    if effective_trace_root != args.top_marker:
        log("ERROR: fuzzer config --orangefs-trace-root (%r) != campaign "
            "--top-marker (%r)" % (effective_trace_root, args.top_marker))
        return 2

    if not _recovery_source_available(args, fuzzer_config):
        log("ERROR: recovery requires --recovery-seed-source, "
            "--initial-seed-source, or a fuzzer --restore-cmd")
        return 2

    if args.dry_run:
        log("DRY-RUN ok: run_dir=%s mounts=%s servers=%s port=%d fs=%s" %
            (args.run_dir, args.mounts, args.servers, args.port, args.fs_name))
        return 0

    if os.name != "posix":
        log("ERROR: campaign requires a POSIX host")
        return 2
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        log("ERROR: campaign must run as root")
        return 2

    try:
        os.makedirs(args.run_dir, exist_ok=True)
    except OSError as exc:
        log("ERROR: cannot create run-dir %s: %s" % (args.run_dir, exc))
        return 2

    try:
        lock_handle = common._acquire_lock(
            os.path.join(args.run_dir, "campaign.lock"))
    except (CampaignError, OSError) as exc:
        log("ERROR: cannot acquire campaign lock: %s" % exc)
        return 2

    state = None
    old_handlers = common._install_signal_handlers()
    try:
        state = common._load_campaign_state(args.run_dir)
        now = time.time()
        if args.total_fuzz_sec is not None:
            state["target_fuzz_sec"] = float(args.total_fuzz_sec)
        common._print_campaign_state("campaign resume", state)
        if not float(state.get("first_started_at", 0) or 0):
            state["first_started_at"] = now
        state["last_started_at"] = now
        state["last_invocation_fuzz_sec"] = 0.0
        state["next_segment"] = max(1, int(state.get("next_segment", 1) or 1))
        common._write_campaign_state(args.run_dir, state)

        feedback_root = common._feedback_root(args.run_dir, args.feedback_dir)
        prior_summary = common._read_summary(args.run_dir) or {}
        prior_bugs = int(prior_summary.get("bugs", 0) or 0)
        feedback_bugs = common._feedback_bug_count(feedback_root)
        if feedback_bugs is not None and feedback_bugs > prior_bugs:
            prior_bugs = feedback_bugs
        prior_guidance = common._read_guidance(args.run_dir)
        segments_run = 0
        segment = int(state.get("next_segment", 1) or 1)

        while True:
            # 1) Pending recovery always takes precedence over target budget.
            pending = common._read_pending(args.run_dir)
            recovered = False
            if pending is not None:
                reason = str(pending.get("reason") or "pending")
                if not _perform_recovery(
                        args, state, fuzzer_config, reason, segment,
                        seed_source=args.recovery_seed_source):
                    if _limits_reached(args, state):
                        log("ERROR: recovery retry limit reached "
                            "(failures=%d streak=%d)" % (
                                state["consecutive_failures"],
                                state["consecutive_streak"]))
                        return 6
                    time.sleep(1.0)
                    continue
                recovered = True

            # 2) Budget / segment-count completion checks before touching cluster.
            target = float(state.get("target_fuzz_sec", 0.0) or 0.0)
            total = float(state.get("total_fuzz_sec", 0.0) or 0.0)
            if target > 0 and total >= target:
                common._print_campaign_state("complete", state)
                return 0
            if args.max_segments > 0 and segments_run >= args.max_segments:
                common._print_campaign_state("max_segments", state)
                return 0

            # 3) Ensure cluster health (or optional per-segment remount).
            if not recovered:
                if args.remount_each_segment and segments_run > 0:
                    rc = _run_setup(args, remount=True)
                    if rc != 0:
                        common._write_pending(
                            args.run_dir, "remount_failed", segment=segment)
                        state["consecutive_streak"] = int(
                            state.get("consecutive_streak", 0) or 0) + 1
                        common._write_campaign_state(args.run_dir, state)
                        if _limits_reached(args, state):
                            log("ERROR: recovery streak reached on remount")
                            return 6
                        continue
                healthy, why = _cluster_healthy(args)
                if not healthy:
                    log("pre-check unhealthy (%s); scheduling recovery" % why)
                    seed = (args.initial_seed_source
                            if segments_run == 0 else args.recovery_seed_source)
                    if not _perform_recovery(
                            args, state, fuzzer_config,
                            "initial_unhealthy" if segments_run == 0
                            else "precheck_unhealthy",
                            segment, seed_source=seed):
                        if _limits_reached(args, state):
                            log("ERROR: recovery retry limit reached "
                                "(failures=%d streak=%d)" % (
                                    state["consecutive_failures"],
                                    state["consecutive_streak"]))
                            return 6
                        time.sleep(1.0)
                        continue
                    recovered = True

            seg_sec = int(args.segment_sec)
            if target > 0:
                rem = int(math.ceil(target - total))
                seg_sec = max(1, min(seg_sec, rem))

            resume_fb = common._resume_ready(feedback_root)
            if resume_fb and not guidance_exists(guidance_path(args.run_dir)) \
                    and not args.allow_missing_guidance:
                log("ERROR: resume has no guidance_state.json; start a new "
                    "run-dir or pass --allow-missing-guidance")
                return 2

            segment = max(segment, int(state.get("next_segment", 1) or 1))
            base_total = float(state.get("total_fuzz_sec", 0.0) or 0.0)
            base_invocation = float(
                state.get("last_invocation_fuzz_sec", 0.0) or 0.0)
            state["next_segment"] = segment + 1
            state["last_segment"] = segment
            state["last_segment_started_at"] = time.time()
            state["last_segment_elapsed_sec"] = 0.0
            common._write_campaign_state(args.run_dir, state)

            common._clear_summary(args.run_dir)
            common._clear_started_marker(args.run_dir)
            stop_marker = (common._pending_path(args.run_dir)
                           if args.recover_on_bug else "")
            cmd = common._fuzzer_command(
                fuzzer_config,
                run_dir=args.run_dir,
                mounts=args.mounts,
                top_marker=args.top_marker,
                segment_sec=seg_sec,
                feedback_dir=args.feedback_dir,
                resume=resume_fb,
                recover_on_bug=bool(args.recover_on_bug),
                stop_marker=stop_marker,
            )

            campaign_dir = common._campaign_dir(args.run_dir)
            os.makedirs(campaign_dir, exist_ok=True)
            segment_log = os.path.join(
                campaign_dir, "segment-%06d.fuzzer.log" % segment)
            seg_mono = time.monotonic()
            seg_wall_start = time.time()
            proc = None
            outcome = ""
            monitor_details: dict = {}
            log("segment %d: starting %s" % (segment, " ".join(cmd)))
            try:
                with open(segment_log, "ab", buffering=0) as log_handle:
                    log_handle.write(("\n+ %s\n" % " ".join(
                        shlex.quote(part) for part in cmd)).encode("utf-8"))
                    fuzzer_env = os.environ.copy()
                    fuzzer_env["HORCRUX_ORANGEFS_SERVER_ROOT"] = args.server_root
                    popen_kwargs: dict = {
                        "stdout": log_handle,
                        "stderr": subprocess.STDOUT,
                        "stdin": subprocess.DEVNULL,
                        "env": fuzzer_env,
                    }
                    if os.name == "posix":
                        popen_kwargs["start_new_session"] = True
                    proc = subprocess.Popen(cmd, **popen_kwargs)
                outcome = _monitor_orangefs_fuzzer(
                    proc, args, seg_mono,
                    state=state,
                    base_total=base_total,
                    base_invocation=base_invocation,
                    details=monitor_details)
            finally:
                if proc is not None:
                    urgent = outcome in ("hard_timeout", "stalled", "unhealthy")
                    common._stop_fuzzer(
                        proc, args.stop_grace_sec, args.term_grace_sec,
                        urgent=urgent)

            segments_run += 1
            wall_sec = max(0.0, time.monotonic() - seg_mono)
            summary_raw = common._read_summary(args.run_dir)
            summary = summary_raw or {}
            summary_missing = summary_raw is None
            pending_after = common._read_pending(args.run_dir)
            guidance = common._read_guidance(args.run_dir)
            asan = _classify_orangefs_asan_since(seg_wall_start)

            bugs, marker_bug = common._segment_bug_count(
                summary, pending_after, prior_bugs)
            feedback_bugs = common._feedback_bug_count(feedback_root)
            if feedback_bugs is not None:
                bugs = max(bugs, feedback_bugs)
            startup_ok = summary.get("startup_ok", True)
            startup_allowed = common._startup_allowed(summary)
            if not startup_allowed:
                bugs = max(bugs, prior_bugs)
            new_bug = bugs > prior_bugs or marker_bug

            started = (common._fuzzer_started(args.run_dir) or
                       (not summary_missing and startup_allowed))
            if started and not summary.get("guidance_save_error"):
                state["consecutive_failures"] = 0

            elapsed_raw = common._segment_elapsed(
                summary, missing=summary_missing, wall_sec=wall_sec,
                segment_sec=seg_sec, hard_age_sec=args.hard_mount_age_sec)
            if startup_allowed and started:
                prev_ckpt = max(
                    0.0, float(state.get("last_segment_elapsed_sec", 0.0) or 0.0))
                elapsed = max(elapsed_raw, prev_ckpt)
            else:
                elapsed = 0.0
            state["total_fuzz_sec"] = base_total + elapsed
            state["last_invocation_fuzz_sec"] = base_invocation + elapsed
            state["last_segment_elapsed_sec"] = elapsed
            state["last_segment_stopped_at"] = time.time()
            state["last_stopped_at"] = state["last_segment_stopped_at"]
            common._write_campaign_state(args.run_dir, state)

            progress = common._segment_progress(
                summary, state, asan=asan, new_bug=new_bug,
                outcome=outcome, returncode=proc.returncode,
                segment_sec=seg_sec)
            common._update_progress_baselines(state, summary)

            record = {
                "segment": segment,
                "outcome": outcome,
                "fuzzer_returncode": proc.returncode,
                "used_recovery": recovered,
                "recovery_reason": "",
                "suspected_bug": bool(new_bug or asan == "real"),
                "new_bug": new_bug,
                "bugs": bugs,
                "progress": progress,
                "elapsed_sec": elapsed,
                "total_fuzz_sec": state.get("total_fuzz_sec", 0.0),
                "remaining_fuzz_sec": state.get("remaining_fuzz_sec", 0.0),
                "summary": summary,
                "summary_missing": summary_missing,
                "stop_reason": summary.get("stop_reason"),
                "fuzzer_started": started,
                "coverage_epoch": state.get("coverage_epoch", 1),
                "bug_from_marker": marker_bug,
                "pending": pending_after or {},
                "guidance": guidance,
                "asan": asan,
            }
            if monitor_details.get("unhealthy_reason"):
                record["unhealthy_reason"] = monitor_details["unhealthy_reason"]

            if asan == "real":
                try:
                    record["asan_logs"] = _preserve_orangefs_asan_logs(
                        args.run_dir, segment, seg_wall_start)
                except OSError as exc:
                    record["asan_logs"] = {
                        "segment": segment, "logs": [],
                        "error": str(exc), "saved_at": time.time(),
                    }
            if not startup_allowed:
                try:
                    record["startup_evidence"] = common._preserve_startup_evidence(
                        args.run_dir, segment)
                except OSError as exc:
                    record["startup_evidence"] = {
                        "segment": segment, "files": [],
                        "error": str(exc), "saved_at": time.time(),
                    }

            if not args.ignore_collector_failures:
                cf = _has_collector_failure(summary)
                if cf:
                    record["action"] = "stop"
                    common._write_segment_record(args, record)
                    log("ERROR: collector failure detected: %s" % cf)
                    return 6

            recovery_reason = _recovery_reason_for(
                asan, new_bug, outcome, args)
            mount_fail = common._mount_failure_kind(outcome, summary)

            guidance_expected = (
                not args.allow_missing_guidance and
                (prior_guidance is not None or
                 (startup_allowed and not mount_fail and
                  (not recovery_reason or new_bug)))
            )
            guidance_missing = (guidance is None and guidance_expected)
            guidance_regressed = False
            regressed_weight = ""
            if guidance is not None and prior_guidance is not None:
                regressed_weight = common._weights_regressed(
                    prior_guidance["weights"], guidance["weights"])
                guidance_regressed = bool(
                    guidance["max_period"] + 1e-9 <
                    prior_guidance["max_period"] or
                    guidance["update_count"] <
                    prior_guidance["update_count"] or
                    regressed_weight)

            if asan == "real" and not args.recover_on_asan:
                record["recovery_reason"] = "asan_real_disabled"
                record["action"] = "stop"
                common._write_segment_record(args, record)
                log("real AddressSanitizer report; recovery disabled; stopping")
                return 4

            if new_bug and not args.recover_on_bug:
                record["recovery_reason"] = "bug_recovery_disabled"
                record["action"] = "stop"
                common._write_segment_record(args, record)
                log("new bug count %d > %d; stopping" % (bugs, prior_bugs))
                return 3

            if guidance_missing or guidance_regressed:
                record["recovery_reason"] = recovery_reason
                record["action"] = (
                    "recovery_before_stop" if recovery_reason else "stop")
                common._write_segment_record(args, record)
                if guidance_missing:
                    log("ERROR: guidance_state.json missing after segment %d" %
                        segment)
                else:
                    log("ERROR: guidance regressed across segments%s" %
                        ((" (weight %s)" % regressed_weight)
                         if regressed_weight else ""))
                if recovery_reason:
                    _perform_recovery(
                        args, state, fuzzer_config, recovery_reason, segment,
                        seed_source=args.recovery_seed_source)
                return 6

            if not recovery_reason and outcome == "hard_timeout" and \
                    not args.recover_on_timeout:
                record["recovery_reason"] = "timeout_recovery_disabled"
                record["action"] = "stop"
                common._write_segment_record(args, record)
                log("ERROR: hard mount-age timeout and recovery disabled")
                return 6

            if not recovery_reason and outcome == "stalled" and \
                    not args.recover_on_stall:
                record["recovery_reason"] = "stall_recovery_disabled"
                record["action"] = "stop"
                common._write_segment_record(args, record)
                log("ERROR: fuzzer stalled and recovery disabled")
                return 6

            unexpected_stop = common._unexpected_stop_reason(
                outcome, summary, new_bug)
            fuzzer_failed = (
                bool(summary.get("guidance_save_error")) or
                bool(unexpected_stop) or
                (outcome == "exited" and proc.returncode not in (0, None)
                 and startup_allowed and not mount_fail)
            )

            if not startup_allowed and not recovery_reason:
                record["recovery_reason"] = "startup_inconsistent"
                record["action"] = (
                    "recovery" if args.recover_on_startup_refusal else "stop")
                common._write_segment_record(args, record)
                if not args.recover_on_startup_refusal:
                    log("ERROR: startup refused and recovery disabled")
                    return 6
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                pending_reason = (
                    "recovery_startup" if recovered else "startup_inconsistent")
                common._write_pending(
                    args.run_dir, pending_reason, segment=segment)
                prior_bugs = max(prior_bugs, bugs)
                if guidance is not None:
                    prior_guidance = guidance
                common._write_campaign_state(args.run_dir, state)
                if _limits_reached(args, state):
                    log("ERROR: recovery retry limit reached after startup "
                        "refusal")
                    return 6
                continue

            if fuzzer_failed and not recovery_reason:
                record["recovery_reason"] = "fuzzer_failure"
                record["action"] = "recovery" if recovered else "stop"
                if unexpected_stop:
                    record["unexpected_stop"] = unexpected_stop
                common._write_segment_record(args, record)
                log("ERROR: fuzzer failed: outcome=%s returncode=%s "
                    "startup_allowed=%s unexpected_stop=%s" % (
                        outcome, proc.returncode, startup_allowed,
                        unexpected_stop or "-"))
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                    state["consecutive_streak"] = int(
                        state.get("consecutive_streak", 0) or 0) + 1
                    common._write_pending(
                        args.run_dir, "recovery_startup", segment=segment)
                    common._write_campaign_state(args.run_dir, state)
                    if _limits_reached(args, state):
                        log("ERROR: recovery retry limit reached after fuzzer "
                            "failure")
                        return 6
                    continue
                return 6

            if recovery_reason:
                record["recovery_reason"] = recovery_reason
                record["action"] = "recovery"
                if mount_fail:
                    record["mount_failure"] = mount_fail
                common._write_segment_record(args, record)
                common._write_pending(
                    args.run_dir, recovery_reason, segment=segment,
                    new_bug=new_bug, bugs=bugs)
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                common._write_campaign_state(args.run_dir, state)
                prior_bugs = max(prior_bugs, bugs)
                if guidance is not None:
                    prior_guidance = guidance
                if _limits_reached(args, state):
                    log("ERROR: recovery streak reached (%s)" % recovery_reason)
                    return 6
                continue

            if mount_fail:
                count, escalate, streak_limit = common._register_mount_failure(
                    state, progress, args)
                record["mount_failure"] = mount_fail
                record["mount_failure_count"] = count
                if escalate or streak_limit:
                    record["recovery_reason"] = mount_fail
                    record["action"] = "recovery"
                    common._write_segment_record(args, record)
                    common._write_pending(
                        args.run_dir, mount_fail, segment=segment,
                        outcome=outcome, stop_reason=summary.get("stop_reason"))
                    common._write_campaign_state(args.run_dir, state)
                    prior_bugs = max(prior_bugs, bugs)
                    if guidance is not None:
                        prior_guidance = guidance
                    if streak_limit:
                        log("ERROR: max recovery streak reached (%s)" %
                            mount_fail)
                        return 6
                    continue
                record["action"] = "client_remount"
                common._write_segment_record(args, record)
                common._write_campaign_state(args.run_dir, state)
                prior_bugs = max(prior_bugs, bugs)
                if guidance is not None:
                    prior_guidance = guidance
                log("mount failure #%d (%s); attempting client --remount" %
                    (count, mount_fail))
                rc = _run_setup(args, remount=True)
                if rc != 0:
                    common._write_pending(
                        args.run_dir, "remount_failed", segment=segment)
                continue

            record["action"] = "continue"
            common._write_segment_record(args, record)
            state["consecutive_streak"] = 0
            state["consecutive_failures"] = 0
            state["consecutive_mount_failures"] = 0
            prior_bugs = max(prior_bugs, bugs)
            if guidance is not None:
                prior_guidance = guidance
            common._write_campaign_state(args.run_dir, state)
            if startup_ok is False and startup_allowed:
                log("fuzzer startup check found differences; continuing with "
                    "dirty baseline")
    except KeyboardInterrupt:
        log("interrupted by signal")
        return 130
    except CampaignError as exc:
        log("ERROR: %s" % exc)
        return 6
    except (OSError, TypeError, ValueError) as exc:
        log("ERROR: campaign error: %s" % exc)
        return 2
    finally:
        if state is not None:
            state["last_stopped_at"] = time.time()
            try:
                common._write_campaign_state(args.run_dir, state)
                common._print_campaign_state("campaign stopped", state)
            except Exception as exc:
                log("could not write campaign state: %s" % exc)
        try:
            lock_handle.close()
        except Exception:
            pass
        common._restore_signal_handlers(old_handlers)


if __name__ == "__main__":
    raise SystemExit(main())
