"""Optional branch-coverage / event-level DAG collection for Horcrux.

The package is deliberately side-channel only: it never feeds the command map
and all failures are reported through diagnostics instead of aborting a run.
"""

from .model import CallRecord, CoverageSample, DAGVertexRecord, FsMdEntry, OpRecord, TraceEvent
from .session import FeedbackSession

__all__ = [
    "CallRecord",
    "CoverageSample",
    "DAGVertexRecord",
    "FsMdEntry",
    "OpRecord",
    "TraceEvent",
    "FeedbackSession",
]
