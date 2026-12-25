#!/usr/bin/env python3
"""Segmented HMDFS campaign for the single-host three-agent (local3) setup.

HMDFS mounts are kernel stackable mounts paired with three userspace
``hmdfs_agent_local3`` processes sharing 127.0.0.1 on consecutive ports
(``base_port``, ``base_port+1``, ``base_port+2``).  A segment is a
checkpoint/recovery unit with 10-second provisional ``total_fuzz_sec``
checkpoints so a VM crash loses at most the last checkpoint interval.

Normal segments reuse the existing HMDFS mounts and agents.  Only mount or
agent failures trigger a soft remount (preserving the current sources), and
recovery uses ``restore_hmdfs.sh`` (offline stop-agent / unmount / 3-source
rsync / remount / start-agent) followed by ``setup_hmdfs.py --check --wait
--settle`` to confirm all three peers are online in ``device_view``.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import time

import campaign_common as common
from restore import setup_hmdfs as hmdfs_setup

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
# HMDFS oracle can take up to 70s (30 + 4 * 10s) after a single-round
# operation timeout (360s), so keep the stall watchdog above 360 + 70s.
DEFAULT_STALL_SEC = 480.0
DEFAULT_FUZZ_CHECKPOINT_INTERVAL_SEC = 10.0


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
    if common._option_value(args, "--dfs-type") != "hmdfs":
        raise CampaignError("HMDFS campaign requires --dfs-type hmdfs")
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
            "HMDFS campaign requires --trace-bin in fuzzer config")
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
        "dfs_type": "hmdfs",
        "top_marker": common._option_value(args, "--top-marker"),
        "trace_bin": trace_bin,
        "dag_bin": dag_bin,
    }


def _run_setup(args: argparse.Namespace, *, remount: bool = False,
               check: bool = False, wait: bool = False,
               settle: bool = False,
               restore_from_baseline: bool = False,
               seed_sources: list[str] | None = None) -> None:
    command = [
        sys.executable, args.setup_path,
        "--mounts", *args.mounts,
        "--sources", *args.setup_sources,
        "--caches", *args.setup_caches,
        "--baselines", *args.setup_baselines,
        "--agent-logs", *args.setup_agent_logs,
        "--agent-bin", args.setup_agent_bin,
        "--agent-pattern", args.setup_agent_pattern,
        "--cids", args.setup_cids,
        "--init-ip", args.setup_init_ip,
        "--base-port", str(args.setup_base_port),
        "--top-name", args.top_marker,
        "--agent-stagger-sec", str(args.agent_stagger_sec),
        "--agent-exit-timeout-sec", str(args.agent_exit_timeout_sec),
        "--mount-timeout-sec", str(args.mount_timeout_sec),
        "--umount-timeout-sec", str(args.umount_timeout_sec),
        "--rsync-timeout-sec", str(args.rsync_timeout_sec),
        "--verify-timeout-sec", str(args.verify_timeout_sec),
        "--peer-settle-sec", str(args.peer_settle_sec),
    ]
    if remount:
        command.append("--remount")
    if restore_from_baseline:
        command.append("--restore-from-baseline")
    if check:
        command.append("--check")
    if wait:
        command.append("--wait")
    if settle:
        command.append("--settle")
    if seed_sources:
        command.extend(["--seed-sources", *seed_sources])
    if getattr(args, "allow_lazy_umount", False):
        command.append("--allow-lazy-umount")
    timeout = float(args.setup_timeout_sec)
    campaign_dir = common._campaign_dir(args.run_dir)
    os.makedirs(campaign_dir, exist_ok=True)
    log_path = os.path.join(campaign_dir, "setup-hmdfs.log")
    log("+ " + " ".join(shlex.quote(part) for part in command))
    start = time.monotonic()
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("\n+ %s\n" % " ".join(
            shlex.quote(part) for part in command))
        handle.flush()
        try:
            result = subprocess.run(
                command, stdout=handle, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - start
            raise CampaignError(
                "setup_hmdfs timed out after %.0fs (elapsed %s)" %
                (timeout, common._format_seconds(elapsed))) from exc
        except OSError as exc:
            raise CampaignError("cannot run setup_hmdfs: %s" % exc) from exc
    elapsed = time.monotonic() - start
    if result.returncode != 0:
        raise CampaignError(
            "setup_hmdfs failed with status %d after %s; see %s" %
            (result.returncode, common._format_seconds(elapsed), log_path))
    log("setup_hmdfs complete: remount=%s check=%s seed=%s elapsed=%s" %
        (remount, check, bool(seed_sources),
         common._format_seconds(elapsed)))


def _check_hmdfs(args: argparse.Namespace) -> tuple[bool, list[str]]:
    try:
        return hmdfs_setup.health(
            args.mounts,
            agent_pattern=args.setup_agent_pattern,
            cids=args.setup_cid_list,
            base_port=args.setup_base_port,
            init_ip=args.setup_init_ip,
            top_name=args.top_marker,
            check_ports=True,
            check_peers=True,
        )
    except OSError as exc:
        return False, [str(exc)]


def _fast_health(args: argparse.Namespace) -> tuple[bool, list[str]]:
    try:
        return hmdfs_setup.health(
            args.mounts,
            agent_pattern=args.setup_agent_pattern,
            cids=args.setup_cid_list,
            base_port=args.setup_base_port,
            init_ip=args.setup_init_ip,
            top_name=args.top_marker,
            check_ports=False,
            check_peers=False,
        )
    except OSError as exc:
        return False, [str(exc)]


def _remount_hmdfs(args: argparse.Namespace) -> None:
    last_error = None
    for attempt in range(args.max_remount_failures + 1):
        try:
            _run_setup(args, remount=True)
            healthy, errors = _check_hmdfs(args)
            if not healthy:
                raise CampaignError(
                    "HMDFS cluster unhealthy after remount: %s" %
                    "; ".join(errors))
            return
        except CampaignError as exc:
            last_error = exc
            log("HMDFS remount attempt %d failed: %s" %
                (attempt + 1, exc))
    raise CampaignError("HMDFS remount failed: %s" % last_error)


def _recovery_source_available(args: argparse.Namespace,
                               fuzzer_config: dict) -> bool:
    return bool(args.recovery_seed_sources or args.initial_seed_sources or
                fuzzer_config.get("restore_cmd"))


def _perform_recovery(args: argparse.Namespace, state: dict,
                      fuzzer_config: dict, reason: str,
                      segment: int) -> bool:
    common._write_pending(args.run_dir, reason, segment=segment)
    log("HMDFS recovery started: reason=%s segment=%d" % (reason, segment))
    start = time.monotonic()
    try:
        if args.recovery_seed_sources:
            _run_setup(args, remount=True,
                       seed_sources=args.recovery_seed_sources)
        elif fuzzer_config.get("restore_cmd"):
            # restore_hmdfs.sh stops agents, unmounts, rsyncs all three
            # baselines to sources, drops caches, remounts, and starts the
            # three local3 agents.  setup_hmdfs.py then waits for listen
            # ports, merge_view, and all device_view/<cid> peers plus settle.
            common._run_fuzzer_restore(args, fuzzer_config)
            _run_setup(args, check=True, wait=True, settle=True)
        elif args.initial_seed_sources:
            _run_setup(args, remount=True,
                       seed_sources=args.initial_seed_sources)
        else:
            raise CampaignError(
                "HMDFS recovery needs --recovery-seed-sources or a fuzzer "
                "--restore-cmd")
        healthy, errors = _check_hmdfs(args)
        if not healthy:
            raise CampaignError(
                "HMDFS cluster unhealthy after recovery: %s" %
                "; ".join(errors))
        common._clear_pending(args.run_dir)
    except CampaignError as exc:
        elapsed = time.monotonic() - start
        state["total_recovery_sec"] = float(
            state.get("total_recovery_sec", 0) or 0) + elapsed
        state["total_recoveries"] = int(
            state.get("total_recoveries", 0) or 0) + 1
        state["consecutive_failures"] = int(
            state.get("consecutive_failures", 0) or 0) + 1
        state["consecutive_streak"] = int(
            state.get("consecutive_streak", 0) or 0) + 1
        state["last_recovery_reason"] = reason
        common._write_campaign_state(args.run_dir, state)
        log("HMDFS recovery failed after %s: %s" %
            (common._format_seconds(elapsed), exc))
        return False
    elapsed = time.monotonic() - start
    state["total_recovery_sec"] = float(
        state.get("total_recovery_sec", 0) or 0) + elapsed
    state["total_recoveries"] = int(
        state.get("total_recoveries", 0) or 0) + 1
    state["consecutive_mount_failures"] = 0
    state["last_recovery_reason"] = reason
    common._write_campaign_state(args.run_dir, state)
    log("HMDFS recovery complete: reason=%s segment=%d elapsed=%s" %
        (reason, segment, common._format_seconds(elapsed)))
    return True


def _recovery_reason_for(asan: str, new_bug: bool, outcome: str,
                         args: argparse.Namespace) -> str:
    del asan
    if new_bug and args.recover_on_bug:
        return "bug"
    if outcome == "stalled" and args.recover_on_stall:
        return "stalled"
    if outcome == "hard_timeout" and args.recover_on_timeout:
        return "hard_timeout"
    return ""


def _needs_soft_remount(state: dict) -> bool:
    try:
        return int(state.get("consecutive_mount_failures", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def _collector_failures(summary: dict) -> int:
    try:
        return max(0, int(summary.get("trace_ready_failures", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _file_signature(path: str):
    try:
        stat = os.stat(path)
        return (stat.st_mtime_ns, stat.st_size)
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


def _monitor_hmdfs_fuzzer(proc: subprocess.Popen,
                          args: argparse.Namespace,
                          mount_start: float, *,
                          state: dict | None = None,
                          base_total: float = 0.0,
                          base_invocation: float = 0.0) -> str:
    """Watch an HMDFS segment without blocking on any HMDFS mount.

    Three timeouts are layered:
      - operation timeout inside the fuzzer (single round client execution);
      - stall watchdog on consistency.csv (oracle/restore/startup hang);
      - segment hard age (last-resort segment watchdog).

    When ``state`` is given, progress is checkpointed periodically while the
    fuzzer is running so a VM crash only loses the last checkpoint interval.
    """
    deadline = (mount_start + args.hard_mount_age_sec
                if args.hard_mount_age_sec > 0 else None)
    interval = max(0.2, float(args.health_interval_sec))
    progress_path = os.path.join(args.run_dir, "consistency.csv")
    checkpoint_interval = float(
        getattr(args, "fuzz_checkpoint_interval_sec", 0.0) or 0.0)
    checkpointing = state is not None and checkpoint_interval > 0
    started = False
    last_progress = None
    last_signature = None
    started_at = None
    next_checkpoint = None
    checkpoint_warned = False
    while True:
        if proc.poll() is not None:
            return "exited"
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return "hard_timeout"
        if not started:
            if common._fuzzer_started(args.run_dir):
                started = True
                last_progress = now
                last_signature = _file_signature(progress_path)
                if checkpointing:
                    started_at = _read_fuzzer_started_at(args.run_dir)
                    if started_at is not None:
                        next_checkpoint = now + checkpoint_interval
            elif args.stall_timeout_sec > 0 and \
                    now - mount_start >= args.stall_timeout_sec:
                return "stalled"
        else:
            if checkpointing and started_at is None:
                started_at = _read_fuzzer_started_at(args.run_dir)
                if started_at is not None:
                    next_checkpoint = now + checkpoint_interval
            signature = _file_signature(progress_path)
            if signature != last_signature:
                last_signature = signature
                last_progress = now
            elif args.stall_timeout_sec > 0 and \
                    now - last_progress >= args.stall_timeout_sec:
                return "stalled"
        healthy, _errors = _fast_health(args)
        if proc.poll() is not None:
            return "exited"
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return "hard_timeout"
        if not healthy:
            return "unhealthy"
        if checkpointing and started_at is not None and \
                next_checkpoint is not None and now >= next_checkpoint:
            try:
                _write_fuzz_checkpoint(
                    args, state, base_total, base_invocation,
                    time.time() - started_at)
            except Exception as exc:
                if not checkpoint_warned:
                    checkpoint_warned = True
                    log("warning: fuzz checkpoint write failed: %s" % exc)
            next_checkpoint = now + checkpoint_interval
        remaining = (deadline - now) if deadline is not None else interval
        time.sleep(max(0.0, min(interval, remaining)))


def _duration_arg(value: str, *, allow_zero: bool = False) -> int:
    try:
        return common._duration(value, allow_zero=allow_zero)
    except argparse.ArgumentTypeError:
        raise
    except (OverflowError, ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(
            "invalid duration: %r" % value) from exc


def _paths_overlap(path_a: str, path_b: str) -> bool:
    try:
        common_prefix = os.path.commonpath([path_a, path_b])
    except ValueError:
        return False
    return common_prefix == path_a or common_prefix == path_b


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--feedback-dir", default="")
    parser.add_argument("--mounts", nargs=3, required=True,
                        metavar=("A", "B", "C"))
    parser.add_argument("--top-marker", default=hmdfs_setup.DEFAULT_TOP_NAME)
    parser.add_argument("--fuzzer-config", required=True)
    parser.add_argument("--segment-sec", type=_duration_arg,
                        default=DEFAULT_SEGMENT_SEC)
    parser.add_argument("--total-sec", type=lambda value:
                        _duration_arg(value, allow_zero=True), default=0)
    parser.add_argument("--total-fuzz-sec", type=lambda value:
                        _duration_arg(value, allow_zero=True), default=None,
                        help="cumulative fuzzing budget; omitted keeps state; "
                             "0 clears it")
    parser.add_argument("--hard-mount-age-sec", type=float,
                        default=DEFAULT_HARD_AGE_SEC,
                        help="segment watchdog; 0 disables")
    parser.add_argument("--stall-timeout-sec", type=float,
                        default=DEFAULT_STALL_SEC,
                        help="no new consistency.csv round; 0 disables")
    parser.add_argument("--health-interval-sec", type=float, default=5.0)
    parser.add_argument(
        "--fuzz-checkpoint-interval-sec", type=float,
        default=DEFAULT_FUZZ_CHECKPOINT_INTERVAL_SEC,
        help="checkpoint provisional total_fuzz_sec while fuzzing; "
             "0 disables")
    parser.add_argument("--setup-path", default="")
    parser.add_argument("--setup-sources", nargs=3,
                        default=list(hmdfs_setup.DEFAULT_SOURCES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--setup-caches", nargs=3,
                        default=list(hmdfs_setup.DEFAULT_CACHES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--setup-baselines", nargs=3,
                        default=list(hmdfs_setup.DEFAULT_BASELINES),
                        metavar=("A", "B", "C"))
    parser.add_argument("--setup-agent-logs", nargs=3,
                        default=list(hmdfs_setup.DEFAULT_AGENT_LOGS),
                        metavar=("A", "B", "C"))
    parser.add_argument("--setup-agent-bin",
                        default=hmdfs_setup.DEFAULT_AGENT_BIN)
    parser.add_argument("--setup-agent-pattern",
                        default=hmdfs_setup.DEFAULT_AGENT_PATTERN)
    parser.add_argument("--setup-cids", required=True,
                        help="three semicolon-separated HMDFS CIDs")
    parser.add_argument("--setup-init-ip",
                        default=hmdfs_setup.DEFAULT_INIT_IP)
    parser.add_argument("--setup-base-port", type=int,
                        default=hmdfs_setup.DEFAULT_BASE_PORT)
    parser.add_argument("--setup-timeout-sec", type=float, default=540.0)
    parser.add_argument("--agent-stagger-sec", type=float, default=3.0)
    parser.add_argument("--agent-exit-timeout-sec", type=float, default=10.0)
    parser.add_argument("--mount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--umount-timeout-sec", type=float, default=30.0)
    parser.add_argument("--rsync-timeout-sec", type=float, default=60.0)
    parser.add_argument("--verify-timeout-sec", type=float, default=45.0)
    parser.add_argument("--peer-settle-sec", type=float, default=3.0)
    parser.add_argument("--allow-lazy-umount", action="store_true",
                        help="allow umount -l fallback when umount -f "
                             "leaves the mount busy")
    parser.add_argument("--initial-setup", action="store_true")
    parser.add_argument("--initial-seed-sources", nargs=3, default=None,
                        metavar=("S0", "S1", "S2"))
    parser.add_argument("--recovery-seed-sources", nargs=3, default=None,
                        metavar=("S0", "S1", "S2"))
    parser.add_argument("--stop-grace-sec", type=float, default=30.0)
    parser.add_argument("--term-grace-sec", type=float, default=10.0)
    parser.add_argument("--max-remount-failures", type=int, default=1)
    parser.add_argument("--max-recovery-failures", type=int, default=3)
    parser.add_argument("--max-recovery-streak", type=int, default=10)
    parser.add_argument("--mount-failure-escalate-after", type=int, default=2)
    parser.add_argument("--continue-on-bug", action="store_true",
                        help="deprecated; recovery is enabled by default")
    parser.add_argument("--recover-on-bug", dest="recover_on_bug",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-bug", dest="recover_on_bug",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-timeout", dest="recover_on_timeout",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-timeout", dest="recover_on_timeout",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--recover-on-stall", dest="recover_on_stall",
                        action="store_true", default=True)
    parser.add_argument("--no-recover-on-stall", dest="recover_on_stall",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--ignore-collector-failures", action="store_true")
    parser.add_argument("--allow-missing-guidance", action="store_true")
    args = parser.parse_args(argv)

    if not args.top_marker or "/" in args.top_marker or \
            args.top_marker in (".", ".."):
        parser.error("--top-marker must be a single path component")
    if args.segment_sec <= 0:
        parser.error("--segment-sec must be positive")
    if not math.isfinite(args.hard_mount_age_sec) or \
            args.hard_mount_age_sec < 0:
        parser.error("--hard-mount-age-sec must be finite and >= 0")
    if args.hard_mount_age_sec > 0 and \
            args.segment_sec >= args.hard_mount_age_sec:
        parser.error("--segment-sec must be below --hard-mount-age-sec")
    if not math.isfinite(args.stall_timeout_sec) or \
            args.stall_timeout_sec < 0:
        parser.error("--stall-timeout-sec must be finite and >= 0")
    if not math.isfinite(args.health_interval_sec) or \
            args.health_interval_sec <= 0:
        parser.error("--health-interval-sec must be positive")
    if not math.isfinite(args.fuzz_checkpoint_interval_sec) or \
            args.fuzz_checkpoint_interval_sec < 0:
        parser.error("--fuzz-checkpoint-interval-sec must be finite and >= 0")
    for label, value, allow_zero in (
        ("--setup-timeout-sec", args.setup_timeout_sec, False),
        ("--agent-stagger-sec", args.agent_stagger_sec, True),
        ("--agent-exit-timeout-sec", args.agent_exit_timeout_sec, False),
        ("--mount-timeout-sec", args.mount_timeout_sec, False),
        ("--umount-timeout-sec", args.umount_timeout_sec, False),
        ("--rsync-timeout-sec", args.rsync_timeout_sec, False),
        ("--verify-timeout-sec", args.verify_timeout_sec, True),
        ("--peer-settle-sec", args.peer_settle_sec, True),
        ("--stop-grace-sec", args.stop_grace_sec, True),
        ("--term-grace-sec", args.term_grace_sec, True),
    ):
        if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
            parser.error("%s must be a valid %s number" %
                         (label, "non-negative" if allow_zero else "positive"))
    if args.max_remount_failures < 0:
        parser.error("--max-remount-failures must be >= 0")
    if args.max_recovery_failures < 0:
        parser.error("--max-recovery-failures must be >= 0")
    if args.max_recovery_streak < 0:
        parser.error("--max-recovery-streak must be >= 0")
    if args.mount_failure_escalate_after < 1:
        parser.error("--mount-failure-escalate-after must be >= 1")
    if args.continue_on_bug and args.recover_on_bug:
        parser.error("--continue-on-bug requires --no-recover-on-bug")
    if args.initial_seed_sources and not args.initial_setup:
        parser.error("--initial-seed-sources requires --initial-setup")
    try:
        args.setup_cid_list = hmdfs_setup.parse_cids(
            args.setup_cids, expected=3)
        args.setup_init_ip = hmdfs_setup.validate_init_ip(args.setup_init_ip)
        args.setup_base_port = hmdfs_setup.validate_base_port(
            args.setup_base_port, node_num=3)
    except ValueError as exc:
        parser.error(str(exc))

    args.run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    if args.feedback_dir:
        args.feedback_dir = os.path.abspath(
            os.path.expanduser(args.feedback_dir))
    args.mounts = [os.path.abspath(os.path.expanduser(path))
                   for path in args.mounts]
    args.setup_sources = [os.path.abspath(os.path.expanduser(path))
                          for path in args.setup_sources]
    args.setup_caches = [os.path.abspath(os.path.expanduser(path))
                         for path in args.setup_caches]
    args.setup_baselines = [os.path.abspath(os.path.expanduser(path))
                            for path in args.setup_baselines]
    args.setup_agent_logs = [os.path.abspath(os.path.expanduser(path))
                             for path in args.setup_agent_logs]
    args.setup_agent_bin = os.path.abspath(
        os.path.expanduser(args.setup_agent_bin))

    if "local3" not in os.path.basename(args.setup_agent_bin) or \
            "<FILL_" in args.setup_agent_bin:
        parser.error(
            "--setup-agent-bin basename must contain 'local3': %s" %
            args.setup_agent_bin)
    if not args.setup_agent_pattern or \
            any(ch in args.setup_agent_pattern for ch in "\r\n\0") or \
            any(ch.isspace() for ch in args.setup_agent_pattern) or \
            "<FILL_" in args.setup_agent_pattern or \
            "local3" not in args.setup_agent_pattern:
        parser.error(
            "--setup-agent-pattern must contain 'local3' without whitespace: %s"
            % args.setup_agent_pattern)

    for label, group in (
        ("--mounts", args.mounts),
        ("--setup-sources", args.setup_sources),
        ("--setup-caches", args.setup_caches),
        ("--setup-baselines", args.setup_baselines),
        ("--setup-agent-logs", args.setup_agent_logs),
    ):
        if len(set(group)) != 3:
            parser.error("%s values must be distinct" % label)
        for path in group:
            if os.path.dirname(path) == path:
                parser.error("%s must not contain filesystem root: %s" %
                             (label, path))

    disjoint = [
        ("mount[%d]" % i, p) for i, p in enumerate(args.mounts)
    ] + [
        ("source[%d]" % i, p) for i, p in enumerate(args.setup_sources)
    ] + [
        ("cache[%d]" % i, p) for i, p in enumerate(args.setup_caches)
    ] + [
        ("baseline[%d]" % i, p) for i, p in enumerate(args.setup_baselines)
    ]
    for i in range(len(disjoint)):
        label_a, path_a = disjoint[i]
        for j in range(i + 1, len(disjoint)):
            label_b, path_b = disjoint[j]
            if _paths_overlap(path_a, path_b):
                parser.error("%s and %s must not contain each other" %
                             (label_a, label_b))
    for i, log_path in enumerate(args.setup_agent_logs):
        for label, p in disjoint:
            if _paths_overlap(log_path, p):
                parser.error(
                    "agent-log[%d] and %s must not contain each other" %
                    (i, label))
    for field_name, target in (("--run-dir", args.run_dir),
                               ("--feedback-dir", args.feedback_dir)):
        if not target:
            continue
        for label, p in disjoint:
            if _paths_overlap(target, p):
                parser.error("%s and %s must not contain each other" %
                             (field_name, label))

    if args.initial_seed_sources:
        args.initial_seed_sources = [
            os.path.abspath(os.path.expanduser(path))
            for path in args.initial_seed_sources
        ]
        for idx, path in enumerate(args.initial_seed_sources):
            if not os.path.isdir(path):
                parser.error("--initial-seed-sources is not a directory: %s" %
                             path)
            for label, p in disjoint:
                if _paths_overlap(path, p):
                    parser.error(
                        "--initial-seed-sources[%d] and %s must not contain "
                        "each other" % (idx, label))
    if args.recovery_seed_sources:
        args.recovery_seed_sources = [
            os.path.abspath(os.path.expanduser(path))
            for path in args.recovery_seed_sources
        ]
        for idx, path in enumerate(args.recovery_seed_sources):
            if not os.path.isdir(path):
                parser.error("--recovery-seed-sources is not a directory: %s" %
                             path)
            for label, p in disjoint:
                if _paths_overlap(path, p):
                    parser.error(
                        "--recovery-seed-sources[%d] and %s must not contain "
                        "each other" % (idx, label))
    if not args.setup_path:
        here = os.path.dirname(os.path.abspath(__file__))
        args.setup_path = os.path.join(here, "restore", "setup_hmdfs.py")
    args.setup_path = os.path.abspath(os.path.expanduser(args.setup_path))
    if not os.path.isfile(args.setup_path):
        parser.error("setup_hmdfs.py not found: %s" % args.setup_path)
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if os.name != "posix":
        log("campaign requires a POSIX host")
        return 2
    if os.geteuid() != 0:
        log("campaign must run as root")
        return 2
    try:
        os.makedirs(args.run_dir, exist_ok=True)
    except OSError as exc:
        log("cannot create run-dir %s: %s" % (args.run_dir, exc))
        return 2
    feedback_root = common._feedback_root(args.run_dir, args.feedback_dir)
    try:
        lock = common._acquire_lock(
            os.path.join(args.run_dir, "campaign.lock"))
    except (CampaignError, OSError) as exc:
        log("cannot acquire campaign lock: %s" % exc)
        return 2
    state = None
    previous_signals = common._install_signal_handlers()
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
        state["next_segment"] = max(
            1, int(state.get("next_segment", 1) or 1))
        common._write_campaign_state(args.run_dir, state)

        fuzzer_config = _load_fuzzer_config(args.fuzzer_config)
        config_top = fuzzer_config.get("top_marker")
        if config_top is not None and config_top != args.top_marker:
            log("fuzzer config --top-marker %r does not match campaign "
                "--top-marker %r" % (config_top, args.top_marker))
            return 2
        if not _recovery_source_available(args, fuzzer_config):
            log("recovery requires --recovery-seed-sources, "
                "--initial-seed-sources, or a fuzzer --restore-cmd")
            return 2

        pending = common._read_pending(args.run_dir)
        if args.initial_setup:
            if common._initial_run_state_exists(args.run_dir, feedback_root):
                log("--initial-setup requires a fresh run-dir/feedback-dir")
                return 2
            _run_setup(args, remount=True,
                       seed_sources=args.initial_seed_sources)
        elif not pending:
            # A pending recovery owns the next restore/remount action.  Do not
            # reject unhealthy mounts/agents before giving recovery a chance.
            healthy, errors = _check_hmdfs(args)
            if not healthy:
                log("HMDFS cluster is not ready: %s" % "; ".join(errors))
                log("run setup_hmdfs.py --remount or pass --initial-setup")
                return 2

        if pending:
            log("found pending recovery from a previous campaign: %s" %
                (pending.get("reason") or "unknown"))
        prior_summary = common._read_summary(args.run_dir) or {}
        prior_bugs = int(prior_summary.get("bugs", 0) or 0)
        feedback_bugs = common._feedback_bug_count(feedback_root)
        if feedback_bugs is not None and feedback_bugs > prior_bugs:
            prior_bugs = feedback_bugs
        previous_guidance = common._read_guidance(args.run_dir)
        segment = int(state.get("next_segment", 1) or 1)
        invocation_start = time.monotonic()

        while True:
            pending = common._read_pending(args.run_dir)
            recovered = False
            if pending:
                reason = str(pending.get("reason") or "pending")
                log("pending recovery: reason=%s segment=%d" %
                    (reason, segment))
                if not _perform_recovery(args, state, fuzzer_config,
                                         reason, segment):
                    failures = int(
                        state.get("consecutive_failures", 0) or 0)
                    streak = int(
                        state.get("consecutive_streak", 0) or 0)
                    if (args.max_recovery_failures > 0 and
                            failures >= args.max_recovery_failures) or \
                            (args.max_recovery_streak > 0 and
                             streak >= args.max_recovery_streak):
                        log("recovery retry limit reached (failures=%d, "
                            "streak=%d); stopping" % (failures, streak))
                        return 6
                    time.sleep(1.0)
                    continue
                recovered = True

            target = float(state.get("target_fuzz_sec", 0) or 0)
            total_fuzz = float(state.get("total_fuzz_sec", 0) or 0)
            if target > 0 and total_fuzz >= target:
                log("target fuzz duration reached: %s/%s" %
                    (common._format_seconds(total_fuzz),
                     common._format_seconds(target)))
                break
            if args.total_sec > 0 and \
                    time.monotonic() - invocation_start >= args.total_sec:
                log("invocation wall duration reached")
                break

            if not pending:
                healthy, errors = _fast_health(args)
                needs_soft_remount = _needs_soft_remount(state)
                if not healthy or needs_soft_remount:
                    if needs_soft_remount and healthy:
                        log("soft remount after previous mount/agent failure")
                    else:
                        log("HMDFS cluster unhealthy before segment: %s" %
                            "; ".join(errors))
                    try:
                        _remount_hmdfs(args)
                    except CampaignError as exc:
                        log("HMDFS soft remount failed: %s" % exc)
                        common._write_pending(
                            args.run_dir, "remount_failure", segment=segment)
                        state["consecutive_streak"] = int(
                            state.get("consecutive_streak", 0) or 0) + 1
                        common._write_campaign_state(args.run_dir, state)
                        if args.max_recovery_streak > 0 and \
                                state["consecutive_streak"] >= \
                                args.max_recovery_streak:
                            log("recovery streak reached (remount failure); "
                                "stopping")
                            return 6
                        continue
                    healthy, errors = _check_hmdfs(args)
                    if not healthy:
                        common._write_pending(
                            args.run_dir, "unhealthy", segment=segment)
                        state["consecutive_streak"] = int(
                            state.get("consecutive_streak", 0) or 0) + 1
                        common._write_campaign_state(args.run_dir, state)
                        if args.max_recovery_streak > 0 and \
                                state["consecutive_streak"] >= \
                                args.max_recovery_streak:
                            log("recovery streak reached (unhealthy mounts); "
                                "stopping")
                            return 6
                        continue

            segment = max(segment, int(state.get("next_segment", 1) or 1))
            state["next_segment"] = segment + 1
            state["last_segment"] = segment
            state["last_segment_started_at"] = time.time()
            state["last_segment_elapsed_sec"] = 0.0
            common._write_campaign_state(args.run_dir, state)

            common._clear_summary(args.run_dir)
            common._clear_started_marker(args.run_dir)
            mount_start = time.monotonic()
            mount_wall_start = time.time()
            resume = common._resume_ready(feedback_root)
            if resume and not common._read_guidance(args.run_dir) and \
                    not args.allow_missing_guidance:
                log("resume has no guidance_state.json; start a new run-dir "
                    "or pass --allow-missing-guidance")
                return 2
            command = common._fuzzer_command(
                fuzzer_config, run_dir=args.run_dir, mounts=args.mounts,
                top_marker=args.top_marker, segment_sec=args.segment_sec,
                feedback_dir=args.feedback_dir, resume=resume,
                recover_on_bug=args.recover_on_bug,
                stop_marker=common._pending_path(args.run_dir))
            campaign_dir = common._campaign_dir(args.run_dir)
            os.makedirs(campaign_dir, exist_ok=True)
            segment_log = os.path.join(
                campaign_dir, "segment-%06d.fuzzer.log" % segment)
            proc = None
            outcome = ""
            base_total_fuzz_sec = float(
                state.get("total_fuzz_sec", 0) or 0)
            base_invocation_fuzz_sec = float(
                state.get("last_invocation_fuzz_sec", 0) or 0)
            try:
                with open(segment_log, "ab", buffering=0) as log_handle:
                    log_handle.write(("\n+ %s\n" % " ".join(
                        shlex.quote(part) for part in command)).encode("utf-8"))
                    proc = subprocess.Popen(
                        command, stdout=log_handle, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, start_new_session=True)
                outcome = _monitor_hmdfs_fuzzer(
                    proc, args, mount_start, state=state,
                    base_total=base_total_fuzz_sec,
                    base_invocation=base_invocation_fuzz_sec)
            finally:
                if proc is not None:
                    mount_age = time.monotonic() - mount_start
                    urgent = (
                        outcome in ("hard_timeout", "stalled") or
                        (outcome == "unhealthy" and
                         args.hard_mount_age_sec > 0 and
                         mount_age >= args.hard_mount_age_sec -
                         common.URGENT_AGE_MARGIN_SEC))
                    common._stop_fuzzer(
                        proc, args.stop_grace_sec, args.term_grace_sec,
                        urgent=urgent)

            summary_raw = common._read_summary(args.run_dir)
            summary = summary_raw or {}
            summary_missing = summary_raw is None
            pending_after = common._read_pending(args.run_dir)
            guidance = common._read_guidance(args.run_dir)
            bugs, marker_bug = common._segment_bug_count(
                summary, pending_after, prior_bugs)
            feedback_bugs = common._feedback_bug_count(feedback_root)
            if feedback_bugs is not None:
                bugs = max(bugs, feedback_bugs)
            startup_ok = summary.get("startup_ok", True)
            startup_allowed = common._startup_allowed(summary)
            # A refused startup summary reports bugs=0 because fuzzing never
            # began; do not let it lower the cumulative bug baseline.
            if not startup_allowed:
                bugs = max(bugs, prior_bugs)
            new_bug = bugs > prior_bugs
            started = (common._fuzzer_started(args.run_dir) or
                       (not summary_missing and startup_allowed))
            if started and not summary.get("guidance_save_error"):
                state["consecutive_failures"] = 0
            elapsed_raw = common._segment_elapsed(
                summary, missing=summary_missing,
                wall_sec=time.time() - mount_wall_start,
                segment_sec=args.segment_sec,
                hard_age_sec=args.hard_mount_age_sec or args.segment_sec)
            try:
                checkpoint_elapsed = max(
                    0.0, float(state.get("last_segment_elapsed_sec", 0) or 0))
            except (TypeError, ValueError):
                checkpoint_elapsed = 0.0
            elapsed = elapsed_raw if startup_allowed else 0.0
            if startup_allowed:
                elapsed = max(elapsed, checkpoint_elapsed)
            state["total_fuzz_sec"] = base_total_fuzz_sec + elapsed
            state["last_invocation_fuzz_sec"] = (
                base_invocation_fuzz_sec + elapsed)
            state["last_segment_elapsed_sec"] = elapsed
            state["last_segment_stopped_at"] = time.time()
            target = float(state.get("target_fuzz_sec", 0) or 0)
            state["remaining_fuzz_sec"] = (
                max(0.0, target - float(state["total_fuzz_sec"]))
                if target > 0 else 0.0)
            if summary.get("start"):
                try:
                    state["last_segment_started_at"] = float(
                        summary.get("start"))
                except (TypeError, ValueError):
                    pass
            if summary.get("end"):
                try:
                    state["last_segment_stopped_at"] = float(
                        summary.get("end"))
                except (TypeError, ValueError):
                    pass
            progress = common._segment_progress(
                summary, state, asan="none", new_bug=new_bug,
                outcome=outcome, returncode=proc.returncode,
                segment_sec=args.segment_sec)
            common._update_progress_baselines(state, summary)
            common._write_campaign_state(args.run_dir, state)
            collector_failures = _collector_failures(summary)
            record = {
                "segment": segment,
                "dfs_type": "hmdfs",
                "outcome": outcome,
                "fuzzer_returncode": proc.returncode,
                "used_recovery": recovered,
                "recovery_reason": "",
                "suspected_bug": bool(new_bug),
                "new_bug": new_bug,
                "bugs": bugs,
                "progress": progress,
                "total_fuzz_sec": state.get("total_fuzz_sec", 0),
                "remaining_fuzz_sec": state.get("remaining_fuzz_sec", 0),
                "mounts": list(args.mounts),
                "summary": summary,
                "summary_missing": summary_missing,
                "stop_reason": summary.get("stop_reason"),
                "fuzzer_started": started,
                "bug_from_marker": marker_bug,
                "pending": pending_after or {},
                "guidance": guidance,
                "asan": "none",
                "collector_failures": collector_failures,
                "stall_timeout_sec": args.stall_timeout_sec,
            }
            if not startup_allowed:
                try:
                    record["startup_evidence"] = (
                        common._preserve_startup_evidence(
                            args.run_dir, segment))
                except OSError as exc:
                    record["startup_evidence"] = {
                        "segment": segment, "files": [],
                        "error": str(exc), "saved_at": time.time(),
                    }

            if collector_failures and not args.ignore_collector_failures:
                record["action"] = "stop"
                record["recovery_reason"] = "collector_failure"
                common._write_segment_record(args, record)
                log("HMDFS collector failure: trace=%s; stopping" %
                    summary.get("trace_ready_failures"))
                return 6

            guidance_missing = (guidance is None and
                                not args.allow_missing_guidance)
            guidance_regressed = False
            regressed_weight = ""
            if guidance is not None and previous_guidance is not None:
                regressed_weight = common._weights_regressed(
                    previous_guidance["weights"], guidance["weights"])
                guidance_regressed = bool(
                    guidance["max_period"] + 1e-9 <
                    previous_guidance["max_period"] or
                    guidance["update_count"] <
                    previous_guidance["update_count"] or
                    regressed_weight)

            recovery_reason = _recovery_reason_for(
                "none", new_bug, outcome, args)
            if new_bug and not args.recover_on_bug and \
                    not args.continue_on_bug:
                record["recovery_reason"] = "bug_recovery_disabled"
                record["action"] = "stop"
                common._write_segment_record(args, record)
                log("new bug count %d > %d; stopping" %
                    (bugs, prior_bugs))
                return 3

            if guidance_missing or guidance_regressed:
                if recovery_reason:
                    record["recovery_reason"] = recovery_reason
                    record["action"] = "recovery_before_stop"
                else:
                    record["action"] = "stop"
                common._write_segment_record(args, record)
                if guidance_missing:
                    log("guidance_state.json is missing after segment %d; "
                        "stopping" % segment)
                else:
                    log("guidance regressed across segments%s; stopping" %
                        ((" (weight %s)" % regressed_weight)
                         if regressed_weight else ""))
                if recovery_reason:
                    _perform_recovery(args, state, fuzzer_config,
                                      recovery_reason, segment)
                return 6

            if not recovery_reason and outcome in ("stalled", "hard_timeout"):
                if outcome == "stalled" and not args.recover_on_stall:
                    reason = "stall_recovery_disabled"
                elif outcome == "hard_timeout" and \
                        not args.recover_on_timeout:
                    reason = "timeout_recovery_disabled"
                else:
                    reason = ""
                if reason:
                    record["recovery_reason"] = reason
                    record["action"] = "stop"
                    common._write_segment_record(args, record)
                    log("%s; recovery disabled; stopping" % outcome)
                    return 6

            unexpected_stop = common._unexpected_stop_reason(
                outcome, summary, new_bug)
            fuzzer_failed = (
                bool(summary.get("guidance_save_error")) or
                bool(unexpected_stop) or
                (outcome == "exited" and proc.returncode not in (0, None)
                 and startup_allowed and
                 not common._mount_failure_kind(outcome, summary))
            )
            mount_failure_kind = common._mount_failure_kind(
                outcome, summary)

            if not startup_allowed and not recovery_reason:
                record["recovery_reason"] = "startup_inconsistent"
                record["action"] = "recovery"
                common._write_segment_record(args, record)
                log("HMDFS fuzzer startup consistency check refused "
                    "(startup_allowed=false); scheduling recovery")
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                pending_reason = ("recovery_startup" if recovered
                                  else "startup_inconsistent")
                common._write_pending(args.run_dir, pending_reason,
                                      segment=segment)
                prior_bugs = bugs
                previous_guidance = guidance
                common._write_campaign_state(args.run_dir, state)
                failures = int(
                    state.get("consecutive_failures", 0) or 0)
                streak = int(state.get("consecutive_streak", 0) or 0)
                if (args.max_recovery_failures > 0 and
                        failures >= args.max_recovery_failures) or \
                        (args.max_recovery_streak > 0 and
                         streak >= args.max_recovery_streak):
                    log("HMDFS recovery retry limit reached after startup "
                        "inconsistency; stopping")
                    return 6
                continue

            if fuzzer_failed and not recovery_reason:
                record["recovery_reason"] = "fuzzer_failure"
                record["action"] = "recovery" if recovered else "stop"
                if unexpected_stop:
                    record["unexpected_stop"] = unexpected_stop
                common._write_segment_record(args, record)
                log("fuzzer failed: outcome=%s returncode=%s "
                    "startup_allowed=%s unexpected_stop=%s" %
                    (outcome, proc.returncode, startup_allowed,
                     unexpected_stop or "-"))
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                    state["consecutive_streak"] = int(
                        state.get("consecutive_streak", 0) or 0) + 1
                    common._write_pending(
                        args.run_dir, "recovery_startup", segment=segment)
                    common._write_campaign_state(args.run_dir, state)
                    failures = int(state["consecutive_failures"])
                    streak = int(state["consecutive_streak"])
                    if (args.max_recovery_failures > 0 and
                            failures >= args.max_recovery_failures) or \
                            (args.max_recovery_streak > 0 and
                             streak >= args.max_recovery_streak):
                        log("recovery retry limit reached after fuzzer "
                            "failure; stopping")
                        return 6
                    continue
                return 6

            if recovery_reason:
                record["recovery_reason"] = recovery_reason
                record["action"] = "recovery"
                if mount_failure_kind:
                    record["mount_failure"] = mount_failure_kind
                common._write_segment_record(args, record)
                common._write_pending(
                    args.run_dir, recovery_reason, segment=segment,
                    new_bug=new_bug, bugs=bugs)
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                common._write_campaign_state(args.run_dir, state)
                prior_bugs = bugs
                previous_guidance = guidance
                log("segment %d: recovery scheduled reason=%s progress=%s" %
                    (segment, recovery_reason, progress))
                if args.max_recovery_streak > 0 and \
                        state["consecutive_streak"] >= \
                        args.max_recovery_streak:
                    log("recovery streak reached (%s); stopping" %
                        recovery_reason)
                    return 6
                continue

            if mount_failure_kind:
                count, escalate, streak_limit = \
                    common._register_mount_failure(state, progress, args)
                record["mount_failure"] = mount_failure_kind
                record["mount_failure_count"] = count
                if escalate or streak_limit:
                    record["recovery_reason"] = mount_failure_kind
                    record["action"] = "recovery"
                    common._write_segment_record(args, record)
                    common._write_pending(
                        args.run_dir, mount_failure_kind, segment=segment,
                        outcome=outcome, stop_reason=summary.get("stop_reason"))
                    common._write_campaign_state(args.run_dir, state)
                    prior_bugs = bugs
                    previous_guidance = guidance
                    log("segment %d: HMDFS mount/agent failure=%s count=%d/%d; "
                        "scheduling recovery progress=%s" %
                        (segment, mount_failure_kind, count,
                         args.mount_failure_escalate_after, progress))
                    if streak_limit:
                        log("recovery streak reached (%s); stopping" %
                            mount_failure_kind)
                        return 6
                    continue
                record["action"] = "soft_remount_next"
                common._write_segment_record(args, record)
                prior_bugs = bugs
                previous_guidance = guidance
                common._write_campaign_state(args.run_dir, state)
                log("segment %d: HMDFS mount/agent failure=%s count=%d/%d; "
                    "soft remount next" %
                    (segment, mount_failure_kind, count,
                     args.mount_failure_escalate_after))
                continue

            record["action"] = "normal_segment"
            common._write_segment_record(args, record)
            state["consecutive_streak"] = 0
            state["consecutive_failures"] = 0
            state["consecutive_mount_failures"] = 0
            prior_bugs = bugs
            previous_guidance = guidance
            common._write_campaign_state(args.run_dir, state)
            log("segment %d: progress=%s bugs=%d total_fuzz=%s" %
                (segment, progress, bugs,
                 common._format_seconds(state.get("total_fuzz_sec", 0))))
            if guidance is not None:
                log("segment %d: max_period=%.3f update_count=%d "
                    "weights=%d dirty=%s" %
                    (segment, guidance["max_period"],
                     guidance["update_count"],
                     guidance["nondefault_weights"],
                     guidance["baseline_dirty"]))
            if startup_ok is False and startup_allowed:
                log("fuzzer startup check found differences; continuing "
                    "with the dirty baseline")
            if target > 0 and \
                    float(state.get("total_fuzz_sec", 0) or 0) >= target:
                log("target fuzz duration reached")
                break

        return 0
    except CampaignError as exc:
        log(str(exc))
        return 2
    except OSError as exc:
        log("campaign I/O error: %s" % exc)
        return 2
    except (TypeError, ValueError) as exc:
        log("campaign state/value error: %s" % exc)
        return 2
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    finally:
        if state is not None:
            state["last_stopped_at"] = time.time()
            try:
                common._write_campaign_state(args.run_dir, state)
                common._print_campaign_state("campaign stopped", state)
            except Exception as exc:
                log("could not write campaign state: %s" % exc)
        try:
            lock.close()
        except Exception:
            pass
        common._restore_signal_handlers(previous_signals)


if __name__ == "__main__":
    raise SystemExit(main())
