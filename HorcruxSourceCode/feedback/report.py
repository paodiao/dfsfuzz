"""Small CSV/JSON writers shared by the feedback session."""

from __future__ import annotations

import csv
import json
import os
from typing import Iterable, List, Optional, Sequence


COVERAGE_HEADER = [
    "iteration", "cli_new", "cli_total", "srv_new", "srv_total",
    "cli_pcs", "srv_pcs",
]
DAG_HEADER = [
    "iteration", "dag_semantics", "events", "vertices", "hb_pairs", "cc_pairs",
    "pair_hashes", "pair_hashes_new", "pair_hashes_total", "sched_new",
    "sched_total",
]


def append_csv(path: str, header: Sequence[str], row: Sequence[object]) -> None:
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    with open(path, "a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if not exists:
            writer.writerow(header)
        writer.writerow(row)


def write_json(path: str, value: object) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, default=str)
        handle.write("\n")


def append_jsonl(path: str, value: object) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, sort_keys=True, default=str) + "\n")


def read_jsonl(path: str, diags: Optional[List[str]] = None) -> list:
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError, UnicodeDecodeError) as exc:
                    if diags is not None:
                        diags.append("malformed JSONL %s:%d: %s" %
                                     (path, lineno, exc))
                    continue
                if not isinstance(row, dict):
                    if diags is not None:
                        diags.append("non-object JSONL %s:%d" % (path, lineno))
                    continue
                rows.append(row)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError) as exc:
        if diags is not None:
            diags.append("read JSONL %s failed: %s" % (path, exc))
    return rows
