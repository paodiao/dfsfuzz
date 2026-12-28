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
import hashlib
import json
import math
import os
import posixpath
import shlex
import shutil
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


KNOWN_ASAN_CHECK = "asan_poisoning.cc:37"
KNOWN_ASAN_EXTRA_CHECKS: tuple[str, ...] = ()
KNOWN_ASAN_STACK = "__nptl_deallocate_tsd"
URGENT_STOP_GRACE_SEC = 10.0
URGENT_TERM_GRACE_SEC = 5.0
URGENT_AGE_MARGIN_SEC = 30.0
HEALTH_PROBE_RESERVE_SEC = 5.0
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


def _option_value(args: list[str], option: str) -> str | None:
    """Return the last value for ``option`` in an argv list."""
    value = None
    index = 0
    while index < len(args):
        token = args[index]
        if token == option:
            if index + 1 >= len(args):
                raise CampaignError("%s needs a value" % option)
            value = args[index + 1]
            index += 2
            continue
        if token.startswith(option + "="):
            value = token.split("=", 1)[1]
        index += 1
    return value


def _option_float(args: list[str], option: str, default: float) -> float:
    value = _option_value(args, option)
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CampaignError("%s needs a number" % option) from exc
    if not math.isfinite(number) or number <= 0:
        raise CampaignError("%s needs a positive finite number" % option)
    return number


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
    if _option_value(args, "--dfs-type") != "glusterfs":
        raise CampaignError("campaign requires --dfs-type glusterfs")
    if "--collect-feedback" not in args:
        raise CampaignError("campaign requires --collect-feedback in fuzzer args")
    restore_cmd = (_option_value(args, "--restore-cmd") or "").strip()
    restore_conf_raw = (_option_value(args, "--restore-conf") or "").strip()
    restore_conf = ""
    if restore_conf_raw:
        restore_conf = os.path.abspath(os.path.expanduser(restore_conf_raw))
        if not os.path.isfile(restore_conf):
            raise CampaignError("--restore-conf not found: %s" %
                                restore_conf)
    restore_timeout = _option_float(args, "--restore-timeout-sec", 600.0)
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
    return {
        "fuzzer": fuzzer,
        "args": list(args),
        "restore_cmd": restore_cmd,
        "restore_conf": restore_conf,
        "restore_timeout": restore_timeout,
        "dfs_type": _option_value(args, "--dfs-type"),
        "top_marker": _option_value(args, "--top-marker"),
    }


def _fuzzer_command(config: dict, *, run_dir: str, mounts: list[str],
                    top_marker: str, segment_sec: int,
                    feedback_dir: str, resume: bool,
                    recover_on_bug: bool = False,
                    stop_marker: str = "") -> list[str]:
    tops = [os.path.join(mount, top_marker) for mount in mounts]
    command = [sys.executable, config["fuzzer"]] + list(config["args"])
    command.extend(["--top-marker", top_marker])
    command.extend(["--mounts", *tops])
    command.extend(["--run-dir", run_dir])
    command.extend(["--duration", "%ds" % segment_sec])
    if feedback_dir:
        command.extend(["--feedback-dir", feedback_dir])
    if resume:
        command.append("--resume-feedback")
    if recover_on_bug:
        command.append("--stop-on-bug")
        if stop_marker:
            command.extend(["--stop-marker", stop_marker])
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


def _clear_summary(run_dir: str) -> None:
    """Remove the previous segment's summary before starting a new one.

    A hard-killed fuzzer cannot write its summary; without this, the campaign
    would count the stale file's elapsed time and bug count twice.
    """
    path = os.path.join(run_dir, "summary.json")
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise CampaignError("cannot clear stale summary %s: %s" %
                            (path, exc)) from exc


STARTED_MARKER_FILENAME = "fuzzer_started.json"


def _started_marker_path(run_dir: str) -> str:
    return os.path.join(run_dir, STARTED_MARKER_FILENAME)


def _clear_started_marker(run_dir: str) -> None:
    path = _started_marker_path(run_dir)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise CampaignError("cannot clear started marker %s: %s" %
                            (path, exc)) from exc


def _fuzzer_started(run_dir: str) -> bool:
    path = _started_marker_path(run_dir)
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _feedback_bug_count(feedback_root: str) -> int | None:
    """Read the last progress record without replaying the whole journal."""
    path = os.path.join(feedback_root, "feedback_state.jsonl")
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 1048576))
            data = handle.read()
    except OSError:
        return None
    for raw in reversed(data.splitlines()):
        if b'"type":"progress"' not in raw and b'"type": "progress"' not in raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except (TypeError, ValueError, UnicodeDecodeError):
            continue
        try:
            return max(0, int(record.get("bugs", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _segment_bug_count(summary: dict, pending: dict | None,
                       prior_bugs: int) -> tuple[int, bool]:
    """Return (cumulative bugs, marker-reported a new bug)."""
    try:
        bugs = int(summary.get("bugs", prior_bugs) or 0)
    except (TypeError, ValueError):
        bugs = prior_bugs
    marker_bug = bool(
        pending and str(pending.get("reason") or "") == "bug")
    if marker_bug:
        # The fuzzer writes the marker before summary.json; a hard crash can
        # lose the summary even though the bug was recorded.
        bugs = max(bugs, prior_bugs + 1)
    return bugs, marker_bug


def _segment_elapsed(summary: dict, *, missing: bool, wall_sec: float,
                     segment_sec: int, hard_age_sec: float) -> float:
    if not missing:
        return float(summary.get("elapsed_sec", 0) or 0)
    # A hard-killed fuzzer did not write summary.json.  Count wall time since
    # remount, capped by the hard mount age.
    return min(max(0.0, wall_sec),
               max(float(segment_sec), float(hard_age_sec)))


def _startup_allowed(summary: dict) -> bool:
    """Return whether the fuzzer was allowed to start fuzzing.

    New summaries carry the explicit startup_allowed flag.  Older summaries
    either have startup_dirty_continued (a dirty baseline that continued) or
    only startup_ok.
    """
    if "startup_allowed" in summary:
        return bool(summary["startup_allowed"])
    if summary.get("startup_dirty_continued"):
        return True
    return summary.get("startup_ok", True) is not False


CAMPAIGN_STATE_FILENAME = "campaign_state.json"
RECOVERY_PENDING_FILENAME = "recovery_pending.json"
STATE_VERSION = 1
DEFAULT_CAMPAIGN_STATE = {
    "version": STATE_VERSION,
    "first_started_at": 0.0,
    "last_started_at": 0.0,
    "last_stopped_at": 0.0,
    "last_invocation_fuzz_sec": 0.0,
    "last_segment": 0,
    "last_segment_started_at": 0.0,
    "last_segment_stopped_at": 0.0,
    "last_segment_elapsed_sec": 0.0,
    "total_fuzz_sec": 0.0,
    "target_fuzz_sec": 0.0,
    "remaining_fuzz_sec": 0.0,
    "total_recovery_sec": 0.0,
    "total_recoveries": 0,
    "consecutive_failures": 0,
    "consecutive_streak": 0,
    "consecutive_mount_failures": 0,
    "coverage_epoch": 1,
    "last_recovery_reason": "",
    "last_dag_pairs": 0,
    "last_dag_sched": 0,
    "last_coverage_cli": 0,
    "last_coverage_srv": 0,
    "next_segment": 1,
}


def _campaign_dir(run_dir: str) -> str:
    return os.path.join(run_dir, "campaign")


def _state_path(run_dir: str) -> str:
    return os.path.join(_campaign_dir(run_dir), CAMPAIGN_STATE_FILENAME)


def _pending_path(run_dir: str) -> str:
    return os.path.join(_campaign_dir(run_dir), RECOVERY_PENDING_FILENAME)


def _atomic_write_json(path: str, payload: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_campaign_state(run_dir: str) -> dict:
    state = dict(DEFAULT_CAMPAIGN_STATE)
    path = _state_path(run_dir)
    if not os.path.exists(path):
        return state
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CampaignError("cannot read campaign state %s: %s" %
                            (path, exc)) from exc
    if not isinstance(payload, dict):
        raise CampaignError("campaign state is not an object: %s" % path)
    for key in state:
        if key in payload:
            state[key] = payload[key]
    return state


def _write_campaign_state(run_dir: str, state: dict) -> None:
    target = float(state.get("target_fuzz_sec", 0) or 0)
    total = float(state.get("total_fuzz_sec", 0) or 0)
    state["target_fuzz_sec"] = target
    state["total_fuzz_sec"] = total
    state["remaining_fuzz_sec"] = max(0.0, target - total) if target > 0 else 0.0
    _atomic_write_json(_state_path(run_dir), state)


def _read_pending(run_dir: str) -> dict | None:
    path = _pending_path(run_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise CampaignError("cannot read recovery pending %s: %s" %
                            (path, exc)) from exc
    if not isinstance(payload, dict):
        raise CampaignError("recovery pending is not an object: %s" % path)
    return payload


def _write_pending(run_dir: str, reason: str, **fields) -> None:
    try:
        payload = dict(_read_pending(run_dir) or {})
    except CampaignError:
        payload = {}
    payload.update({
        "reason": reason,
        "created_at": time.time(),
    })
    payload.update(fields)
    _atomic_write_json(_pending_path(run_dir), payload)


def _clear_pending(run_dir: str) -> None:
    try:
        os.unlink(_pending_path(run_dir))
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CampaignError("cannot clear recovery pending: %s" % exc) from exc


def _format_seconds(value) -> str:
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "?"
    hours, rest = divmod(seconds, 3600)
    minutes, sec = divmod(rest, 60)
    if hours:
        return "%dh%02dm" % (hours, minutes)
    if minutes:
        return "%dm%02ds" % (minutes, sec)
    return "%ds" % sec


def _format_stamp(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "?"
    if number <= 0:
        return "never"
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(number))


def _print_campaign_state(label: str, state: dict) -> None:
    log("%s: last stopped=%s last segment=%s last invocation=%s "
        "total fuzz=%s target=%s remaining=%s recoveries=%d failures=%d "
        "streak=%d mount_failures=%d epoch=%d" % (
            label,
            _format_stamp(state.get("last_stopped_at", 0)),
            _format_seconds(state.get("last_segment_elapsed_sec", 0)),
            _format_seconds(state.get("last_invocation_fuzz_sec", 0)),
            _format_seconds(state.get("total_fuzz_sec", 0)),
            _format_seconds(state.get("target_fuzz_sec", 0))
            if state.get("target_fuzz_sec", 0) else "unlimited",
            _format_seconds(state.get("remaining_fuzz_sec", 0))
            if state.get("target_fuzz_sec", 0) else "unlimited",
            int(state.get("total_recoveries", 0) or 0),
            int(state.get("consecutive_failures", 0) or 0),
            int(state.get("consecutive_streak", 0) or 0),
            int(state.get("consecutive_mount_failures", 0) or 0),
            int(state.get("coverage_epoch", 1) or 1)))


def _segment_progress(summary: dict, state: dict, *, asan: str,
                      new_bug: bool, outcome: str,
                      returncode, segment_sec: int) -> bool:
    def number(key):
        value = summary.get(key, 0)
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    new_dag = number("dag_pair_hashes_total") > int(
        state.get("last_dag_pairs", 0) or 0)
    new_sched = number("dag_sched_total") > int(
        state.get("last_dag_sched", 0) or 0)
    new_cli = number("coverage_cli_total") > int(
        state.get("last_coverage_cli", 0) or 0)
    new_srv = number("coverage_srv_total") > int(
        state.get("last_coverage_srv", 0) or 0)
    stop_reason = summary.get("stop_reason")
    if stop_reason is None:
        elapsed = summary.get("elapsed_sec", 0) or 0
        normal = (outcome == "exited" and returncode == 0 and
                  float(elapsed) >= segment_sec * 0.8)
    else:
        normal = stop_reason == "duration"
    if asan == "real":
        normal = False
    return bool(new_bug or new_dag or new_sched or new_cli or new_srv or normal)


def _recovery_reason_for(asan: str, new_bug: bool, outcome: str,
                         args: argparse.Namespace) -> str:
    if asan == "real" and args.recover_on_asan:
        return "asan_real"
    if new_bug and args.recover_on_bug:
        return "bug"
    if outcome == "hard_timeout" and args.recover_on_timeout:
        return "hard_timeout"
    return ""


def _mount_failure_kind(outcome: str, summary: dict) -> str:
    if outcome == "unhealthy":
        return "unhealthy"
    if outcome == "exited" and \
            str(summary.get("stop_reason") or "") == "oracle_errors":
        return "oracle_errors"
    return ""


def _unexpected_stop_reason(outcome: str, summary: dict,
                            new_bug: bool) -> str:
    if outcome != "exited":
        return ""
    reason = str(summary.get("stop_reason") or "")
    if reason in ("interrupted", "initial", "max_iterations"):
        return reason
    if reason == "stop_on_bug" and not new_bug:
        return reason
    return ""


def _register_mount_failure(state: dict, progress: bool,
                            args: argparse.Namespace
                            ) -> tuple[int, bool, bool]:
    """Update mount-failure/streak counters and return action flags."""
    count = int(state.get("consecutive_mount_failures", 0) or 0) + 1
    state["consecutive_mount_failures"] = count
    state["consecutive_streak"] = 0 if progress else int(
        state.get("consecutive_streak", 0) or 0) + 1
    escalate = count >= args.mount_failure_escalate_after
    streak_limit = (
        args.max_recovery_streak > 0 and
        state["consecutive_streak"] >= args.max_recovery_streak)
    return count, escalate, streak_limit


def _update_progress_baselines(state: dict, summary: dict) -> None:
    for key, state_key in (
            ("dag_pair_hashes_total", "last_dag_pairs"),
            ("dag_sched_total", "last_dag_sched"),
            ("coverage_cli_total", "last_coverage_cli"),
            ("coverage_srv_total", "last_coverage_srv")):
        if key not in summary:
            continue
        try:
            state[state_key] = int(summary.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue


def _append_record(run_dir: str, record: dict) -> None:
    campaign_dir = os.path.join(run_dir, "campaign")
    os.makedirs(campaign_dir, exist_ok=True)
    path = os.path.join(campaign_dir, "campaign.jsonl")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _guidance_int(payload: dict, key: str, default: int,
                  *, allow_minus_one: bool = False) -> int:
    value = payload.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool):
        raise CampaignError("guidance %s must be an integer" % key)
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise CampaignError("guidance %s must be an integer" % key) from exc
    if result < -1 or (result == -1 and not allow_minus_one):
        raise CampaignError("guidance %s has invalid value %r" % (key, value))
    return result


def _guidance_number(payload: dict, key: str, default: float) -> float:
    value = payload.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool):
        raise CampaignError("guidance %s must be a number" % key)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CampaignError("guidance %s must be a number" % key) from exc
    if not math.isfinite(number) or number < 0:
        raise CampaignError(
            "guidance %s must be finite and non-negative" % key)
    return number


def _guidance_weights(payload: dict) -> dict[str, dict[str, int]]:
    raw = payload.get("weights")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise CampaignError("guidance weights must be an object")
    weights: dict[str, dict[str, int]] = {}
    for root, row in raw.items():
        if not isinstance(row, dict):
            raise CampaignError(
                "guidance weights row for %r must be an object" % (root,))
        converted: dict[str, int] = {}
        for parallel, weight in row.items():
            if isinstance(weight, bool) or not isinstance(weight, int) or \
                    weight < 0:
                raise CampaignError(
                    "guidance weight %r/%r must be a non-negative integer" %
                    (root, parallel))
            converted[str(parallel)] = int(weight)
        weights[str(root)] = converted
    return weights


def _weights_regressed(previous: dict[str, dict[str, int]],
                       current: dict[str, dict[str, int]]) -> str:
    """Return the first sparse weight that decreased, or an empty string."""
    for root in set(previous) | set(current):
        previous_row = previous.get(root, {})
        current_row = current.get(root, {})
        for parallel in set(previous_row) | set(current_row):
            before = int(previous_row.get(parallel, 1))
            after = int(current_row.get(parallel, 1))
            if after < before:
                return "%s/%s" % (root, parallel)
    return ""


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
    weights = _guidance_weights(payload)
    baseline_dirty = payload.get("baseline_dirty", False)
    if not isinstance(baseline_dirty, bool):
        raise CampaignError("guidance baseline_dirty must be a boolean")
    dirty_since = _guidance_int(
        payload, "baseline_dirty_since_iteration", -1, allow_minus_one=True)
    if not baseline_dirty and dirty_since != -1:
        raise CampaignError(
            "guidance baseline_dirty_since_iteration must be -1 when clean")
    return {
        "iteration": _guidance_int(payload, "iteration", 0),
        "max_period": _guidance_number(payload, "max_period", 0.0),
        "last_confirm_period": _guidance_number(
            payload, "last_confirm_period", 0.0),
        "update_count": _guidance_int(payload, "update_count", 0),
        "last_update_iteration": _guidance_int(
            payload, "last_update_iteration", -1, allow_minus_one=True),
        "baseline_dirty": baseline_dirty,
        "baseline_dirty_since_iteration": dirty_since,
        "weights": weights,
        "nondefault_weights": sparse_weight_count(weights),
    }


def _initial_run_state_exists(run_dir: str, feedback_root: str) -> bool:
    if os.path.exists(guidance_path(run_dir)):
        return True
    return _resume_ready(feedback_root)


def _fuse_pids_by_mount(mounts: list[str],
                        fifos: list[str] | None = None
                        ) -> dict[str, list[int]]:
    result = {mount: [] for mount in mounts}
    if fifos is not None:
        if len(fifos) != len(mounts):
            return result
        try:
            by_fifo = setup.fuse_processes_by_fifo()
        except OSError:
            return result
        for mount, fifo in zip(mounts, fifos):
            result[mount] = list(by_fifo.get(fifo, []))
        return result
    # Legacy cmdline fallback for callers without configured FIFOs.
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


def _mounts_healthy(mounts: list[str], fifos: list[str] | None = None
                    ) -> tuple[bool, dict[str, list[int]]]:
    """Fast, non-blocking FUSE/mount-table liveness check.

    The monitor runs every few seconds.  Do not use findmnt here: resolving a
    dead FUSE path can block for its full timeout.  Per-mount identity comes
    from UCOV_SPEC_FIFO (the identity libucov itself uses), and the exact
    mount entry comes directly from /proc/self/mountinfo.
    """
    pids = _fuse_pids_by_mount(mounts, fifos)
    for mount in mounts:
        if not pids.get(mount):
            return False, pids
        try:
            info = setup.mountinfo_exact(mount)
        except OSError:
            info = None
        if not info or info.get("target") != mount:
            return False, pids
        if info.get("fstype") not in setup.GLUSTER_FSTYPES:
            return False, pids
    return True, pids


def _stop_fuzzer(proc: subprocess.Popen, grace_sec: float,
                 term_sec: float, *, urgent: bool = False) -> None:
    """Stop the fuzzer exactly once with SIGINT, then TERM/KILL if needed.

    ``urgent`` uses a short grace for hard-timeout/over-age paths so the old
    FUSE generation can be force-stopped well before the 600s ASan window.
    The caller must not send a separate SIGINT before calling this function.
    """
    if proc.poll() is not None:
        return
    grace = max(0.0, float(grace_sec))
    term = max(0.0, float(term_sec))
    kill_wait = 10.0
    if urgent:
        grace = min(grace, URGENT_STOP_GRACE_SEC)
        term = min(term, URGENT_TERM_GRACE_SEC)
        kill_wait = 5.0
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGINT)
        else:  # pragma: no cover
            proc.send_signal(signal.SIGINT)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=grace)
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
        proc.wait(timeout=term)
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
        proc.wait(timeout=kill_wait)
    except subprocess.TimeoutExpired:
        pass


def _monitor_fuzzer(proc: subprocess.Popen, mounts: list[str],
                    fifos: list[str] | None, mount_start: float,
                    hard_age_sec: float, interval_sec: float) -> str:
    """Watch a segment and return why it should stop.

    Deadline has priority over the health result.  The monitor never sends
    signals itself; the caller stops the process once in its finally block.
    """
    deadline = mount_start + hard_age_sec
    interval = max(0.2, float(interval_sec))
    reserve = min(HEALTH_PROBE_RESERVE_SEC,
                  max(0.0, float(hard_age_sec) * 0.1))
    while True:
        if proc.poll() is not None:
            return "exited"
        now = time.monotonic()
        if now >= deadline:
            return "hard_timeout"
        remaining = deadline - now
        # Do not start a potentially blocking probe at the very end of the
        # generation's life; sleep boundedly to the deadline instead.
        if remaining <= reserve:
            time.sleep(max(0.0, min(interval, remaining)))
            continue
        try:
            healthy, _pids = _mounts_healthy(mounts, fifos)
        except OSError:
            healthy = False
        if proc.poll() is not None:
            return "exited"
        if time.monotonic() >= deadline:
            return "hard_timeout"
        if not healthy:
            return "unhealthy"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "hard_timeout"
        time.sleep(max(0.0, min(interval, remaining)))


def _known_asan_log(text: str) -> bool:
    """Return True only for the known fiber CHECK, with no other CHECK.

    ASan CHECK lines are short and may be followed by an
    ``asan_descriptions.cc`` CHECK.  A log is a known false positive only
    when it contains both the poisoning line and the nptl deallocation stack,
    and every ``CHECK failed`` line in it is the poisoning line.
    """
    if KNOWN_ASAN_CHECK not in text or KNOWN_ASAN_STACK not in text:
        return False
    allowed = (KNOWN_ASAN_CHECK,) + KNOWN_ASAN_EXTRA_CHECKS
    for line in text.splitlines():
        if "CHECK failed" in line and \
                not any(check in line for check in allowed):
            return False
    return True


def _classify_asan_since(wall_start: float) -> str:
    known = False
    for path in glob.glob("/root/daemon-log.*"):
        try:
            if os.path.getmtime(path) + 2 < wall_start:
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if "ERROR: AddressSanitizer" in text:
            return "real"
        if _known_asan_log(text):
            known = True
        elif "CHECK failed" in text:
            return "real"
    return "known" if known else "none"


def _asan_logs_since(wall_start: float) -> list[str]:
    paths = []
    for path in glob.glob("/root/daemon-log.*"):
        try:
            if os.path.getmtime(path) + 2 < wall_start:
                continue
        except OSError:
            continue
        paths.append(path)
    return sorted(paths)


def _preserve_asan_logs(run_dir: str, segment: int,
                        wall_start: float) -> dict:
    """Copy this segment's daemon logs before a server recovery."""
    source_paths = _asan_logs_since(wall_start)
    out_dir = os.path.join(
        _campaign_dir(run_dir), "recovery", "asan-%06d" % segment)
    entries = []
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        return {"segment": segment, "logs": entries,
                "error": str(exc), "saved_at": time.time()}
    for source in source_paths:
        name = os.path.basename(source)
        target = os.path.join(out_dir, name)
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


def _preserve_startup_evidence(run_dir: str, segment: int) -> dict:
    """Copy startup consistency artifacts before a recovery rebootstrap."""
    campaign_dir = _campaign_dir(run_dir)
    sources = [
        os.path.join(run_dir, "startup_diff.txt"),
        os.path.join(run_dir, "startup_diffs.json"),
        os.path.join(run_dir, "summary.json"),
        os.path.join(campaign_dir, "segment-%06d.fuzzer.log" % segment),
    ]
    out_dir = os.path.join(campaign_dir, "recovery",
                           "startup-%06d" % segment)
    entries = []
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        return {"segment": segment, "files": entries,
                "error": str(exc), "saved_at": time.time()}
    for source in sources:
        if not os.path.isfile(source):
            continue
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
    return {"segment": segment, "files": entries, "saved_at": time.time()}


def _run_setup(args: argparse.Namespace, *, rebootstrap: bool,
               initial: bool = False, seed_source: str = "",
               reset_ucov: bool = False) -> None:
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
        "--top-name", args.top_marker,
    ])
    if rebootstrap and (reset_ucov or (initial and args.initial_reset_ucov)):
        command.append("--reset-ucov")
    source = seed_source
    if not source and initial:
        source = args.initial_seed_source
    if rebootstrap and source:
        command.extend(["--seed-source", source])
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


def _remount_clients(args: argparse.Namespace) -> None:
    last_error = None
    for attempt in range(args.max_remount_failures + 1):
        try:
            _run_setup(args, rebootstrap=False)
            return
        except CampaignError as exc:
            last_error = exc
            log("remount attempt %d failed: %s" % (attempt + 1, exc))
    raise CampaignError("remount failed: %s" % last_error)


def _setup_log_has_ucov_error(run_dir: str) -> bool:
    path = os.path.join(_campaign_dir(run_dir), "setup-rebootstrap.log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read().lower()
    except OSError:
        return False
    text = text.rsplit("\n+ ", 1)[-1]
    keywords = (
        "ucov pool not found", "ucov pool",
        "ucov fifo missing", "ucov fifo",
        "bootstrap helper not found",
        "existing pool is invalid", "pool is invalid", "pool not found",
        "use --reset", "invalid/stale",
        "ucov broker is not running",
        "server ucov areas are empty",
        "no process with 16 ucov client areas",
        "shmat", "shmget",
    )
    return any(keyword in text for keyword in keywords)


def _run_fuzzer_restore(args: argparse.Namespace, fuzzer_config: dict) -> None:
    command = str(fuzzer_config.get("restore_cmd") or "")
    if not command:
        raise CampaignError(
            "recovery needs --recovery-seed-source or a fuzzer "
            "--restore-cmd")
    tops = [os.path.join(mount, args.top_marker) for mount in args.mounts]
    env = os.environ.copy()
    env["HORCRUX_RUN_DIR"] = args.run_dir
    env["HORCRUX_MOUNTS"] = "\n".join(tops)
    env["HORCRUX_DFS_TYPE"] = str(fuzzer_config.get("dfs_type") or "glusterfs")
    env["HORCRUX_TOP_MARKER"] = args.top_marker
    if getattr(args, "server_root", ""):
        env["HORCRUX_ORANGEFS_SERVER_ROOT"] = str(args.server_root)
    restore_conf = str(fuzzer_config.get("restore_conf") or "")
    if restore_conf:
        env["HORCRUX_RESTORE_CONF"] = restore_conf
    timeout = float(fuzzer_config.get("restore_timeout") or 600.0)
    log_path = os.path.join(_campaign_dir(args.run_dir), "recovery.log")
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("\n+ %s\n" % command)
        handle.flush()
        popen_kwargs: dict = {
            "shell": True,
            "cwd": args.run_dir,
            "env": env,
            "stdout": handle,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(command, **popen_kwargs)
        except OSError as exc:
            raise CampaignError(
                "cannot run recovery restore: %s" % exc) from exc
        try:
            returncode = proc.wait(timeout=timeout)
        except BaseException as exc:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            if isinstance(exc, subprocess.TimeoutExpired):
                raise CampaignError(
                    "recovery restore timed out after %.0fs" % timeout) from exc
            raise
    if returncode != 0:
        raise CampaignError(
            "recovery restore failed with status %d; see %s" %
            (returncode, log_path))


def _run_recovery_restore(args: argparse.Namespace, fuzzer_config: dict,
                          *, reset_ucov: bool) -> None:
    """Rebootstrap and restore the initial tree.

    Explicit recovery seed wins.  Otherwise the fuzzer restore command is
    preferred over the one-shot ``--initial-seed-source`` because it is
    validated on every invocation and matches the fuzzer's own restore path.
    """
    seed_source = args.recovery_seed_source
    if not seed_source and fuzzer_config.get("restore_cmd"):
        _run_setup(args, rebootstrap=True, initial=False,
                   reset_ucov=reset_ucov)
        _run_fuzzer_restore(args, fuzzer_config)
        return
    if not seed_source:
        seed_source = args.initial_seed_source
    if seed_source:
        _run_setup(args, rebootstrap=True, initial=False,
                   seed_source=seed_source, reset_ucov=reset_ucov)
        return
    raise CampaignError(
        "recovery needs --recovery-seed-source or a fuzzer --restore-cmd")


def _recovery_source_available(args: argparse.Namespace,
                               fuzzer_config: dict) -> bool:
    return bool(args.recovery_seed_source or args.initial_seed_source or
                fuzzer_config.get("restore_cmd"))


def _perform_recovery(args: argparse.Namespace, state: dict,
                      fuzzer_config: dict, reason: str,
                      segment: int) -> bool:
    _write_pending(args.run_dir, reason, segment=segment)
    log("recovery started: reason=%s segment=%d" % (reason, segment))
    start = time.monotonic()
    used_reset = False
    try:
        if args.recover_reset_ucov == "always":
            _run_recovery_restore(args, fuzzer_config, reset_ucov=True)
            used_reset = True
        else:
            try:
                _run_recovery_restore(args, fuzzer_config, reset_ucov=False)
            except CampaignError as exc:
                if (args.recover_reset_ucov == "on-ucov-failure" and
                        _setup_log_has_ucov_error(args.run_dir)):
                    log("rebootstrap failed; retrying with --reset-ucov: %s"
                        % exc)
                    _run_recovery_restore(args, fuzzer_config,
                                          reset_ucov=True)
                    used_reset = True
                else:
                    raise
        healthy, _pids = _mounts_healthy(args.mounts, args.setup_fifos)
        if not healthy:
            raise CampaignError("mounts are unhealthy after recovery")
        _clear_pending(args.run_dir)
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
        if used_reset:
            state["coverage_epoch"] = int(
                state.get("coverage_epoch", 1) or 1) + 1
        _write_campaign_state(args.run_dir, state)
        log("recovery failed after %s: %s" %
            (_format_seconds(elapsed), exc))
        return False
    elapsed = time.monotonic() - start
    state["total_recovery_sec"] = float(
        state.get("total_recovery_sec", 0) or 0) + elapsed
    state["total_recoveries"] = int(
        state.get("total_recoveries", 0) or 0) + 1
    # consecutive_failures is reset only after a segment actually fuzzes;
    # a successful rebootstrap followed by a failed startup must still
    # accumulate toward --max-recovery-failures.
    state["last_recovery_reason"] = reason
    state["consecutive_mount_failures"] = 0
    if used_reset:
        state["coverage_epoch"] = int(
            state.get("coverage_epoch", 1) or 1) + 1
    _write_campaign_state(args.run_dir, state)
    log("recovery complete: reason=%s segment=%d elapsed=%s%s" %
        (reason, segment, _format_seconds(elapsed),
         " coverage_epoch=%d" % state["coverage_epoch"]
         if used_reset else ""))
    return True


def _guidance_record(guidance):
    """Compact guidance for campaign records; never duplicate weights."""
    if not isinstance(guidance, dict):
        return guidance
    record = dict(guidance)
    weights = record.pop("weights", None)
    if weights is None:
        record["weights_sha256"] = ""
    else:
        payload = json.dumps(
            weights, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record["weights_sha256"] = hashlib.sha256(payload).hexdigest()
    return record


def _write_segment_record(args: argparse.Namespace, record: dict) -> None:
    if isinstance(record.get("guidance"), dict):
        record = dict(record)
        record["guidance"] = _guidance_record(record["guidance"])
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
    parser.add_argument("--total-fuzz-sec", type=lambda value: _duration(value, allow_zero=True), default=None,
                        help="cumulative fuzzing budget persisted across restarts "
                             "(0 clears the stored target; omitted keeps it)")
    parser.add_argument("--hard-mount-age-sec", type=float, default=510.0)
    parser.add_argument("--health-interval-sec", type=float, default=5.0)
    parser.add_argument("--setup-path", default="")
    parser.add_argument("--setup-server", required=True)
    parser.add_argument("--setup-volume", default="horcrux-test-volume")
    parser.add_argument("--setup-fifos", nargs=3, default=[
        "/root/shmID-tid-A", "/root/shmID-tid-B", "/root/shmID-tid-C"])
    parser.add_argument("--initial-rebootstrap", action="store_true")
    parser.add_argument("--initial-reset-ucov", action="store_true")
    parser.add_argument("--initial-seed-source", default="")
    parser.add_argument("--recovery-seed-source", default="",
                        help="initial tree source for recovery; falls back "
                             "to the fuzzer restore-cmd, then "
                             "--initial-seed-source")
    parser.add_argument("--remount-timeout-sec", type=float, default=180.0)
    parser.add_argument("--rebootstrap-timeout-sec", type=float, default=900.0)
    parser.add_argument("--stop-grace-sec", type=float, default=30.0)
    parser.add_argument("--term-grace-sec", type=float, default=10.0)
    parser.add_argument("--max-remount-failures", type=int, default=1)
    parser.add_argument("--max-segment-failures", type=int, default=2,
                        help="deprecated; recovery counters are used")
    parser.add_argument("--continue-on-bug", action="store_true",
                        help="deprecated; recovery is enabled by default")
    # argparse.BooleanOptionalAction exists only in Python 3.9+, while the
    # GlusterFS VM may still provide Python 3.8.  Spell out each
    # --flag/--no-flag pair explicitly so both generations behave alike.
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
    parser.add_argument("--recover-reset-ucov",
                        choices=("never", "on-ucov-failure", "always"),
                        default="on-ucov-failure")
    parser.add_argument("--max-recovery-failures", type=int, default=3)
    parser.add_argument("--max-recovery-streak", type=int, default=10)
    parser.add_argument("--mount-failure-escalate-after", type=int, default=2,
                        help="consecutive unhealthy/oracle_errors segments "
                             "before escalating from normal remount to full "
                             "recovery")
    parser.add_argument("--allow-missing-guidance", action="store_true")
    args = parser.parse_args(argv)
    if not args.top_marker or "/" in args.top_marker or \
            args.top_marker in (".", ".."):
        parser.error("--top-marker must be a single path component")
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
    if args.max_recovery_failures < 0:
        parser.error("--max-recovery-failures must be >= 0")
    if args.max_recovery_streak < 0:
        parser.error("--max-recovery-streak must be >= 0")
    if args.mount_failure_escalate_after < 1:
        parser.error("--mount-failure-escalate-after must be >= 1")
    if args.continue_on_bug and args.recover_on_bug:
        parser.error("--continue-on-bug requires --no-recover-on-bug")
    args.run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    if args.feedback_dir:
        args.feedback_dir = os.path.abspath(os.path.expanduser(args.feedback_dir))
    if args.recovery_seed_source:
        args.recovery_seed_source = os.path.abspath(
            os.path.expanduser(args.recovery_seed_source))
        if not os.path.isdir(args.recovery_seed_source):
            parser.error("--recovery-seed-source is not a directory: %s" %
                         args.recovery_seed_source)
    if args.initial_seed_source:
        args.initial_seed_source = os.path.abspath(
            os.path.expanduser(args.initial_seed_source))
        if not os.path.isdir(args.initial_seed_source):
            parser.error("--initial-seed-source is not a directory: %s" %
                         args.initial_seed_source)
    args.mounts = [os.path.abspath(os.path.expanduser(path))
                   for path in args.mounts]
    args.setup_fifos = [posixpath.normpath(path)
                        for path in args.setup_fifos]
    if not args.setup_path:
        here = os.path.dirname(os.path.abspath(__file__))
        args.setup_path = os.path.join(here, "restore", "setup_glusterfs.py")
    args.setup_path = os.path.abspath(os.path.expanduser(args.setup_path))
    if not os.path.isfile(args.setup_path):
        parser.error("setup script not found: %s" % args.setup_path)
    return args


class CampaignInterrupted(KeyboardInterrupt):
    pass


def _raise_interrupted(signum, _frame):
    raise CampaignInterrupted("received signal %d" % signum)


def _install_signal_handlers() -> dict:
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _raise_interrupted)
        except (OSError, ValueError):
            continue
    return previous


def _restore_signal_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            continue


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
    try:
        os.makedirs(args.run_dir, exist_ok=True)
    except OSError as exc:
        log("cannot create run-dir %s: %s" % (args.run_dir, exc))
        return 2
    feedback_root = _feedback_root(args.run_dir, args.feedback_dir)
    try:
        lock = _acquire_lock(os.path.join(args.run_dir, "campaign.lock"))
    except (CampaignError, OSError) as exc:
        log("cannot acquire campaign lock: %s" % exc)
        return 2
    state = None
    previous_signals = _install_signal_handlers()
    try:
        state = _load_campaign_state(args.run_dir)
        now = time.time()
        if args.total_fuzz_sec is not None:
            state["target_fuzz_sec"] = float(args.total_fuzz_sec)
        _print_campaign_state("campaign resume", state)
        if not float(state.get("first_started_at", 0) or 0):
            state["first_started_at"] = now
        state["last_started_at"] = now
        state["last_invocation_fuzz_sec"] = 0.0
        state["next_segment"] = max(
            1, int(state.get("next_segment", 1) or 1))
        _write_campaign_state(args.run_dir, state)

        fuzzer_config = _load_fuzzer_config(args.fuzzer_config)
        config_top = fuzzer_config.get("top_marker")
        if config_top is not None and config_top != args.top_marker:
            log("fuzzer config --top-marker %r does not match campaign "
                "--top-marker %r" % (config_top, args.top_marker))
            return 2
        if not _recovery_source_available(args, fuzzer_config):
            log("recovery requires --recovery-seed-source, "
                "--initial-seed-source, or a fuzzer --restore-cmd")
            return 2
        try:
            if args.initial_rebootstrap:
                if _initial_run_state_exists(args.run_dir, feedback_root):
                    log("--initial-rebootstrap requires a fresh run-dir/"
                        "feedback-dir (run state already exists)")
                    return 2
                _run_setup(args, rebootstrap=True, initial=True)
        except CampaignError as exc:
            log("initial setup failed: %s" % exc)
            return 2

        pending = _read_pending(args.run_dir)
        if pending:
            log("found pending recovery from a previous campaign: %s" %
                (pending.get("reason") or "unknown"))
        prior_summary = _read_summary(args.run_dir) or {}
        prior_bugs = int(prior_summary.get("bugs", 0) or 0)
        # The feedback journal is authoritative; summary.json may be stale
        # if a previous campaign was killed mid-segment.
        feedback_bugs = _feedback_bug_count(feedback_root)
        if feedback_bugs is not None and feedback_bugs > prior_bugs:
            prior_bugs = feedback_bugs
        previous_guidance = _read_guidance(args.run_dir)
        segment = int(state.get("next_segment", 1) or 1)
        invocation_start = time.monotonic()

        while True:
            # Recover pending findings even when the fuzzing budget has just
            # been reached; the campaign owns the tree restore after a bug.
            pending = _read_pending(args.run_dir)
            recovered = False
            if pending:
                reason = str(pending.get("reason") or "pending")
                log("pending recovery: reason=%s segment=%d" %
                    (reason, segment))
                if not _perform_recovery(args, state, fuzzer_config,
                                         reason, segment):
                    failures = int(state.get("consecutive_failures", 0) or 0)
                    streak = int(state.get("consecutive_streak", 0) or 0)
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
                log("target fuzz duration reached: %s/%s" % (
                    _format_seconds(total_fuzz), _format_seconds(target)))
                break
            if args.total_sec > 0 and \
                    time.monotonic() - invocation_start >= args.total_sec:
                log("invocation wall duration reached")
                break

            if not pending:
                try:
                    _remount_clients(args)
                except CampaignError as exc:
                    log("normal remount failed: %s" % exc)
                    _write_pending(args.run_dir, "remount_failure",
                                   segment=segment)
                    state["consecutive_streak"] = int(
                        state.get("consecutive_streak", 0) or 0) + 1
                    _write_campaign_state(args.run_dir, state)
                    if args.max_recovery_streak > 0 and \
                            state["consecutive_streak"] >= args.max_recovery_streak:
                        log("recovery streak reached (remount failure); "
                            "stopping")
                        return 6
                    continue

            healthy, pids = _mounts_healthy(args.mounts, args.setup_fifos)
            if not healthy:
                log("mounts are unhealthy after setup; scheduling recovery")
                _write_pending(args.run_dir, "unhealthy", segment=segment)
                state["consecutive_streak"] = int(
                    state.get("consecutive_streak", 0) or 0) + 1
                _write_campaign_state(args.run_dir, state)
                if args.max_recovery_streak > 0 and \
                        state["consecutive_streak"] >= args.max_recovery_streak:
                    log("recovery streak reached (unhealthy mounts); stopping")
                    return 6
                continue

            segment = max(segment, int(state.get("next_segment", 1) or 1))
            state["next_segment"] = segment + 1
            state["last_segment"] = segment
            state["last_segment_started_at"] = time.time()
            state["last_segment_elapsed_sec"] = 0.0
            _write_campaign_state(args.run_dir, state)

            _clear_summary(args.run_dir)
            _clear_started_marker(args.run_dir)
            mount_start = time.monotonic()
            mount_wall_start = time.time()
            resume = _resume_ready(feedback_root)
            if resume and not guidance_exists(guidance_path(args.run_dir)) \
                    and not args.allow_missing_guidance:
                log("resume has no guidance_state.json; start a new run-dir or "
                    "pass --allow-missing-guidance")
                return 2
            command = _fuzzer_command(
                fuzzer_config, run_dir=args.run_dir, mounts=args.mounts,
                top_marker=args.top_marker, segment_sec=args.segment_sec,
                feedback_dir=args.feedback_dir, resume=resume,
                recover_on_bug=args.recover_on_bug,
                stop_marker=_pending_path(args.run_dir))
            campaign_dir = _campaign_dir(args.run_dir)
            os.makedirs(campaign_dir, exist_ok=True)
            segment_log = os.path.join(
                campaign_dir, "segment-%06d.fuzzer.log" % segment)
            proc = None
            outcome = ""
            try:
                with open(segment_log, "ab", buffering=0) as log_handle:
                    log_handle.write(("\n+ %s\n" % " ".join(
                        shlex.quote(part) for part in command)).encode("utf-8"))
                    proc = subprocess.Popen(
                        command, stdout=log_handle, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, start_new_session=True)
                outcome = _monitor_fuzzer(
                    proc, args.mounts, args.setup_fifos, mount_start,
                    args.hard_mount_age_sec, args.health_interval_sec)
            finally:
                if proc is not None:
                    mount_age = time.monotonic() - mount_start
                    urgent = (
                        outcome == "hard_timeout" or
                        (outcome == "unhealthy" and
                         mount_age >= args.hard_mount_age_sec -
                         URGENT_AGE_MARGIN_SEC))
                    _stop_fuzzer(proc, args.stop_grace_sec,
                                 args.term_grace_sec, urgent=urgent)

            summary_raw = _read_summary(args.run_dir)
            summary = summary_raw or {}
            summary_missing = summary_raw is None
            pending_after = _read_pending(args.run_dir)
            guidance = _read_guidance(args.run_dir)
            asan = _classify_asan_since(mount_wall_start)
            bugs, marker_bug = _segment_bug_count(
                summary, pending_after, prior_bugs)
            # The feedback journal is updated when the bug is recorded, even
            # if the process dies before writing summary.json or the marker.
            feedback_bugs = _feedback_bug_count(feedback_root)
            if feedback_bugs is not None:
                bugs = max(bugs, feedback_bugs)
            startup_ok = summary.get("startup_ok", True)
            startup_allowed = _startup_allowed(summary)
            # A refused startup summary reports bugs=0 because fuzzing never
            # began; do not let it lower the cumulative bug baseline.
            if not startup_allowed:
                bugs = max(bugs, prior_bugs)
            new_bug = bugs > prior_bugs
            # A recovery is successful once its fuzzer actually starts.  The
            # marker is written after the startup consistency check; if it
            # was lost, a final summary with startup_allowed is also proof.
            # A startup hang has neither, so the failure counter is not reset.
            started = (_fuzzer_started(args.run_dir) or
                       (not summary_missing and startup_allowed))
            if started and not summary.get("guidance_save_error"):
                state["consecutive_failures"] = 0
            elapsed_raw = _segment_elapsed(
                summary, missing=summary_missing,
                wall_sec=time.time() - mount_wall_start,
                segment_sec=args.segment_sec,
                hard_age_sec=args.hard_mount_age_sec)
            elapsed = elapsed_raw if startup_allowed else 0.0
            state["total_fuzz_sec"] = float(
                state.get("total_fuzz_sec", 0) or 0) + elapsed
            state["last_invocation_fuzz_sec"] = float(
                state.get("last_invocation_fuzz_sec", 0) or 0) + elapsed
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
                    state["last_segment_stopped_at"] = float(summary.get("end"))
                except (TypeError, ValueError):
                    pass
            progress = _segment_progress(
                summary, state, asan=asan, new_bug=new_bug,
                outcome=outcome, returncode=proc.returncode,
                segment_sec=args.segment_sec)
            _update_progress_baselines(state, summary)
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
                "total_fuzz_sec": state.get("total_fuzz_sec", 0),
                "remaining_fuzz_sec": state.get("remaining_fuzz_sec", 0),
                "fuse_pids": pids,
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

            if asan == "real":
                try:
                    record["asan_logs"] = _preserve_asan_logs(
                        args.run_dir, segment, mount_wall_start)
                except OSError as exc:
                    record["asan_logs"] = {
                        "segment": segment, "logs": [],
                        "error": str(exc), "saved_at": time.time(),
                    }
            if not startup_allowed:
                try:
                    record["startup_evidence"] = _preserve_startup_evidence(
                        args.run_dir, segment)
                except OSError as exc:
                    record["startup_evidence"] = {
                        "segment": segment, "files": [],
                        "error": str(exc), "saved_at": time.time(),
                    }

            guidance_missing = (guidance is None and
                                not args.allow_missing_guidance)
            guidance_regressed = False
            regressed_weight = ""
            if guidance is not None and previous_guidance is not None:
                regressed_weight = _weights_regressed(
                    previous_guidance["weights"], guidance["weights"])
                guidance_regressed = bool(
                    guidance["max_period"] + 1e-9 <
                    previous_guidance["max_period"] or
                    guidance["update_count"] <
                    previous_guidance["update_count"] or
                    regressed_weight)

            recovery_reason = _recovery_reason_for(
                asan, new_bug, outcome, args)
            mount_failure_kind = _mount_failure_kind(outcome, summary)

            if asan == "real" and not args.recover_on_asan:
                record["recovery_reason"] = "asan_real_disabled"
                record["action"] = "stop"
                _write_segment_record(args, record)
                log("real AddressSanitizer report; recovery disabled; "
                    "stopping")
                return 4
            if new_bug and not args.recover_on_bug and not args.continue_on_bug:
                record["recovery_reason"] = "bug_recovery_disabled"
                record["action"] = "stop"
                _write_segment_record(args, record)
                log("new bug count %d > %d; stopping" %
                    (bugs, prior_bugs))
                return 3

            if guidance_missing or guidance_regressed:
                if recovery_reason:
                    record["recovery_reason"] = recovery_reason
                    record["action"] = "recovery_before_stop"
                else:
                    record["action"] = "stop"
                _write_segment_record(args, record)
                if guidance_missing:
                    log("guidance_state.json is missing after segment %d; "
                        "stopping" % segment)
                else:
                    log("guidance regressed across segments%s; stopping" %
                        ((" (weight %s)" % regressed_weight)
                         if regressed_weight else ""))
                if recovery_reason:
                    log("performing recovery before stopping: reason=%s" %
                        recovery_reason)
                    _perform_recovery(args, state, fuzzer_config,
                                      recovery_reason, segment)
                return 6

            if not recovery_reason and outcome == "hard_timeout" and \
                    not args.recover_on_timeout:
                record["recovery_reason"] = "timeout_recovery_disabled"
                record["action"] = "stop"
                _write_segment_record(args, record)
                log("hard mount-age timeout; recovery disabled; stopping")
                return 6

            # The known fiber CHECK makes the fuzzer exit non-zero by design.
            # That alone is not a fuzzer failure: record it and remount.
            known_asan_exit = (
                asan == "known" and outcome == "exited" and
                proc.returncode not in (0, None))
            if known_asan_exit:
                log("known ASan segment exited with status %s; continuing "
                    "with a normal remount" % proc.returncode)
            unexpected_stop = _unexpected_stop_reason(
                outcome, summary, new_bug)
            fuzzer_failed = (
                bool(summary.get("guidance_save_error")) or
                bool(unexpected_stop) or
                (outcome == "exited" and proc.returncode not in (0, None)
                 and startup_allowed and not known_asan_exit and
                 not mount_failure_kind)
            )

            if not startup_allowed and not recovery_reason:
                record["recovery_reason"] = "startup_inconsistent"
                record["action"] = "recovery"
                _write_segment_record(args, record)
                log("fuzzer startup consistency check refused "
                    "(startup_allowed=false); scheduling recovery")
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                pending_reason = ("recovery_startup" if recovered
                                  else "startup_inconsistent")
                _write_pending(args.run_dir, pending_reason,
                               segment=segment)
                prior_bugs = bugs
                previous_guidance = guidance
                _write_campaign_state(args.run_dir, state)
                failures = int(state.get("consecutive_failures", 0) or 0)
                streak = int(state.get("consecutive_streak", 0) or 0)
                if (args.max_recovery_failures > 0 and
                        failures >= args.max_recovery_failures) or \
                        (args.max_recovery_streak > 0 and
                         streak >= args.max_recovery_streak):
                    log("recovery retry limit reached after startup "
                        "inconsistency; stopping")
                    return 6
                continue

            if fuzzer_failed and not recovery_reason:
                record["recovery_reason"] = "fuzzer_failure"
                record["action"] = "recovery" if recovered else "stop"
                if unexpected_stop:
                    record["unexpected_stop"] = unexpected_stop
                _write_segment_record(args, record)
                log("fuzzer failed: outcome=%s returncode=%s "
                    "startup_allowed=%s unexpected_stop=%s"
                    % (outcome, proc.returncode, startup_allowed,
                       unexpected_stop or "-"))
                if recovered:
                    state["consecutive_failures"] = int(
                        state.get("consecutive_failures", 0) or 0) + 1
                    state["consecutive_streak"] = int(
                        state.get("consecutive_streak", 0) or 0) + 1
                    _write_pending(args.run_dir, "recovery_startup",
                                   segment=segment)
                    _write_campaign_state(args.run_dir, state)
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
                _write_segment_record(args, record)
                _write_pending(args.run_dir, recovery_reason,
                               segment=segment, new_bug=new_bug,
                               bugs=bugs)
                state["consecutive_streak"] = 0 if progress else int(
                    state.get("consecutive_streak", 0) or 0) + 1
                _write_campaign_state(args.run_dir, state)
                prior_bugs = bugs
                previous_guidance = guidance
                log("segment %d: recovery scheduled reason=%s progress=%s" %
                    (segment, recovery_reason, progress))
                if args.max_recovery_streak > 0 and \
                        state["consecutive_streak"] >= args.max_recovery_streak:
                    log("recovery streak reached (%s); stopping" %
                        recovery_reason)
                    return 6
                continue

            # Known ASan is infrastructure, not a finding: record and use a
            # normal remount.  Never let it escalate or stop by itself, and
            # do not let it reset an unrelated mount-failure counter.
            if asan == "known":
                record["action"] = "normal_remount"
                _write_segment_record(args, record)
                if progress:
                    state["consecutive_streak"] = 0
                prior_bugs = bugs
                previous_guidance = guidance
                _write_campaign_state(args.run_dir, state)
                log("segment %d: known ASan recorded; normal remount next" %
                    segment)
                continue

            if mount_failure_kind:
                count, escalate, streak_limit = _register_mount_failure(
                    state, progress, args)
                record["mount_failure"] = mount_failure_kind
                record["mount_failure_count"] = count
                if escalate or streak_limit:
                    record["recovery_reason"] = mount_failure_kind
                    record["action"] = "recovery"
                    _write_segment_record(args, record)
                    _write_pending(args.run_dir, mount_failure_kind,
                                   segment=segment, outcome=outcome,
                                   stop_reason=summary.get("stop_reason"))
                    _write_campaign_state(args.run_dir, state)
                    prior_bugs = bugs
                    previous_guidance = guidance
                    log("segment %d: mount failure=%s count=%d/%d; "
                        "scheduling recovery progress=%s" % (
                            segment, mount_failure_kind, count,
                            args.mount_failure_escalate_after, progress))
                    if streak_limit:
                        log("recovery streak reached (%s); stopping" %
                            mount_failure_kind)
                        return 6
                    continue
                record["action"] = "normal_remount"
                _write_segment_record(args, record)
                prior_bugs = bugs
                previous_guidance = guidance
                _write_campaign_state(args.run_dir, state)
                log("segment %d: mount failure=%s count=%d/%d; "
                    "normal remount next" % (
                        segment, mount_failure_kind, count,
                        args.mount_failure_escalate_after))
                continue

            record["action"] = "normal_remount"
            _write_segment_record(args, record)
            state["consecutive_streak"] = 0
            state["consecutive_failures"] = 0
            state["consecutive_mount_failures"] = 0
            prior_bugs = bugs
            previous_guidance = guidance
            _write_campaign_state(args.run_dir, state)
            log("segment %d: progress=%s bugs=%d total_fuzz=%s" % (
                segment, progress, bugs,
                _format_seconds(state.get("total_fuzz_sec", 0))))
            if guidance is not None:
                log("segment %d: max_period=%.3f update_count=%d "
                    "weights=%d dirty=%s" % (
                        segment, guidance["max_period"],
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
                _write_campaign_state(args.run_dir, state)
                _print_campaign_state("campaign stopped", state)
            except Exception as exc:
                log("could not write campaign state: %s" % exc)
        try:
            lock.close()
        except Exception:
            pass
        _restore_signal_handlers(previous_signals)

if __name__ == "__main__":
    raise SystemExit(main())
