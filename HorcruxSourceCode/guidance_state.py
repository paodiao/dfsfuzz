# -*- coding: utf-8 -*-
"""Persistent fuzzing-guidance state for segmented/resumed runs.

The feedback journal (``feedback_state.jsonl``) deliberately stores only the
cumulative coverage/DAG statistics.  This module stores the *strategy* that
the fuzzer uses to choose the next round:

* sparse dynamic weights from ``commands_map.CommandMap``;
* the global inconsistency high-water mark (``max_period``);
* the last confirmed inconsistency duration;
* guidance update counters;
* the dirty-baseline state;
* the global Python ``random`` state.

The state is written to ``<run-dir>/guidance_state.json`` with a sparse weight
delta so it stays small even though the full command table has thousands of
cells.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import dataclass, field
from collections.abc import Mapping
from typing import Dict, Iterable, List, Optional, Tuple


GUIDANCE_FILENAME = "guidance_state.json"
GUIDANCE_VERSION = 1
RNG_STATE_VERSION = 3
RNG_INTERNAL_WORDS = 625
UINT32_MAX = 0xFFFFFFFF


class GuidanceError(RuntimeError):
    """Raised when guidance state is missing where required, or malformed."""


@dataclass
class GuidanceState:
    """Decoded guidance values used by the fuzzer."""

    iteration: int = 0
    max_period: float = 0.0
    last_confirm_period: float = 0.0
    update_count: int = 0
    last_update_iteration: int = -1
    baseline_dirty: bool = False
    baseline_dirty_since_iteration: int = -1
    weights: Dict[str, Dict[str, int]] = field(default_factory=dict)
    random_state: Optional[dict] = None
    diag: List[str] = field(default_factory=list)


def guidance_path(run_dir: str) -> str:
    return os.path.join(run_dir, GUIDANCE_FILENAME)


def guidance_exists(path: str) -> bool:
    """Return True only for a non-empty guidance file.

    An empty file is treated as corrupt/ambiguous by the loader, but callers
    that only need to know whether a previous state exists should stop before
    silently overwriting it.
    """
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _command_strings(command_map) -> Tuple[List[str], List[str]]:
    roots = [str(command) for command in
             getattr(command_map, "temp_root_command_list", ())]
    parallels = [str(command) for command in
                 getattr(command_map, "temp_parallel_command_list", ())]
    if not roots or not parallels:
        # Fall back to the map keys for a caller that constructs a
        # CommandMap-like object in a test.
        roots = [str(key) for key in getattr(command_map, "map", {})]
        parallels = []
    return roots, parallels


def _fingerprint(strings: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for text in strings:
        payload = str(text).encode("utf-8")
        digest.update(len(payload).to_bytes(8, "big"))
        digest.update(payload)
    return digest.hexdigest()


def command_fingerprint(command_map) -> str:
    """Hash the exact root/parallel command sets used by the current build."""
    roots, parallels = _command_strings(command_map)
    return _fingerprint(["root"] + roots + ["parallel"] + parallels)


def sparse_weights(command_map) -> Dict[str, Dict[str, int]]:
    """Return only weights that differ from the default value of one."""
    result: Dict[str, Dict[str, int]] = {}
    table = getattr(command_map, "map", {})
    for root_key, row in table.items():
        if not isinstance(row, Mapping):
            continue
        changed: Dict[str, int] = {}
        for parallel_key, weight in row.items():
            if weight == 1:
                continue
            if isinstance(weight, bool) or not isinstance(weight, int):
                raise GuidanceError(
                    "non-integer weight for %r/%r: %r" %
                    (root_key, parallel_key, weight))
            if weight < 0:
                raise GuidanceError(
                    "negative weight for %r/%r: %r" %
                    (root_key, parallel_key, weight))
            changed[str(parallel_key)] = int(weight)
        if changed:
            result[str(root_key)] = changed
    return result


def sparse_weight_count(weights: Mapping[str, Mapping[str, int]]) -> int:
    return sum(len(row) for row in weights.values())


def apply_sparse_weights(command_map, weights: Mapping[str, Mapping[str, int]]) -> None:
    """Apply a validated sparse delta to a freshly created CommandMap."""
    if not isinstance(weights, Mapping):
        raise GuidanceError("guidance weights must be an object")
    table = getattr(command_map, "map", None)
    if not isinstance(table, dict):
        raise GuidanceError("command map is unavailable")
    for root_key, row in weights.items():
        root_key = str(root_key)
        if root_key not in table:
            raise GuidanceError("guidance has unknown root command %r" % root_key)
        if not isinstance(row, Mapping):
            raise GuidanceError("guidance row for %r must be an object" % root_key)
        for parallel_key, weight in row.items():
            parallel_key = str(parallel_key)
            if parallel_key not in table[root_key]:
                raise GuidanceError(
                    "guidance has unknown parallel command %r/%r" %
                    (root_key, parallel_key))
            if isinstance(weight, bool) or not isinstance(weight, int):
                raise GuidanceError(
                    "guidance weight for %r/%r must be an integer" %
                    (root_key, parallel_key))
            if weight < 0:
                raise GuidanceError(
                    "guidance weight for %r/%r must be non-negative" %
                    (root_key, parallel_key))
            table[root_key][parallel_key] = int(weight)


def _finite_nonnegative(value, label: str) -> float:
    if isinstance(value, bool):
        raise GuidanceError("%s must be a number" % label)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise GuidanceError("%s must be a number" % label) from exc
    if not math.isfinite(number) or number < 0:
        raise GuidanceError("%s must be a finite non-negative number" % label)
    return number


def _nonnegative_int(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GuidanceError("%s must be a non-negative integer" % label)
    return int(value)


def _iteration(value, label: str, *, allow_minus_one: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise GuidanceError("%s must be an integer" % label)
    if value < -1 or (value == -1 and not allow_minus_one):
        raise GuidanceError("%s has an invalid value: %r" % (label, value))
    return int(value)


def random_state_to_json(state) -> dict:
    """Encode ``random.getstate()`` without pickle."""
    if not isinstance(state, tuple) or len(state) != 3:
        raise GuidanceError("random state is not a 3-tuple")
    version, internal, gauss = state
    if version != RNG_STATE_VERSION:
        raise GuidanceError("unsupported random state version %r" % (version,))
    if not isinstance(internal, (tuple, list)) or \
            len(internal) != RNG_INTERNAL_WORDS:
        raise GuidanceError(
            "random state internal list must contain %d words" %
            RNG_INTERNAL_WORDS)
    words: List[int] = []
    for index, value in enumerate(internal):
        if isinstance(value, bool) or not isinstance(value, int) or \
                value < 0 or value > UINT32_MAX:
            raise GuidanceError(
                "random state word %d is invalid: %r" % (index, value))
        words.append(int(value))
    if gauss is not None:
        if isinstance(gauss, bool):
            raise GuidanceError("random state gauss value is invalid")
        try:
            gauss = float(gauss)
        except (TypeError, ValueError, OverflowError) as exc:
            raise GuidanceError("random state gauss value is invalid") from exc
        if not math.isfinite(gauss):
            raise GuidanceError("random state gauss value must be finite")
    return {
        "version": RNG_STATE_VERSION,
        "internal": words,
        "gauss": gauss,
    }


def random_state_from_json(payload) -> tuple:
    if not isinstance(payload, Mapping):
        raise GuidanceError("random state must be an object")
    version = payload.get("version")
    if version != RNG_STATE_VERSION:
        raise GuidanceError("unsupported random state version %r" % (version,))
    internal = payload.get("internal")
    if not isinstance(internal, list) or \
            len(internal) != RNG_INTERNAL_WORDS:
        raise GuidanceError(
            "random state internal list must contain %d words" %
            RNG_INTERNAL_WORDS)
    words: List[int] = []
    for index, value in enumerate(internal):
        if isinstance(value, bool) or not isinstance(value, int) or \
                value < 0 or value > UINT32_MAX:
            raise GuidanceError(
                "random state word %d is invalid: %r" % (index, value))
        words.append(int(value))
    gauss = payload.get("gauss")
    if gauss is not None:
        if isinstance(gauss, bool):
            raise GuidanceError("random state gauss value is invalid")
        try:
            gauss = float(gauss)
        except (TypeError, ValueError, OverflowError) as exc:
            raise GuidanceError("random state gauss value is invalid") from exc
        if not math.isfinite(gauss):
            raise GuidanceError("random state gauss value must be finite")
    return (RNG_STATE_VERSION, tuple(words), gauss)


def _validate_weights(value) -> Dict[str, Dict[str, int]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise GuidanceError("guidance weights must be an object")
    result: Dict[str, Dict[str, int]] = {}
    for root_key, row in value.items():
        if not isinstance(row, Mapping):
            raise GuidanceError("guidance row %r must be an object" % (root_key,))
        changed: Dict[str, int] = {}
        for parallel_key, weight in row.items():
            if isinstance(weight, bool) or not isinstance(weight, int) or \
                    weight < 0:
                raise GuidanceError(
                    "guidance weight %r/%r must be a non-negative integer" %
                    (root_key, parallel_key))
            changed[str(parallel_key)] = int(weight)
        result[str(root_key)] = changed
    return result


def _expected_meta(config) -> Tuple[str, List[str], int]:
    dfs_type = str(getattr(config, "dfs_type", ""))
    mounts = [str(path) for path in getattr(config, "mounts", [])]
    try:
        seed = int(getattr(config, "seed", 0))
    except (TypeError, ValueError) as exc:
        raise GuidanceError("configuration seed is invalid") from exc
    return dfs_type, mounts, seed


def validate_payload(payload, config, command_map) -> GuidanceState:
    if not isinstance(payload, Mapping):
        raise GuidanceError("guidance state must be a JSON object")
    if payload.get("version") != GUIDANCE_VERSION:
        raise GuidanceError(
            "unsupported guidance version: %r" % (payload.get("version"),))

    dfs_type, mounts, seed = _expected_meta(config)
    if payload.get("dfs_type") != dfs_type:
        raise GuidanceError(
            "guidance dfs_type %r does not match %r" %
            (payload.get("dfs_type"), dfs_type))
    stored_mounts = payload.get("mounts")
    if not isinstance(stored_mounts, list) or \
            [str(item) for item in stored_mounts] != mounts:
        raise GuidanceError(
            "guidance mounts do not match: %r != %r" %
            (stored_mounts, mounts))
    if payload.get("seed") != seed:
        raise GuidanceError(
            "guidance seed %r does not match %r" %
            (payload.get("seed"), seed))

    expected_fingerprint = command_fingerprint(command_map)
    fingerprint = payload.get("command_fingerprint")
    if fingerprint != expected_fingerprint:
        raise GuidanceError(
            "guidance command fingerprint does not match the current "
            "command table")

    iteration = _nonnegative_int(payload.get("iteration", 0), "iteration")
    max_period = _finite_nonnegative(payload.get("max_period", 0.0),
                                     "max_period")
    last_confirm = _finite_nonnegative(
        payload.get("last_confirm_period", max_period),
        "last_confirm_period")
    update_count = _nonnegative_int(
        payload.get("update_count", 0), "update_count")
    last_update = _iteration(
        payload.get("last_update_iteration", -1), "last_update_iteration",
        allow_minus_one=True)
    baseline_dirty = payload.get("baseline_dirty", False)
    if not isinstance(baseline_dirty, bool):
        raise GuidanceError("baseline_dirty must be a boolean")
    dirty_since = _iteration(
        payload.get("baseline_dirty_since_iteration", -1),
        "baseline_dirty_since_iteration", allow_minus_one=True)
    if not baseline_dirty and dirty_since != -1:
        raise GuidanceError(
            "baseline_dirty_since_iteration must be -1 when baseline is clean")

    weights = _validate_weights(payload.get("weights"))
    random_state = payload.get("random_state")
    diag: List[str] = []
    if random_state is not None:
        python_version = payload.get("python_version")
        current_version = "%d.%d" % sys.version_info[:2]
        if python_version is not None and str(python_version) != current_version:
            diag.append(
                "guidance random state python version %s != current %s; "
                "random stream will restart from the configured seed" %
                (python_version, current_version))
            random_state = None
        else:
            # Validate now so a corrupt RNG state fails before fuzzing.
            random_state_from_json(random_state)

    return GuidanceState(
        iteration=iteration,
        max_period=max_period,
        last_confirm_period=last_confirm,
        update_count=update_count,
        last_update_iteration=last_update,
        baseline_dirty=baseline_dirty,
        baseline_dirty_since_iteration=dirty_since,
        weights=weights,
        random_state=random_state,
        diag=diag,
    )


def load_guidance(path: str, config, command_map) -> GuidanceState:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError as exc:
        raise GuidanceError("guidance state not found: %s" % path) from exc
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise GuidanceError("cannot read guidance state %s: %s" %
                            (path, exc)) from exc
    return validate_payload(payload, config, command_map)


def _read_summary(run_dir: str) -> Optional[dict]:
    path = os.path.join(run_dir, "summary.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_last_consistency_row(run_dir: str) -> Optional[dict]:
    path = os.path.join(run_dir, "consistency.csv")
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    for row in reversed(rows):
        if row and row.get("iteration"):
            return row
    return None


def reconstruct_guidance(run_dir: str, config) -> GuidanceState:
    """Best-effort guidance for runs created before this module existed."""
    diag = ["guidance weights unavailable; dynamic weights reset to 1"]
    summary = _read_summary(run_dir)
    max_period = 0.0
    last_confirm = 0.0
    update_count = 0
    last_update = -1
    baseline_dirty = False
    iteration = 0

    if summary:
        try:
            max_period = _finite_nonnegative(
                summary.get("max_period", 0.0), "max_period")
            last_confirm = max_period
            update_count = _nonnegative_int(
                summary.get("update_count", 0), "update_count")
            last_update = _iteration(
                summary.get("last_update_iteration", -1),
                "last_update_iteration", allow_minus_one=True)
            baseline_dirty = bool(summary.get("baseline_dirty", False))
        except GuidanceError:
            diag.append("summary guidance values were invalid; using defaults")
            max_period = 0.0
            last_confirm = 0.0
            update_count = 0
            last_update = -1
            baseline_dirty = False

    row = _read_last_consistency_row(run_dir)
    if row:
        try:
            iteration = _nonnegative_int(
                int(str(row.get("iteration", "0"))), "iteration")
        except (TypeError, ValueError, GuidanceError):
            iteration = 0
        try:
            row_max = _finite_nonnegative(
                float(str(row.get("max_period", "0") or "0")), "max_period")
            if not summary:
                max_period = row_max
                last_confirm = row_max
        except (TypeError, ValueError, GuidanceError):
            pass
        try:
            if not summary:
                update_count = _nonnegative_int(
                    int(str(row.get("update_count", "0") or "0")),
                    "update_count")
        except (TypeError, ValueError, GuidanceError):
            pass
        if last_update < 0:
            # Scan all rows for the last round that updated guidance.
            try:
                with open(os.path.join(run_dir, "consistency.csv"),
                          "r", encoding="utf-8", newline="") as handle:
                    for candidate in csv.DictReader(handle):
                        if str(candidate.get("updated", "0")) == "1":
                            try:
                                candidate_iter = int(
                                    str(candidate.get("iteration", "0")))
                            except (TypeError, ValueError):
                                continue
                            last_update = max(last_update, candidate_iter)
            except (OSError, UnicodeDecodeError, csv.Error):
                pass

    if baseline_dirty and iteration > 0:
        dirty_since = iteration
    else:
        dirty_since = -1
    return GuidanceState(
        iteration=iteration,
        max_period=max_period,
        last_confirm_period=last_confirm,
        update_count=update_count,
        last_update_iteration=last_update,
        baseline_dirty=baseline_dirty,
        baseline_dirty_since_iteration=dirty_since,
        weights={},
        random_state=None,
        diag=diag,
    )


def default_guidance() -> GuidanceState:
    return GuidanceState()


def load_or_reconstruct_guidance(run_dir: str, config, command_map) -> GuidanceState:
    path = guidance_path(run_dir)
    if os.path.exists(path):
        return load_guidance(path, config, command_map)
    if getattr(config, "resume_feedback", False):
        return reconstruct_guidance(run_dir, config)
    return default_guidance()


def _atomic_write(path: str, payload: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False,
                      sort_keys=True)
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


def save_guidance(
    path: str,
    *,
    config,
    iteration: int,
    command_map,
    max_period: float,
    last_confirm_period: float,
    update_count: int,
    last_update_iteration: int,
    baseline_dirty: bool,
    baseline_dirty_since_iteration: int,
    random_state=None,
) -> None:
    dfs_type, mounts, seed = _expected_meta(config)
    iteration = _nonnegative_int(iteration, "iteration")
    max_period = _finite_nonnegative(max_period, "max_period")
    last_confirm_period = _finite_nonnegative(
        last_confirm_period, "last_confirm_period")
    update_count = _nonnegative_int(update_count, "update_count")
    last_update_iteration = _iteration(
        last_update_iteration, "last_update_iteration", allow_minus_one=True)
    if not isinstance(baseline_dirty, bool):
        raise GuidanceError("baseline_dirty must be a boolean")
    baseline_dirty_since_iteration = _iteration(
        baseline_dirty_since_iteration, "baseline_dirty_since_iteration",
        allow_minus_one=True)
    if not baseline_dirty and baseline_dirty_since_iteration != -1:
        raise GuidanceError(
            "baseline_dirty_since_iteration must be -1 when baseline is clean")

    payload = {
        "version": GUIDANCE_VERSION,
        "dfs_type": dfs_type,
        "mounts": mounts,
        "seed": seed,
        "command_fingerprint": command_fingerprint(command_map),
        "iteration": iteration,
        "max_period": max_period,
        "last_confirm_period": last_confirm_period,
        "update_count": update_count,
        "last_update_iteration": last_update_iteration,
        "baseline_dirty": baseline_dirty,
        "baseline_dirty_since_iteration": baseline_dirty_since_iteration,
        "weights": sparse_weights(command_map),
        "python_version": "%d.%d" % sys.version_info[:2],
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if random_state is not None:
        payload["random_state"] = random_state_to_json(random_state)
    _atomic_write(path, payload)
