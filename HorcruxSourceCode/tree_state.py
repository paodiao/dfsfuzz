# -*- coding: utf-8 -*-
"""In-memory file-tree state for the Horcrux port.

Two logical trees are used by the driver:

* ``SeedTree``    -- immutable snapshot of the tree at run start.
* ``RuntimeTree`` -- mutable tree used for path selection.

After a passing oracle round the runtime tree is rebuilt from the oracle's
file-system snapshot.  After an rsync restore it is replaced by a clone of
the seed tree.  This avoids running ``tree`` (or any full scan) between
rounds.

Paths stored here are relative to the mount root and use ``/`` separators.
Hidden entries are ignored, matching the original ``tree`` invocation which
did not pass ``-a``.
"""
from __future__ import annotations

import os
import stat
from typing import Dict, Iterable, List

from oracle_generic import is_nfs_silly_name


def _norm_rel(rel: str) -> str:
    rel = str(rel).replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.strip("/")
    if rel == ".":
        return ""
    return rel


def _visible(rel: str) -> bool:
    if not rel:
        return False
    return not any(part.startswith(".") for part in rel.split("/"))


class TreeState:
    def __init__(self) -> None:
        self.files = set()   # type: set
        self.dirs = set()    # type: set

    # ------------------------------------------------------------------
    # basic operations
    # ------------------------------------------------------------------
    def clear(self) -> None:
        self.files = set()
        self.dirs = set()

    def clone(self) -> "TreeState":
        other = TreeState()
        other.files = set(self.files)
        other.dirs = set(self.dirs)
        return other

    def replace_with(self, other: "TreeState") -> None:
        self.files = set(other.files)
        self.dirs = set(other.dirs)

    def add_dir(self, rel: str) -> None:
        rel = _norm_rel(rel)
        if not _visible(rel):
            return
        self.files.discard(rel)
        current = ""
        for part in rel.split("/"):
            current = part if not current else current + "/" + part
            if not _visible(current):
                return
            self.dirs.add(current)

    def add_file(self, rel: str) -> None:
        rel = _norm_rel(rel)
        if not _visible(rel):
            return
        # A directory wins over a file with the same path when building a
        # union from inconsistent snapshots; the fuzzer can still operate on
        # the directory.
        if rel in self.dirs:
            return
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if parent:
            self.add_dir(parent)
        self.files.add(rel)

    def add_abs_path(self, abs_path: str, mount: str) -> None:
        try:
            rel = os.path.relpath(abs_path, mount)
        except ValueError:
            return
        if rel == "." or rel.startswith(".."):
            return
        if os.path.isdir(abs_path) and not os.path.islink(abs_path):
            self.add_dir(rel)
        elif os.path.lexists(abs_path):
            self.add_file(rel)

    # ------------------------------------------------------------------
    # building from a real file system
    # ------------------------------------------------------------------
    def _walk_mount(self, path: str, rel: str) -> None:
        try:
            iterator = os.scandir(path)
        except OSError:
            return
        with iterator:
            for entry in iterator:
                if entry.name.startswith("."):
                    continue
                child_rel = entry.name if not rel else rel + "/" + entry.name
                try:
                    if entry.is_dir(follow_symlinks=False):
                        self.add_dir(child_rel)
                        self._walk_mount(entry.path, child_rel)
                    else:
                        self.add_file(child_rel)
                except OSError:
                    continue

    def rebuild_from_mounts(self, mounts: Iterable[str]) -> None:
        self.clear()
        for mount in mounts:
            self._walk_mount(mount, "")

    @classmethod
    def from_mounts(cls, mounts: Iterable[str]) -> "TreeState":
        tree = cls()
        tree.rebuild_from_mounts(mounts)
        return tree

    # ------------------------------------------------------------------
    # building from oracle snapshots
    # ------------------------------------------------------------------
    def _add_from_snapshot(self, snapshot: Dict[str, object], dfs_type: str) -> None:
        for path, meta in snapshot.items():
            rel = _norm_rel(path)
            if not _visible(rel):
                continue
            if dfs_type == "nfs" and is_nfs_silly_name(os.path.basename(rel)):
                continue
            mode = int(getattr(meta, "mode", 0))
            if stat.S_ISDIR(mode):
                self.add_dir(rel)
            else:
                self.add_file(rel)

    def rebuild_from_snapshot(self, snapshot: Dict[str, object], dfs_type: str) -> None:
        self.clear()
        self._add_from_snapshot(snapshot, dfs_type)

    def rebuild_from_union(self, snapshots: Iterable[Dict[str, object]],
                           dfs_type: str) -> None:
        self.clear()
        for snapshot in snapshots:
            if snapshot:
                self._add_from_snapshot(snapshot, dfs_type)

    # ------------------------------------------------------------------
    # serialization
    # ------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "files": sorted(self.files),
            "dirs": sorted(self.dirs),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TreeState":
        tree = cls()
        tree.files = set(data.get("files", []))
        tree.dirs = set(data.get("dirs", []))
        return tree

    # ------------------------------------------------------------------
    # tree -f -J compatible view (used only for the original father/child
    # traversal, which is intentionally preserved verbatim)
    # ------------------------------------------------------------------
    def to_tree_json(self, root_abs: str) -> List[dict]:
        root = {"type": "directory", "name": root_abs, "contents": []}
        nodes = {"": root}

        def ensure_dir(rel: str) -> dict:
            rel = _norm_rel(rel)
            if not rel:
                return root
            if rel in nodes:
                return nodes[rel]
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            parent_node = ensure_dir(parent)
            node = {
                "type": "directory",
                "name": os.path.join(root_abs, rel),
                "contents": [],
            }
            nodes[rel] = node
            parent_node["contents"].append(node)
            return node

        for rel in sorted(self.dirs, key=lambda value: (value.count("/"), value)):
            ensure_dir(rel)
        for rel in sorted(self.files):
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            parent_node = ensure_dir(parent)
            parent_node["contents"].append({
                "type": "file",
                "name": os.path.join(root_abs, rel),
            })

        for node in nodes.values():
            node["contents"].sort(key=lambda item: item["name"])
        return [root]
