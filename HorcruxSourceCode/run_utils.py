# -*- coding: utf-8 -*-
"""Driver-side helpers: logging, bug records, restore invocation, dry run."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time

from tree_state import TreeState


def now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class DriverLog:
    def __init__(self, run_dir: str):
        os.makedirs(run_dir, exist_ok=True)
        self.path = os.path.join(run_dir, "driver.log")
        self._lock = threading.Lock()

    def _write(self, level: str, message: str) -> None:
        line = "[%s] %s: %s" % (now_iso(), level, message)
        with self._lock:
            print(line, flush=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def info(self, message: str) -> None:
        self._write("INFO", message)

    def warning(self, message: str) -> None:
        self._write("WARNING", message)

    def error(self, message: str) -> None:
        self._write("ERROR", message)


def write_json(path: str, obj) -> None:
    if dataclasses.is_dataclass(obj):
        obj = dataclasses.asdict(obj)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, indent=2, ensure_ascii=False, sort_keys=True)


def snapshot_to_json(snapshot) -> dict:
    return {path: dataclasses.asdict(meta) for path, meta in snapshot.items()}


_PAIR_LABEL_RE = re.compile(r"^client\d+-client\d+:\s*")


def _diff_field_key(item) -> str:
    """Collapse one diff line to a stable path+field key.

    The value pair is intentionally ignored: the same path/field mismatch
    with a changing mtime/size/checksum value is still one bug for the
    paper's bug table.  The full diff text is kept in diff.txt.
    """
    text = str(item).strip()
    text = _PAIR_LABEL_RE.sub("", text)
    if text.startswith("file count:"):
        return "file count"
    if ": " not in text:
        return text
    path, rest = text.rsplit(": ", 1)
    if rest.startswith("missing from client"):
        field = "missing"
    else:
        field = rest.split(None, 1)[0] if rest else ""
    return "%s|%s" % (path, field)


def diff_signature(diffs) -> str:
    keys = sorted({_diff_field_key(item) for item in diffs})
    payload = "\n".join(keys)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_bug(run_dir: str, bug_id: str, iteration: int, cur_program,
               root_op, client_ops, diffs, snapshots, config) -> str:
    bug_dir = os.path.join(run_dir, "bugs", bug_id)
    os.makedirs(bug_dir, exist_ok=True)

    program = {
        "iteration": iteration,
        "timestamp": time.time(),
        "root_program": list(cur_program),
        "root_op": root_op.to_dict() if hasattr(root_op, "to_dict") else str(root_op),
        "clients": [],
    }
    for client_idx, op, params, ano in client_ops:
        program["clients"].append({
            "client": client_idx + 1,
            "op": op,
            "params": list(params),
            "ano": ano.value if hasattr(ano, "value") else str(ano),
        })
    write_json(os.path.join(bug_dir, "program.json"), program)

    with open(os.path.join(bug_dir, "diff.txt"), "w", encoding="utf-8") as handle:
        for item in diffs:
            handle.write(str(item) + "\n")

    if snapshots:
        for index, snap in enumerate(snapshots):
            write_json(os.path.join(bug_dir, "snapshot_client%d.json" % (index + 1)),
                       snapshot_to_json(snap))

    meta = {
        "bug_id": bug_id,
        "iteration": iteration,
        "dfs_type": config.dfs_type,
        "mounts": list(config.mounts),
        "seed": config.seed,
        "platform": platform.platform(),
        "python": sys.version,
        "cwd": os.getcwd(),
        "recorded_at": now_iso(),
    }
    write_json(os.path.join(bug_dir, "meta.json"), meta)
    return bug_id


def _terminate_process_group(proc: subprocess.Popen) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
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


def run_restore(config, run_dir: str) -> None:
    if not config.restore_cmd:
        raise RuntimeError("no --restore-cmd configured")
    env = os.environ.copy()
    env["HORCRUX_RUN_DIR"] = run_dir
    env["HORCRUX_MOUNTS"] = "\n".join(config.mounts)
    env["HORCRUX_DFS_TYPE"] = config.dfs_type
    env["HORCRUX_TOP_MARKER"] = config.top_marker
    if config.restore_conf:
        env["HORCRUX_RESTORE_CONF"] = config.restore_conf
    popen_kwargs = {
        "shell": True,
        "cwd": run_dir,
        "env": env,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(config.restore_cmd, **popen_kwargs)
    try:
        rc = proc.wait(timeout=config.restore_timeout_sec)
    except BaseException:
        _terminate_process_group(proc)
        raise
    if rc != 0:
        raise subprocess.CalledProcessError(rc, config.restore_cmd)


def print_dry_run(config) -> None:
    print("Horcrux configuration:")
    print(json.dumps(config.as_dict(), indent=2, ensure_ascii=False))
    print("\nMounts:")
    for mount in config.mounts:
        exists = os.path.isdir(mount)
        if not exists:
            print("  %s: MISSING or not a directory" % mount)
            continue
        try:
            st = os.stat(mount)
            tree = TreeState.from_mounts([mount])
            print("  %s: files=%d dirs=%d st_dev=%s" % (
                mount, len(tree.files), len(tree.dirs), st.st_dev))
        except OSError as exc:
            print("  %s: ERROR %s" % (mount, exc))
    print("\nOracle rules: %s" % config.dfs_type)
    print("Initial tree: %s (pre_process=%s)" % (
        config.initial_tree, config.initial_tree == "horcrux"))
    print("File sizes: %s" % config.filesize)
