#!/usr/bin/env python3
"""Segment a long GlusterFS Horcrux run around the FUSE idle-worker issue.

Each segment lasts six minutes by default.  Before every segment the three
FUSE clients are replaced with ``setup_glusterfs.py --remount``; glusterd,
bricks, the ucov broker and the ucov pool are left untouched.  This prevents
the ASan/synctask idle-worker CHECK at mount+600s while keeping the fuzzing
tree and cumulative feedback state.

The runner is deliberately external to ``dfsFuzzer.py``: the fuzzer already
supports ``--resume-feedback``, so a clean process boundary also cleanly
rebinds the ucov client pool to the new FUSE PIDs.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shlex
import signal
import subprocess
import sys
import time


try:  # POSIX only; tests on other hosts can still import the module.
    import fcntl
except ImportError:  # pragma: no cover - Windows test hosts
    fcntl = None

from guidance_state import guidance_exists, guidance_path, sparse_weight_count
from restore import setup_glusterfs as setup


KNOWN_ASAN_MARKERS = (
    "asan_poisoning.cc:37",
    "__nptl_deallocate_tsd",
)
RESERVED_FUZZER_OPTIONS = {
    "--mounts": 3,
    "--run-dir": 1,
    "--duration": 1,
    "--resume-feedback": 0,
    "--feedback-dir": 1,
    "--max-iterations": 1,
    "--dry-run": 0,
    "--skip-initial-check": 0,
}


class CampaignError(RuntimeError):
    pass


def log(message: str) -> None:
    print("[campaign] %s" % message, file=sys.stderr, flush=True)


def _duration(value: str, *, allow_zero: bool = False) -> int:
    from config import parse_duration
    try:
        seconds = parse_duration(value)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if seconds < 0 or (seconds == 0 and not allow_zero):
        raise argparse.ArgumentTypeError("duration must be positive")
    return seconds


def _load_fuzzer_config(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CampaignError("cannot read fuzzer config %s: %s" % (path, exc)) from exc
    if not isinstance(payload, dict):
        raise CampaignError("fuzzer config must be a JSON object")
    fuzzer = payload.get("fuzzer")
    args = payload.get("args")
    if not isinstance(fuzzer, str) or not fuzzer:
        raise CampaignError("fuzzer config needs a non-empty 'fuzzer' path")
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise CampaignError("fuzzer config 'args' must be a list of strings")
    fuzzer = os.path.abspath(os.path.expanduser(fuzzer))
    if not os.path.isfile(fuzzer):
        raise CampaignError("fuzzer executable not found: %s" % fuzzer)
    if "--collect-feedback" not in args:
        raise CampaignError("campaign requires --collect-feedback in fuzzer args")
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
        if token.startswith("--initial-tree=") and token.split("=", 1)[1] != "generated":
            raise CampaignError("campaign only supports --initial-tree generated")
        index += 1
    return {"fuzzer": fuzzer, "args": list(args)}


def _fuzzer_command(config: dict, *, run_dir: str, mounts: list[str],
                    top_marker: str, segment_sec: int,
                    feedback_dir: str, resume: bool) -> list[str]:
    tops = [os.path.join(mount, top_marker) for mount in mounts]
    command = [sys.executable, config["fuzzer"]] + list(config["args"])
    command.extend(["--mounts", *tops])
    command.extend(["--run-dir", run_dir])
    command.extend(["--duration", "%ds" % segment_sec])
    if feedback_dir:
        command.extend(["--feedback-dir", feedback_dir])
    if resume:
        command.append("--resume-feedback")
    return command


def _feedback_root(run_dir: str, feedback_dir: str) -> str:
    return feedback_dir or run_dir


def _resume_ready(feedback_root: str) -> bool:
    from feedback.session import check_feedback_root
    from feedback.state import state_path

    path = state_path(feedback_root)
    if os.path.exists(path):
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            raise CampaignError("empty feedback state: %s" % path)
        return True
    try:
        check_feedback_root(feedback_root)
    except RuntimeError as exc:
        raise CampaignError(str(exc)) from exc
    return False


def _read_summary(run_dir: str) -> dict | None:
    path = os.path.join(run_dir, "summary.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _append_record(run_dir: str, record: dict) -> None:
    campaign_dir = os.path.join(run_dir, "campaign")
    os.makedirs(campaign_dir, exist_ok=True)
    path = os.path.join(campaign_dir, "campaign.jsonl")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _read_guidance(run_dir: str) -> dict | None:
    path = guidance_path(run_dir)
    if not guidance_exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CampaignError("cannot read guidance state %s: %s" % (path, exc)) from exc
    if not isinstance(payload, dict):
        raise CampaignError("guidance state is not an object: %s" % path)
    weights = payload.get("weights") or {}
    if not isinstance(weights, dict):
        raise CampaignError("guidance weights are not an object")
    return {
        "iteration": int(payload.get("iteration", 0) or 0),
        "max_period": float(payload.get("max_period", 0.0) or 0.0),
        "last_confirm_period": float(
            payload.get("last_confirm_period", 0.0) or 0.0),
        "update_count": int(payload.get("update_count", 0) or 0),
        "last_update_iteration": int(
            payload.get("last_update_iteration", -1) or 0),
        "baseline_dirty": bool(payload.get("baseline_dirty", False)),
        "baseline_dirty_since_iteration": int(
            payload.get("baseline_dirty_since_iteration", -1) or 0),
        "nondefault_weights": sparse_weight_count(weights),
    }


def _fuse_pids_by_mount(mounts: list[str]) -> dict[str, list[int]]:
    result = {mount: [] for mount in mounts}
    try:
        names = os.listdir("/proc")
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open("/proc/%d/comm" % pid, "r", encoding="utf-8",
                      errors="replace") as handle:
                if handle.read().strip() != "glusterfs":
                    continue
            with open("/proc/%d/cmdline" % pid, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        parts = [part.decode("utf-8", "replace")
                 for part in raw.split(b"\0") if part]
        if not parts:
            continue
        mount = parts[-1]
        if mount in result:
            result[mount].append(pid)
    return result


def _mounts_healthy(mounts: list[str]) -> tuple[bool, dict[str, list[int]]]:
    pids = _fuse_pids_by_mount(mounts)
    for mount in mounts:
        if not pids.get(mount):
            return False, pids
        info = setup.findmnt_exact(mount)
        if not info or info.get("target") != mount:
            return False, pids
    return True, pids


def _stop_fuzzer(proc: subprocess.Popen, grace_sec: float,
                 term_sec: float) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGINT)
        else:  # pragma: no cover
            proc.send_signal(signal.SIGINT)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=grace_sec)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:  # pragma: no cover
            proc.terminate()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=term_sec)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _monitor_fuzzer(proc: subprocess.Popen, mounts: list[str],
                    mount_start: float, hard_age_sec: float,
                    interval_sec: float) -> str:
    while True:
        if proc.poll() is not None:
            return "exited"
        if time.monotonic() - mount_start >= hard_age_sec:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGINT)
                else:  # pragma: no cover
                    proc.send_signal(signal.SIGINT)
            except (OSError, ProcessLookupError):
                pass
            return "hard_timeout"
        healthy, _pids = _mounts_healthy(mounts)
        if not healthy:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGINT)
                else:  # pragma: no cover
                    proc.send_signal(signal.SIGINT)
            except (OSError, ProcessLookupError):
                pass
            return "unhealthy"
        time.sleep(max(0.2, interval_sec))


def _classify_asan_since(start_time: float) -> str:
    known = False
    for path in glob.glob("/root/daemon-log.*"):
        try:
            if os.path.getmtime(path) + 2 < start_time:
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if "ERROR: AddressSanitizer" in text:
            return "real"
        if any(marker in text for marker in KNOWN_ASAN_MARKERS):
            known = True
        elif "CHECK failed" in text:
            return "real"
    return "known" if known else "none"


def _run_setup(args: argparse.Namespace, *, rebootstrap: bool,
               initial: bool = False) -> None:
    command = [sys.executable, args.setup_path]
    if rebootstrap:
        command.append("--rebootstrap")
    else:
        command.append("--remount")
    command.extend([
        "--server", args.setup_server,
        "--volume", args.setup_volume,
        "--mounts", *args.mounts,
        "--fifos", *args.setup_fifos,
    ])
    if rebootstrap and initial and args.initial_reset_ucov:
        command.append("--reset-ucov")
    if rebootstrap and initial and args.initial_seed_source:
        command.extend(["--seed-source", args.initial_seed_source])
    timeout = args.rebootstrap_timeout_sec if rebootstrap else args.remount_timeout_sec
    campaign_dir = os.path.join(args.run_dir, "campaign")
    os.makedirs(campaign_dir, exist_ok=True)
    log_path = os.path.join(
        campaign_dir, "setup-%s.log" % ("rebootstrap" if rebootstrap else "remount"))
    log("+ %s" % " ".join(shlex.quote(part) for part in command))
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("\n+ %s\n" % " ".join(shlex.quote(part) for part in command))
        handle.flush()
        try:
            result = subprocess.run(
                command, stdout=handle, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise CampaignError(
                "setup %s timed out after %.0fs" %
                ("--rebootstrap" if rebootstrap else "--remount", timeout)) from exc
        except OSError as exc:
            raise CampaignError("cannot run setup: %s" % exc) from exc
    if result.returncode != 0:
        raise CampaignError(
            "setup %s failed with status %d; see %s" %
            ("--rebootstrap" if rebootstrap else "--remount",
             result.returncode, log_path))


def _remount_or_fallback(args: argparse.Namespace, segment: int) -> bool:
    for attempt in range(args.max_remount_failures + 1):
        try:
            _run_setup(args, rebootstrap=False)
            return False
        except CampaignError as exc:
            log("remount attempt %d failed: %s" % (attempt + 1, exc))
    _run_setup(args, rebootstrap=True, initial=False)
    log("full rebootstrap fallback completed for segment %d; "
        "server coverage may have restarted" % segment)
    return True


def _write_segment_record(args: argparse.Namespace, record: dict) -> None:
    _append_record(args.run_dir, record)
    log_path = os.path.join(args.run_dir, "campaign", "campaign.log")
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--feedback-dir", default="")
    parser.add_argument("--mounts", nargs=3, required=True,
                        metavar=("A", "B", "C"))
    parser.add_argument("--top-marker", default="test_dfs_fuzzer")
    parser.add_argument("--fuzzer-config", required=True)
    parser.add_argument("--segment-sec", type=_duration, default=360)
    parser.add_argument("--total-sec", type=lambda value: _duration(value, allow_zero=True), default=0)
    parser.add_argument("--hard-mount-age-sec", type=float, default=480.0)
    parser.add_argument("--health-interval-sec", type=float, default=5.0)
    parser.add_argument("--setup-path", default="")
    parser.add_argument("--setup-server", required=True)
    parser.add_argument("--setup-volume", default="horcrux-test-volume")
    parser.add_argument("--setup-fifos", nargs=3, default=[
        "/root/shmID-tid-A", "/root/shmID-tid-B", "/root/shmID-tid-C"])
    parser.add_argument("--initial-rebootstrap", action="store_true")
    parser.add_argument("--initial-reset-ucov", action="store_true")
    parser.add_argument("--initial-seed-source", default="")
    parser.add_argument("--remount-timeout-sec", type=float, default=180.0)
    parser.add_argument("--rebootstrap-timeout-sec", type=float, default=900.0)
    parser.add_argument("--stop-grace-sec", type=float, default=30.0)
    parser.add_argument("--term-grace-sec", type=float, default=10.0)
    parser.add_argument("--max-remount-failures", type=int, default=1)
    parser.add_argument("--max-segment-failures", type=int, default=2)
    parser.add_argument("--continue-on-bug", action="store_true")
    parser.add_argument("--allow-missing-guidance", action="store_true")
    args = parser.parse_args(argv)
    if args.segment_sec <= 0:
        parser.error("--segment-sec must be positive")
    if args.initial_reset_ucov or args.initial_seed_source:
        if not args.initial_rebootstrap:
            parser.error("--initial-reset-ucov/--initial-seed-source require "
                         "--initial-rebootstrap")
    if args.hard_mount_age_sec <= 0:
        parser.error("--hard-mount-age-sec must be positive")
    if args.hard_mount_age_sec >= 600:
        parser.error("--hard-mount-age-sec must stay below 600")
    if args.segment_sec >= args.hard_mount_age_sec:
        parser.error("--segment-sec must be below --hard-mount-age-sec")
    if args.max_remount_failures < 0:
        parser.error("--max-remount-failures must be >= 0")
    args.run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    if args.feedback_dir:
        args.feedback_dir = os.path.abspath(os.path.expanduser(args.feedback_dir))
    args.mounts = [os.path.abspath(os.path.expanduser(path))
                   for path in args.mounts]
    if not args.setup_path:
        here = os.path.dirname(os.path.abspath(__file__))
        args.setup_path = os.path.join(here, "restore", "setup_glusterfs.py")
    args.setup_path = os.path.abspath(os.path.expanduser(args.setup_path))
    if not os.path.isfile(args.setup_path):
        parser.error("setup script not found: %s" % args.setup_path)
    return args


def _acquire_lock(path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise CampaignError("another campaign owns %s: %s" % (path, exc)) from exc
    return handle


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if os.name != "posix":
        log("campaign requires a POSIX host")
        return 2
    if os.geteuid() != 0:
        log("campaign must run as root")
        return 2
    os.makedirs(args.run_dir, exist_ok=True)
    feedback_root = _feedback_root(args.run_dir, args.feedback_dir)
    try:
        lock = _acquire_lock(os.path.join(args.run_dir, "campaign.lock"))
    except CampaignError as exc:
        log(str(exc))
        return 2
    try:
        fuzzer_config = _load_fuzzer_config(args.fuzzer_config)
        try:
            if args.initial_rebootstrap:
                _run_setup(args, rebootstrap=True, initial=True)
        except CampaignError as exc:
            log("initial setup failed: %s" % exc)
            return 2
        healthy, pids = _mounts_healthy(args.mounts)
        if not healthy:
            log("initial mounts are unhealthy; use --initial-rebootstrap")
            return 2
        prior_summary = _read_summary(args.run_dir) or {}
        prior_bugs = int(prior_summary.get("bugs", 0) or 0)
        previous_guidance = _read_guidance(args.run_dir)
        segment = 0
        consecutive_failures = 0
        known_asan = 0
        started = time.monotonic()
        while args.total_sec <= 0 or time.monotonic() - started < args.total_sec:
            segment += 1
            try:
                used_fallback = _remount_or_fallback(args, segment)
            except CampaignError as exc:
                log("remount and fallback failed: %s" % exc)
                return 2
            healthy, pids = _mounts_healthy(args.mounts)
            if not healthy:
                log("mounts are unhealthy after remount; stopping")
                return 2
            mount_start = time.monotonic()
            resume = _resume_ready(feedback_root)
            if resume and not guidance_exists(guidance_path(args.run_dir)) \
                    and not args.allow_missing_guidance:
                log("resume has no guidance_state.json; start a new run-dir or "
                    "pass --allow-missing-guidance")
                return 2
            command = _fuzzer_command(
                fuzzer_config, run_dir=args.run_dir, mounts=args.mounts,
                top_marker=args.top_marker, segment_sec=args.segment_sec,
                feedback_dir=args.feedback_dir, resume=resume)
            campaign_dir = os.path.join(args.run_dir, "campaign")
            os.makedirs(campaign_dir, exist_ok=True)
            segment_log = os.path.join(
                campaign_dir, "segment-%06d.fuzzer.log" % segment)
            proc = None
            try:
                with open(segment_log, "ab", buffering=0) as log_handle:
                    log_handle.write(("\n+ %s\n" % " ".join(
                        shlex.quote(part) for part in command)).encode("utf-8"))
                    proc = subprocess.Popen(
                        command, stdout=log_handle, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, start_new_session=True)
                outcome = _monitor_fuzzer(
                    proc, args.mounts, mount_start, args.hard_mount_age_sec,
                    args.health_interval_sec)
            finally:
                if proc is not None:
                    _stop_fuzzer(proc, args.stop_grace_sec,
                                 args.term_grace_sec)
            summary = _read_summary(args.run_dir) or {}
            guidance = _read_guidance(args.run_dir)
            asan = _classify_asan_since(mount_start)
            if asan == "real":
                _write_segment_record(args, {
                    "segment": segment, "outcome": outcome,
                    "asan": asan, "guidance": guidance,
                    "summary": summary,
                })
                log("real AddressSanitizer report; stopping")
                return 4
            if asan == "known":
                known_asan += 1
                log("known ASan fiber CHECK after segment %d" % segment)
                if known_asan >= 2:
                    _write_segment_record(args, {
                        "segment": segment, "outcome": outcome,
                        "asan": asan, "guidance": guidance,
                        "summary": summary,
                    })
                    log("known ASan false positive repeated; stopping")
                    return 4
            bugs = int(summary.get("bugs", prior_bugs) or 0)
            startup_ok = summary.get("startup_ok", True)
            if (outcome == "exited" and proc.returncode not in (0, None)
                    and startup_ok is not False):
                _write_segment_record(args, {
                    "segment": segment, "outcome": outcome,
                    "fuzzer_returncode": proc.returncode,
                    "summary": summary, "guidance": guidance, "asan": asan,
                })
                log("fuzzer exited with status %s; stopping" % proc.returncode)
                return 6
            _write_segment_record(args, {
                "segment": segment,
                "outcome": outcome,
                "fuzzer_returncode": proc.returncode,
                "used_rebootstrap_fallback": used_fallback,
                "fuse_pids": pids,
                "summary": summary,
                "guidance": guidance,
                "asan": asan,
            })
            if startup_ok is False:
                log("fuzzer startup consistency check failed; stopping")
                return 5
            if summary.get("guidance_save_error"):
                log("fuzzer could not save guidance state: %s" %
                    summary.get("guidance_save_error"))
                return 6
            if bugs > prior_bugs and not args.continue_on_bug:
                log("new bug count %d > %d; stopping" % (bugs, prior_bugs))
                return 3
            if guidance is None and not args.allow_missing_guidance:
                log("guidance_state.json is missing after segment %d; stopping"
                    % segment)
                return 6
            if guidance is not None:
                if previous_guidance is not None:
                    if (guidance["max_period"] + 1e-9 <
                            previous_guidance["max_period"] or
                            guidance["update_count"] <
                            previous_guidance["update_count"] or
                            guidance["nondefault_weights"] <
                            previous_guidance["nondefault_weights"]):
                        log("guidance regressed across segments; stopping")
                        return 6
                log("segment %d: max_period=%.3f update_count=%d "
                    "weights=%d dirty=%s" % (
                        segment, guidance["max_period"],
                        guidance["update_count"],
                        guidance["nondefault_weights"],
                        guidance["baseline_dirty"]))
                previous_guidance = guidance
            prior_bugs = bugs
            if outcome in ("hard_timeout", "unhealthy"):
                consecutive_failures += 1
                if consecutive_failures > args.max_segment_failures:
                    log("too many interrupted segments; stopping")
                    return 6
            else:
                consecutive_failures = 0
            if args.total_sec > 0 and \
                    time.monotonic() - started >= args.total_sec:
                break
        return 0
    finally:
        try:
            lock.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
