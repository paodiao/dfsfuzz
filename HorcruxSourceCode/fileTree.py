# -*- coding: utf-8 -*-
"""File-tree view used by path selection.

The heavy lifting lives in ``TreeState``.  This class keeps the original
public API (``get_all_files``, ``get_all_dirs``, ``get_father``,
``get_child``, ``get_path``) and deliberately preserves the original
father/child traversal code, including its quirks, so that FATHER/SON
relations behave exactly as before.
"""
from __future__ import annotations

import os
import random

from tree_state import TreeState


class FileTree:
    def __init__(self, path, runtime_tree=None):
        self.path = path
        self.runtime_tree = runtime_tree if runtime_tree is not None else TreeState.from_mounts([path])
        self.tree_json = []
        self.cur_depth = 0
        self.cur_width = 0
        self._refresh_json()

    # The original get_all_files()/get_all_dirs() refreshed tree_json via
    # update_tree(); FATHER/SON then used the last refreshed snapshot.  Keep
    # that timing exactly.
    def update_tree(self):
        self._refresh_json()

    def _abs(self, rel):
        return os.path.normpath(os.path.join(self.path, rel)) if rel else self.path

    def get_all_files(self):
        self._refresh_json()
        return [self._abs(rel) for rel in sorted(self.runtime_tree.files)]

    def get_all_dirs(self):
        self._refresh_json()
        return [self._abs(rel) for rel in sorted(self.runtime_tree.dirs)]

    def get_cur_width(self):
        return 0

    def get_cur_depth(self):
        return 0

    def get_path(self):
        return self.path

    def _refresh_json(self):
        self.tree_json = self.runtime_tree.to_tree_json(self.path)

    def get_father(self, name):
        cur_dir_json = self.tree_json[0]
        father = []
        cur_father = [self.path]
        self.traverse_father(name, cur_dir_json, cur_father, father)
        if len(father) == 0:
            return os.path.dirname(name)
        return father[0]

    def traverse_father(self, name, cur_dir_json, cur_father, father):
        for item in cur_dir_json["contents"]:
            if len(father) != 0:
                break
            if "type" in item:
                if item["name"] == name or item["name"] + "/" == name:
                    father.append(cur_father[0])
                elif item["type"] == "directory":
                    cur_father.clear()
                    cur_father.append(item["name"])
                    self.traverse_father(name, item, cur_father, father)

    def traverse_child(self, name, cur_dir_json, child):
        for item in cur_dir_json["contents"]:
            if len(child) != 0:
                break
            if "type" in item:
                if item["name"] == name or item["name"] + "/" == name:
                    if item["type"] == "directory":
                        children = item["contents"]
                        if len(children) == 0:
                            child.append(name)
                        else:
                            child.append(random.choice(children)["name"])
                elif item["type"] == "directory":
                    self.traverse_child(name, item, child)

    def get_child(self, name):
        cur_dir_json = self.tree_json[0]
        child = []
        self.traverse_child(name, cur_dir_json, child)
        if len(child) == 0:
            return [name]
        return child
