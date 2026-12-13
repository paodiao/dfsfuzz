"""Append-only feedback state used to resume cumulative statistics."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


STATE_FILENAME = "feedback_state.jsonl"
STATE_VERSION = 1
UINT32_MAX = 0xFFFFFFFF
UINT64_MAX = 0xFFFFFFFFFFFFFFFF


class StateError(RuntimeError):
    """Raised when a resume state file is missing, stale or malformed."""


@dataclass
class FeedbackState:
    next_round: int = 1
    executed: int = 0
    bugs: int = 0
    coverage_cli: set = field(default_factory=set)
    coverage_srv: set = field(default_factory=set)
    pair_hashes: set = field(default_factory=set)
    sched_bits: set = field(default_factory=set)
    dag_semantics: str = "monarch-back"
    dag_vertices_total: int = 0
    dag_hb_total: int = 0
    dag_cc_total: int = 0
    coverage_rows: list = field(default_factory=list)
    dag_rows: list = field(default_factory=list)


def state_path(root: str) -> str:
    return os.path.join(root, STATE_FILENAME)


def _append_record(path: str, record: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def ensure_meta(path: str, dfs_type: str, mounts: list[str]) -> None:
    """Create the journal header when the journal is new or empty."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return
    _append_record(path, {
        "type": "meta",
        "version": STATE_VERSION,
        "dfs_type": dfs_type,
        "mounts": list(mounts),
    })


def append_record(path: str, record: dict) -> None:
    _append_record(path, record)


def repair_trailing_partial(path: str) -> None:
    """Drop an incomplete/invalid last append before new journal records."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, "rb+") as handle:
            data = handle.read()
            if not data:
                return
            if data.endswith(b"\n"):
                line_start = data.rfind(b"\n", 0, len(data) - 1) + 1
                tail = data[line_start:-1]
                if not tail.strip():
                    return
                try:
                    json.loads(tail)
                except (TypeError, ValueError, UnicodeDecodeError):
                    handle.seek(line_start)
                    handle.truncate()
            else:
                line_start = data.rfind(b"\n") + 1
                tail = data[line_start:]
                if not tail.strip():
                    return
                try:
                    json.loads(tail)
                except (TypeError, ValueError, UnicodeDecodeError):
                    handle.seek(line_start)
                    handle.truncate()
                else:
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise StateError("cannot repair feedback state %s: %s" % (path, exc))


def _int_field(record: dict, name: str, lineno: int, *,
               default: int | None = None) -> int:
    value = record.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise StateError("invalid %s at line %d" % (name, lineno))
    return value


def _optional_int(record: dict, name: str, lineno: int) -> int | None:
    if name not in record:
        return None
    return _int_field(record, name, lineno)


def _uint_list(record: dict, name: str, lineno: int,
               max_value: int) -> list[int]:
    values = record.get(name, [])
    if not isinstance(values, list):
        raise StateError("invalid %s at line %d" % (name, lineno))
    result = []
    for value in values:
        if (isinstance(value, bool) or not isinstance(value, int) or
                value < 0 or value > max_value):
            raise StateError("invalid %s value at line %d" % (name, lineno))
        result.append(value)
    return result


def _uint32_list(record: dict, name: str, lineno: int) -> list[int]:
    return _uint_list(record, name, lineno, UINT32_MAX)


def _uint64_list(record: dict, name: str, lineno: int) -> list[int]:
    return _uint_list(record, name, lineno, UINT64_MAX)


def load_state(path: str, *, dfs_type: str,
               mounts: list[str]) -> FeedbackState:
    """Load a journal and rebuild the cumulative feedback state.

    An incomplete final JSON line is ignored because a crash can interrupt
    the last append.  Any malformed earlier line is treated as corrupt state.
    """
    if not os.path.isfile(path):
        raise StateError("feedback state not found: %s" % path)

    try:
        # A crash can cut a UTF-8 sequence in the final append.  Replacing the
        # bad bytes keeps that line malformed JSON instead of aborting the
        # whole resume with a UnicodeDecodeError.
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            raw_lines = handle.readlines()
    except OSError as exc:
        raise StateError("cannot read feedback state %s: %s" % (path, exc))

    lines = []
    for index, raw in enumerate(raw_lines):
        if not raw.strip():
            continue
        lines.append((index + 1, raw))
    if not lines:
        raise StateError("feedback state is empty: %s" % path)

    records = []
    for pos, (lineno, raw) in enumerate(lines):
        try:
            record = json.loads(raw)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            # The final line may be a partial append after a crash.
            if pos == len(lines) - 1:
                break
            raise StateError(
                "malformed feedback state at line %d: %s" % (lineno, exc))
        if not isinstance(record, dict):
            raise StateError(
                "feedback state record is not an object at line %d" % lineno)
        records.append((lineno, record))

    if not records:
        raise StateError("feedback state has no complete records: %s" % path)

    meta_lineno, meta = records[0]
    if meta.get("type") != "meta":
        raise StateError(
            "feedback state has no meta record at line %d" % meta_lineno)
    version = meta.get("version")
    if isinstance(version, bool) or version != STATE_VERSION:
        raise StateError(
            "unsupported feedback state version %r" % (version,))
    if meta.get("dfs_type") != dfs_type:
        raise StateError(
            "feedback state is for %r, not %r" %
            (meta.get("dfs_type"), dfs_type))
    stored_mounts = meta.get("mounts")
    if not isinstance(stored_mounts, list) or \
            [str(value) for value in stored_mounts] != list(mounts):
        raise StateError(
            "feedback state mounts do not match: %r != %r" %
            (stored_mounts, list(mounts)))

    state = FeedbackState()
    max_round = 0
    row_rounds = set()
    for lineno, record in records[1:]:
        kind = record.get("type")
        round_value = record.get("round")
        if (isinstance(round_value, int) and not isinstance(round_value, bool)
                and round_value > 0):
            # Any journal record proves the round was attempted; advancing
            # next_round from coverage/dag records avoids replaying a round
            # whose leading `round` append failed.
            max_round = max(max_round, round_value)
        if kind == "round":
            round_id = _int_field(record, "round", lineno)
            if round_id <= 0:
                raise StateError("invalid round at line %d" % lineno)
        elif kind == "progress":
            executed = _int_field(record, "executed", lineno)
            bugs = _int_field(record, "bugs", lineno)
            if executed < 0 or bugs < 0:
                raise StateError("negative progress at line %d" % lineno)
            state.executed = executed
            state.bugs = bugs
        elif kind == "coverage":
            round_id = _int_field(record, "round", lineno)
            if round_id <= 0:
                raise StateError("invalid coverage round at line %d" % lineno)
            if ("coverage", round_id) in row_rounds:
                raise StateError(
                    "duplicate coverage record for round %d at line %d" %
                    (round_id, lineno))
            row_rounds.add(("coverage", round_id))
            cli_new = _uint64_list(record, "cli", lineno)
            srv_new = _uint64_list(record, "srv", lineno)
            cli_count = len(set(cli_new) - state.coverage_cli)
            srv_count = len(set(srv_new) - state.coverage_srv)
            state.coverage_cli.update(cli_new)
            state.coverage_srv.update(srv_new)
            cli_pcs = _optional_int(record, "cli_pcs", lineno)
            srv_pcs = _optional_int(record, "srv_pcs", lineno)
            if cli_pcs is not None and srv_pcs is not None:
                if cli_pcs < 0 or srv_pcs < 0:
                    raise StateError(
                        "negative coverage sample count at line %d" % lineno)
                state.coverage_rows.append([
                    round_id, cli_count, len(state.coverage_cli),
                    srv_count, len(state.coverage_srv), cli_pcs, srv_pcs,
                ])
        elif kind == "dag":
            round_id = _optional_int(record, "round", lineno)
            if round_id is not None and round_id > 0:
                if ("dag", round_id) in row_rounds:
                    raise StateError(
                        "duplicate dag record for round %d at line %d" %
                        (round_id, lineno))
                row_rounds.add(("dag", round_id))
            hashes = _uint32_list(record, "pair_hashes", lineno)
            new_count = len(set(hashes) - state.pair_hashes)
            full_hashes = sorted(state.pair_hashes | set(hashes))
            state.pair_hashes.update(hashes)
            sched_bit = record.get("sched_bit")
            sched_new = 0
            if sched_bit is not None:
                if (isinstance(sched_bit, bool) or
                        not isinstance(sched_bit, int) or
                        sched_bit < 0 or sched_bit > UINT32_MAX):
                    raise StateError(
                        "invalid sched_bit at line %d" % lineno)
                if sched_bit:
                    sched_new = 1 if sched_bit not in state.sched_bits else 0
                    state.sched_bits.add(sched_bit)
            vertices = _int_field(record, "vertices", lineno, default=0)
            hb = _int_field(record, "hb", lineno, default=0)
            cc = _int_field(record, "cc", lineno, default=0)
            if vertices < 0 or hb < 0 or cc < 0:
                raise StateError("negative DAG counts at line %d" % lineno)
            state.dag_vertices_total += vertices
            state.dag_hb_total += hb
            state.dag_cc_total += cc
            semantics = record.get("semantics")
            if semantics is not None:
                state.dag_semantics = str(semantics)
            events = _optional_int(record, "events", lineno)
            if (round_id is not None and round_id > 0 and
                    events is not None):
                if events < 0:
                    raise StateError(
                        "negative DAG event count at line %d" % lineno)
                state.dag_rows.append([
                    round_id,
                    str(semantics or "monarch-back"),
                    events,
                    vertices,
                    hb,
                    cc,
                    ",".join(str(value) for value in full_hashes),
                    new_count,
                    len(full_hashes),
                    sched_new,
                    len(state.sched_bits),
                ])
        else:
            raise StateError(
                "unknown feedback state record %r at line %d" %
                (kind, lineno))

    state.next_round = max_round + 1 if max_round else 1
    return state
