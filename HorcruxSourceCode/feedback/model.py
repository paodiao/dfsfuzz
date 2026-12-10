"""Round/record/fsMd data model shared by the feedback collector."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


SCHEMA_VERSION = 1


@dataclass(frozen=True)
class OpRecord:
    schema_version: int
    op_id: int
    round_id: int
    client: int
    op: str
    start_ns: int
    end_ns: int
    calls: Tuple["CallRecord", ...] = ()


@dataclass(frozen=True)
class CallRecord:
    seq: int
    op_id: int
    client: int
    pid: int
    api_name: str
    call_name: str
    path: str
    path2: str
    fd: int
    flags: int
    start_ns: int
    end_ns: int
    ret: int
    fd_derived: bool = False


@dataclass(frozen=True)
class FsMdEntry:
    """The only fields the DAG helper consumes from a post-exec snapshot."""

    ino: int
    mode: int
    size: int


@dataclass
class CoverageSample:
    round_id: int
    client: int
    source: str
    pcs: Tuple[int, ...]
    truncated: bool = False


@dataclass
class TraceEvent:
    pid: int
    prog_idx: int
    func_id: int
    ts_ns: int
    entry_ts_ns: int
    ret: int
    ino: int
    entry_ino: int
    off: int
    size: int
    mode: int
    path: Optional[str] = None
    path2: Optional[str] = None
    xattr: Optional[str] = None
    truncated: int = 0
    nodeid: int = 0


@dataclass
class DAGVertexRecord:
    func_id: int
    call_name: str
    path: str
    old_path: str
    ret_bucket: int
    stime_ns: int
    etime_ns: int
    ino: int
    prog_idx: int
    is_dir: bool
    off: int
    size: int


@dataclass
class RoundContext:
    """Temporary state for one execution round."""

    round_id: int
    temp_dir: str
    exec_start_ns: int = 0
    exec_end_ns: int = 0
    calls: Dict[int, list] = field(default_factory=dict)
    coverage: list = field(default_factory=list)
    events: list = field(default_factory=list)
    diagnostics: list = field(default_factory=list)


def rounds_jsonable(value: Any) -> Any:
    """Best-effort conversion for diagnostic JSON payloads."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return {str(k): rounds_jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [rounds_jsonable(v) for v in value]
    return value
