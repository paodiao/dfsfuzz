"""Projection from Horcrux's raw consistency snapshots to the DAG fsMd view."""

from __future__ import annotations

import json
import os
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

from .model import FsMdEntry


def _is_nfs_silly(name: str) -> bool:
    try:
        from oracle_generic import is_nfs_silly_name
    except Exception:
        # Keep the collector usable even when imported from a different cwd.
        import re
        return bool(re.match(r"^\.nfs[0-9a-fA-F]{24}$", name))
    return bool(is_nfs_silly_name(name))


def _field(meta: object, name: str, default: int = 0) -> int:
    if isinstance(meta, Mapping):
        value = meta.get(name, default)
    else:
        value = getattr(meta, name, default)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def project_fs_md(
    snapshots: Iterable[Mapping[str, object]],
    dfs_type: str,
    *,
    skip_root: bool = True,
) -> Dict[str, Dict[str, FsMdEntry]]:
    """Build the raw DAG fsMd view.

    ``snapshots`` are the raw dicts returned by
    ``oracle_generic.check_round`` (one per client, paths relative to TOP).
    HMDFS conflict names are kept; NFS silly-rename residue is filtered.  The
    root entry ``"."`` is skipped because baseline fsMd does not contain it.
    """
    out: Dict[str, Dict[str, FsMdEntry]] = {}
    for client, snapshot in enumerate(snapshots):
        entries: Dict[str, FsMdEntry] = {}
        for path, meta in (snapshot or {}).items():
            if skip_root and path == ".":
                continue
            if dfs_type == "nfs" and _is_nfs_silly(os.path.basename(path)):
                continue
            entries[path] = FsMdEntry(
                ino=_field(meta, "ino"),
                mode=_field(meta, "mode"),
                size=_field(meta, "size"),
            )
        out[str(client)] = entries
    return out


def testdir_ino(
    snapshots: Iterable[Mapping[str, object]],
    mounts: Sequence[str],
) -> Tuple[int, List[str]]:
    """Return the NFS TOP root inode and diagnostics.

    Prefer snapshot 0's raw root.  If it is missing, use the first snapshot
    that has a root and record a diagnostic.  If no snapshot carries the
    root, stat every mount and report any inode mismatch.
    """
    diags: List[str] = []
    snap_list = list(snapshots or [])
    roots: List[Tuple[int, int]] = []
    for index, snapshot in enumerate(snap_list):
        meta = (snapshot or {}).get(".")
        if meta is None:
            continue
        ino = _field(meta, "ino")
        if ino:
            roots.append((index, ino))
    if roots:
        values = [ino for _index, ino in roots]
        if len(set(values)) > 1:
            diags.append("nfs testdir root inode mismatch: %s" % values)
        selected = next((ino for index, ino in roots if index == 0), None)
        if selected is not None:
            return selected, diags
        diags.append(
            "nfs snapshot 0 has no testdir root; using snapshot %d"
            % roots[0][0])
        return roots[0][1], diags

    stat_roots: List[int] = []
    for mount in mounts:
        try:
            stat_roots.append(int(os.stat(mount).st_ino))
        except OSError as exc:
            diags.append("nfs testdir stat(%s) failed: %s" % (mount, exc))
    if stat_roots:
        if len(set(stat_roots)) > 1:
            diags.append("nfs testdir root inode mismatch: %s" % stat_roots)
        return stat_roots[0], diags
    return 0, diags


def write_fs_md_json(path: str, fs_md: Mapping[str, Mapping[str, FsMdEntry]]) -> None:
    payload = {
        client: {
            p: {"ino": e.ino, "mode": e.mode, "size": e.size}
            for p, e in entries.items()
        }
        for client, entries in fs_md.items()
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True)
        handle.write("\n")
