"""Round lifecycle for optional Horcrux feedback.

The session owns the raw snapshot projection and the consistency gate.  It is
inert unless explicitly enabled, and every external tool failure becomes a
diagnostic instead of aborting the fuzzer.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from config import (MIN_FEEDBACK_STATS_INTERVAL_SEC,
                    valid_feedback_stats_interval)
from .fs_md import project_fs_md, testdir_ino, write_fs_md_json
from .tracer import TraceDaemon
from .servercov import ServerCovDaemon
from .ucov import UcovClientPool, UcovServer
from .state import (StateError, append_record, ensure_meta, load_state,
                    repair_trailing_partial, state_path)
from .report import (
    COVERAGE_HEADER,
    DAG_HEADER,
    append_csv,
    append_jsonl,
    read_jsonl,
    write_json,
)


ENV_ROUND_DIR = "HORCRUX_FEEDBACK_ROUND_DIR"
ENV_ROUND_ID = "HORCRUX_FEEDBACK_ROUND_ID"
ENV_DFS = "HORCRUX_FEEDBACK_DFS"
ENV_ENABLED = "HORCRUX_FEEDBACK_ENABLED"

FEEDBACK_ARTIFACTS = (
    "coverage.csv",
    "dag.csv",
    "manager.log",
    "feedback_diags.jsonl",
    "collector_failures.jsonl",
)
FEEDBACK_ARTIFACT_DIRS = ("feedback", "feedback_tmp")


def _dir_has_entries(path: str) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is not None
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return True
    except OSError as exc:
        raise RuntimeError(
            "cannot inspect feedback path %s: %s" % (path, exc))


def check_feedback_root(root: str) -> None:
    """Reject a non-resume start over leftover feedback artifacts."""
    state = state_path(root)
    if os.path.exists(state):
        if not os.path.isfile(state):
            raise RuntimeError(
                "feedback state path is not a file: %s" % state)
        try:
            size = os.path.getsize(state)
        except OSError as exc:
            raise RuntimeError(
                "cannot inspect feedback state %s: %s" % (state, exc))
        if size == 0:
            raise RuntimeError(
                "empty feedback state at %s; use a new "
                "--run-dir/--feedback-dir" % state)
        raise RuntimeError(
            "feedback state already exists at %s; use "
            "--resume-feedback or a new --run-dir/--feedback-dir" % state)
    artifacts = []
    for name in FEEDBACK_ARTIFACTS:
        if os.path.isfile(os.path.join(root, name)):
            artifacts.append(name)
    for name in FEEDBACK_ARTIFACT_DIRS:
        if _dir_has_entries(os.path.join(root, name)):
            artifacts.append(name + "/")
    if artifacts:
        raise RuntimeError(
            "leftover feedback artifacts without feedback_state.jsonl in "
            "%s: %s; use a new --run-dir/--feedback-dir" %
            (root, ", ".join(artifacts)))


class FeedbackSession:
    def __init__(
        self,
        run_dir: str,
        dfs_type: str,
        mounts: Sequence[str],
        *,
        enabled: bool = False,
        feedback_keep: str = "raw",
        feedback_stats_interval_sec: float = 0.0,
        resume_feedback: bool = False,
        dag_bin: str = "",
        trace_bin: str = "",
        server_cov_bin: str = "",
        server_cov_socket: str = "",
        trace_bpf: str = "",
        glusterfs_fuse_so: str = "",
        glusterfs_trace_root: str = "",
        orangefs_fuse_bin: str = "",
        orangefs_ucov_so: str = "",
        orangefs_libfuse_so: str = "",
        orangefs_trace_root: str = "",
        trace_drain_ms: int = 100,
        skip_root: bool = False,
        warn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.run_dir = run_dir
        self.dfs_type = dfs_type
        self.mounts = list(mounts)
        self.enabled = bool(enabled)
        if feedback_keep not in ("raw", "summary"):
            raise ValueError(
                "feedback_keep must be 'raw' or 'summary': %r"
                % (feedback_keep,))
        self.feedback_keep = feedback_keep
        try:
            self.feedback_stats_interval_sec = float(
                feedback_stats_interval_sec or 0.0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "feedback_stats_interval_sec must be 0 or a finite value "
                ">= %.1f: %r"
                % (MIN_FEEDBACK_STATS_INTERVAL_SEC,
                   feedback_stats_interval_sec)) from exc
        if not valid_feedback_stats_interval(
                self.feedback_stats_interval_sec):
            raise ValueError(
                "feedback_stats_interval_sec must be 0 or a finite value "
                ">= %.1f: %r"
                % (MIN_FEEDBACK_STATS_INTERVAL_SEC,
                   feedback_stats_interval_sec))
        self.warn = warn
        self.dag_bin = dag_bin
        self.trace_bin = trace_bin
        self.server_cov_bin = server_cov_bin
        self.server_cov_socket = server_cov_socket
        self.trace_bpf = trace_bpf
        self.glusterfs_fuse_so = glusterfs_fuse_so
        self.glusterfs_trace_root = glusterfs_trace_root
        self.orangefs_fuse_bin = orangefs_fuse_bin
        self.orangefs_ucov_so = orangefs_ucov_so
        self.orangefs_libfuse_so = orangefs_libfuse_so
        self.orangefs_trace_root = orangefs_trace_root
        self.trace_drain_ms = int(trace_drain_ms or 0)
        self.trace = TraceDaemon(
            trace_bin, dfs_type,
            fuse_so=glusterfs_fuse_so,
            bpf_path=trace_bpf,
            trace_root=glusterfs_trace_root,
            orangefs_fuse_bin=orangefs_fuse_bin,
            orangefs_ucov_so=orangefs_ucov_so,
            orangefs_libfuse_so=orangefs_libfuse_so,
            orangefs_trace_root=orangefs_trace_root,
        )
        self.root = os.path.join(run_dir, "feedback")
        self.tmp_root = os.path.join(run_dir, "feedback_tmp")
        self.server_cov = ServerCovDaemon(server_cov_bin, server_cov_socket)
        uses_ucov = enabled and dfs_type in ("glusterfs", "orangefs")
        self.ucov_server = UcovServer() if uses_ucov else None
        self.ucov_clients = UcovClientPool() if uses_ucov else None
        self.skip_root = bool(skip_root)
        self.manager_log_path = os.path.join(run_dir, "manager.log")
        self._stats_lock = threading.Lock()
        self._stats_stop = threading.Event()
        self._stats_thread: Optional[threading.Thread] = None
        self._stats_error = ""
        self._stats_closed = False
        self.iterations = 0
        self.bugs = 0
        self.coverage_seen: set = set()
        self.server_seen: set = set()
        self.pair_seen: set = set()
        self.sched_seen: set = set()
        self.dag_semantics = "monarch-back"
        self.dag_vertices_total = 0
        self.dag_hb_total = 0
        self.dag_cc_total = 0
        self.round_dir: Optional[str] = None
        self.round_id = 0
        self.exec_ended = False
        self.trace_ready = True
        self.server_cov_ready = True
        self.trace_ready_failures = 0
        self.server_cov_ready_failures = 0
        self._collector_failure_recorded = False
        self.diags: List[str] = []
        self._stats_warnings: List[str] = []
        self.resume_feedback = bool(resume_feedback)
        self.state_path = state_path(run_dir)
        self.next_round = 1
        self.resume_executed = 0
        self.resume_bugs = 0
        self._state_warned = False
        if self.resume_feedback:
            if not self.enabled:
                raise ValueError(
                    "resume_feedback requires enabled feedback")
            repair_trailing_partial(self.state_path)
            state = load_state(
                self.state_path, dfs_type=self.dfs_type, mounts=self.mounts)
            self.coverage_seen = state.coverage_cli
            self.server_seen = state.coverage_srv
            self.pair_seen = state.pair_hashes
            self.sched_seen = state.sched_bits
            self.dag_semantics = state.dag_semantics
            self.dag_vertices_total = state.dag_vertices_total
            self.dag_hb_total = state.dag_hb_total
            self.dag_cc_total = state.dag_cc_total
            self.iterations = state.executed
            self.bugs = state.bugs
            self.next_round = state.next_round
            self.resume_executed = state.executed
            self.resume_bugs = state.bugs
            written = self._replay_state_csv(
                "coverage.csv", COVERAGE_HEADER, state.coverage_rows)
            if written:
                self.diags.append(
                    "resume CSV replay: wrote %d row(s) to coverage.csv"
                    % written)
            written = self._replay_state_csv(
                "dag.csv", DAG_HEADER, state.dag_rows)
            if written:
                self.diags.append(
                    "resume CSV replay: wrote %d row(s) to dag.csv" % written)
        elif self.enabled:
            check_feedback_root(self.run_dir)
        if self.enabled:
            os.makedirs(self.root, exist_ok=True)
            os.makedirs(self.tmp_root, exist_ok=True)
            try:
                if self.ucov_server is not None and not self.ucov_server.start():
                    raise RuntimeError(
                        "%s ucov server pool unavailable: %s; run "
                        "native/ucov/bootstrap.py before starting servers" %
                        (self.dfs_type, "; ".join(self.ucov_server.diag)))
                if self.ucov_clients is not None and not self.ucov_clients.start():
                    raise RuntimeError(
                        "%s ucov client pool unavailable: %s; run "
                        "native/ucov/bootstrap.py before starting clients" %
                        (self.dfs_type, "; ".join(self.ucov_clients.diag)))
            except Exception:
                if self.ucov_server is not None:
                    self.ucov_server.close()
                if self.ucov_clients is not None:
                    self.ucov_clients.close()
                raise
            if self.dfs_type == "nfs":
                try:
                    if not self.server_cov.ensure_started():
                        self.diags.append(
                            "server coverage collector initialization "
                            "failed")
                except Exception as exc:
                    self._diag_exc("server cov initialization", exc)
            self._start_stats_thread()

    # ------------------------------------------------------------------
    # stats / manager.log
    # ------------------------------------------------------------------
    def _append_state(self, record: Dict[str, object]) -> bool:
        if not self.enabled:
            return True
        try:
            ensure_meta(self.state_path, self.dfs_type, self.mounts)
            append_record(self.state_path, record)
            return True
        except Exception as exc:
            try:
                repair_trailing_partial(self.state_path)
            except Exception as repair_exc:
                self._diag_exc("feedback state repair", repair_exc)
            self._diag_exc("feedback state append", exc)
            if not self._state_warned:
                self._state_warned = True
                if self.warn:
                    self.warn("feedback state append failed: %s" % exc)
            return False

    def _scan_csv(self, path: str, header: Sequence[str]):
        iterations = set()
        malformed = []
        try:
            with open(path, "r", encoding="utf-8", newline="") as handle:
                reader = csv.reader(handle)
                first = next(reader, None)
                if first is None:
                    return iterations, malformed
                if list(first) != list(header):
                    raise StateError(
                        "feedback CSV header does not match %s" % path)
                for lineno, row in enumerate(reader, 2):
                    if not row:
                        continue
                    try:
                        iteration = int(row[0])
                    except (TypeError, ValueError) as exc:
                        raise StateError(
                            "invalid iteration in %s:%d: %r" %
                            (path, lineno, row[0])) from exc
                    if len(row) != len(header):
                        malformed.append((iteration, lineno))
                        continue
                    iterations.add(iteration)
        except FileNotFoundError:
            return iterations, malformed
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise StateError(
                "cannot read feedback CSV %s: %s" % (path, exc))
        return iterations, malformed

    def _replay_state_csv(self, name: str, header: Sequence[str],
                          rows: Sequence[Sequence[object]]) -> int:
        """Append or repair CSV rows that the journal committed before a crash."""
        if not rows:
            return 0
        path = os.path.join(self.run_dir, name)
        existing, malformed = self._scan_csv(path, header)
        by_round: Dict[int, List[object]] = {}
        for row in rows:
            by_round[int(row[0])] = list(row)
        newest = max(by_round)
        ahead = sorted(iteration for iteration in existing
                       if iteration > newest)
        if ahead:
            raise StateError(
                "%s has iterations newer than feedback state: %s" %
                (name, ", ".join(str(value) for value in ahead[:5])))
        orphaned = sorted(iteration for iteration, _ in malformed
                          if iteration not in by_round)
        if orphaned:
            raise StateError(
                "%s has malformed rows for iterations %s without a "
                "feedback state row" % (
                    name, ", ".join(str(value) for value in orphaned[:5])))
        pending = {iteration: row for iteration, row in by_round.items()
                   if iteration not in existing}
        if not pending and not malformed:
            return 0
        highest = max(existing) if existing else 0
        ordered = sorted(pending)
        if not malformed and all(iteration > highest
                                 for iteration in ordered):
            try:
                for iteration in ordered:
                    append_csv(path, header, pending[iteration])
            except Exception as exc:
                raise StateError(
                    "cannot replay feedback CSV %s: %s" % (path, exc))
            return len(ordered)
        self._rewrite_csv_with_missing(path, header, pending)
        return len(pending)

    def _rewrite_csv_with_missing(self, path: str, header: Sequence[str],
                                  missing: Mapping[int, Sequence[object]]) -> None:
        """Rewrite a CSV when journal rows fall before its current tail."""
        rows: Dict[int, List[str]] = {}
        try:
            with open(path, "r", encoding="utf-8", newline="") as handle:
                reader = csv.reader(handle)
                first = next(reader, None)
                if first is not None and list(first) != list(header):
                    raise StateError(
                        "feedback CSV header does not match %s" % path)
                for raw in reader:
                    if not raw:
                        continue
                    try:
                        iteration = int(raw[0])
                    except (TypeError, ValueError) as exc:
                        raise StateError(
                            "invalid iteration in %s: %r" %
                            (path, raw[0])) from exc
                    if len(raw) != len(header):
                        if iteration in missing:
                            continue
                        raise StateError(
                            "malformed CSV row for iteration %d in %s" %
                            (iteration, path))
                    if iteration in rows:
                        raise StateError(
                            "duplicate iteration %d in %s" % (iteration, path))
                    rows[iteration] = list(raw)
        except FileNotFoundError:
            rows = {}
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise StateError(
                "cannot read feedback CSV %s: %s" % (path, exc))
        rows.update({iteration: list(row)
                     for iteration, row in missing.items()})
        tmp_path = path + ".replay.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(header)
                for iteration in sorted(rows):
                    writer.writerow(rows[iteration])
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except Exception as exc:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise StateError(
                "cannot repair feedback CSV %s: %s" % (path, exc))

    def _reconcile_state_csv(self) -> None:
        """Best-effort close-time repair of CSVs from the journal."""
        if (not self.enabled or self.round_id <= 0 or
                not os.path.isfile(self.state_path)):
            return
        try:
            state = load_state(
                self.state_path, dfs_type=self.dfs_type, mounts=self.mounts)
        except Exception as exc:
            self._diag_exc("close state reload", exc)
            self._notify_warning(
                "feedback CSV reconcile skipped: cannot reload state: %s"
                % exc)
            return
        for name, header, rows in (
                ("coverage.csv", COVERAGE_HEADER, state.coverage_rows),
                ("dag.csv", DAG_HEADER, state.dag_rows)):
            try:
                written = self._replay_state_csv(name, header, rows)
            except Exception as exc:
                self._diag_exc("close CSV reconcile %s" % name, exc)
                self._notify_warning(
                    "feedback CSV reconcile failed for %s: %s" % (name, exc))
                continue
            if written:
                self.diags.append(
                    "close CSV reconcile: wrote %d row(s) to %s"
                    % (written, name))

    def set_progress(self, iterations: int, bugs: int) -> None:
        with self._stats_lock:
            changed = (self.iterations != int(iterations) or
                       self.bugs != int(bugs))
            self.iterations = int(iterations)
            self.bugs = int(bugs)
        if changed:
            self._append_state({
                "type": "progress",
                "round": self.round_id,
                "executed": self.iterations,
                "bugs": self.bugs,
            })

    def stats_snapshot(self) -> Dict[str, int]:
        with self._stats_lock:
            return {
                "executed": self.iterations,
                "cliCover": len(self.coverage_seen),
                "srvCover": len(self.server_seen),
                "dagPairs": len(self.pair_seen),
                "dagSched": len(self.sched_seen),
                "dagVertices": self.dag_vertices_total,
                "dagHB": self.dag_hb_total,
                "dagCC": self.dag_cc_total,
                "bugs": self.bugs,
            }

    def _manager_log_line(self) -> str:
        stats = self.stats_snapshot()
        return (
            "%s executed %d, cliCover %d, srvCover %d, "
            "dagPairs %d, dagSched %d, dagVertices %d, "
            "dagHB %d, dagCC %d, bugs %d"
            % (
                time.strftime("%Y/%m/%d %H:%M:%S"),
                stats["executed"],
                stats["cliCover"],
                stats["srvCover"],
                stats["dagPairs"],
                stats["dagSched"],
                stats["dagVertices"],
                stats["dagHB"],
                stats["dagCC"],
                stats["bugs"],
            )
        )

    def _notify_warning(self, message: str) -> None:
        callback = self.warn
        if callback is not None:
            try:
                callback(message)
                return
            except Exception:
                pass
        try:
            print("feedback warning: %s" % message,
                  file=sys.stderr, flush=True)
        except Exception:
            pass

    def _record_stats_error(self, message: str) -> None:
        if not self._stats_error:
            self._stats_error = message
        self._stats_warnings.append(message)
        self._notify_warning(message)

    def _write_manager_line(self) -> bool:
        if not self.enabled or self.feedback_stats_interval_sec <= 0:
            return True
        try:
            with open(self.manager_log_path, "a", encoding="utf-8") as handle:
                handle.write(self._manager_log_line() + "\n")
                handle.flush()
            return True
        except Exception as exc:
            self._record_stats_error(
                "manager.log write failed: %s" % exc)
            return False

    def _stats_loop(self) -> None:
        try:
            interval = self.feedback_stats_interval_sec
            if interval == 0:
                return
            if not valid_feedback_stats_interval(interval):
                self._record_stats_error("manager.log interval is invalid")
                return
            if not self._write_manager_line():
                return
            while not self._stats_stop.wait(interval):
                if not self._write_manager_line():
                    return
        except Exception as exc:
            self._record_stats_error(
                "manager.log thread failed: %s" % exc)

    def _start_stats_thread(self) -> None:
        if not self.enabled or self.feedback_stats_interval_sec <= 0:
            return
        try:
            self._stats_thread = threading.Thread(
                target=self._stats_loop,
                name="feedback-manager-log",
                daemon=True,
            )
            self._stats_thread.start()
        except Exception as exc:
            self._record_stats_error(
                "manager.log thread start failed: %s" % exc)
            self._stats_thread = None

    def _stop_stats_thread(self) -> None:
        if self._stats_closed:
            return
        self._stats_closed = True
        self._stats_stop.set()
        thread = self._stats_thread
        if thread is not None:
            try:
                thread.join(timeout=5.0)
            except Exception as exc:
                self._record_stats_error(
                    "manager.log thread join failed: %s" % exc)
            if thread.is_alive() and not self._stats_error:
                self._record_stats_error(
                    "manager.log thread did not stop")
        self._stats_thread = None
        if not self._stats_error:
            self._write_manager_line()

    # ------------------------------------------------------------------
    # round lifecycle
    # ------------------------------------------------------------------
    def begin_round(self, round_id: int) -> Optional[str]:
        with self._stats_lock:
            self.round_id = round_id
        self.exec_ended = False
        self.round_dir = None
        self.trace_ready = True
        self.server_cov_ready = True
        self._collector_failure_recorded = False
        if not self.enabled:
            return None
        round_dir = os.path.join(self.tmp_root, "round-%06d" % round_id)
        try:
            if os.path.isdir(round_dir):
                shutil.rmtree(round_dir)
            os.makedirs(round_dir, exist_ok=False)
        except Exception as exc:
            self._diag_exc("begin_round mkdir %s" % round_dir, exc)
            self._clear_env()
            return None
        self.round_dir = round_dir
        if self.dfs_type in ("glusterfs", "orangefs"):
            for label, pool in (("ucov clients reset", self.ucov_clients),
                                ("ucov server reset", self.ucov_server)):
                if pool is not None:
                    try:
                        pool.reset()
                    except Exception as exc:
                        self._diag_exc("begin_round " + label, exc)
        try:
            self.trace_ready = bool(self.trace.start(self.round_dir))
        except Exception as exc:
            self._diag_exc("begin_round trace start", exc)
            self.trace_ready = False
        if not self.trace_ready:
            self.trace_ready_failures += 1
            self.diags.append("trace collector unavailable this round")
        if self.dfs_type == "nfs":
            try:
                self.server_cov_ready = bool(
                    self.server_cov.start(self.round_dir))
            except Exception as exc:
                self._diag_exc("begin_round server cov start", exc)
                self.server_cov_ready = False
            if not self.server_cov_ready:
                self.server_cov_ready_failures += 1
                self.diags.append(
                    "server coverage collector unavailable this round")
        try:
            os.environ[ENV_ENABLED] = "1"
            os.environ[ENV_ROUND_DIR] = self.round_dir
            os.environ[ENV_ROUND_ID] = str(round_id)
            os.environ[ENV_DFS] = self.dfs_type
        except Exception as exc:
            self._diag_exc("begin_round environment", exc)
            try:
                self.discard_round("begin_round environment setup failed")
            except Exception as cleanup_exc:
                self._diag_exc("begin_round environment cleanup", cleanup_exc)
                self.round_dir = None
                self._clear_env()
            return None
        self._append_state({"type": "round", "round": round_id})
        return self.round_dir

    def end_exec(self, collect: bool = True) -> None:
        """Close the execution-side collection window before the oracle."""
        if not self.enabled or not self.round_dir or self.exec_ended:
            return
        try:
            has_collector = (
                bool(self.trace.binary) or
                bool(getattr(self.server_cov, "configured", False)) or
                bool(self.server_cov.binary) or
                bool(getattr(self.server_cov, "socket_path", "")) or
                self.ucov_server is not None)
            if collect and self.trace_drain_ms > 0 and has_collector:
                time.sleep(self.trace_drain_ms / 1000.0)
        except Exception as exc:
            self._diag_exc("end_exec drain", exc)
        for label, daemon, attr, counter in (
                ("trace", self.trace, "trace_ready",
                 "trace_ready_failures"),
                ("server cov", self.server_cov, "server_cov_ready",
                 "server_cov_ready_failures")):
            if label == "server cov" and self.dfs_type != "nfs":
                continue
            try:
                message = daemon.check_alive()
            except Exception as exc:
                message = "%s liveness check failed: %s" % (label, exc)
            if message:
                if getattr(self, attr):
                    setattr(self, attr, False)
                    setattr(self, counter, getattr(self, counter) + 1)
                self.diags.append(message)
        try:
            self.trace.stop()
        except Exception as exc:
            self._diag_exc("end_exec trace stop", exc)
        if self.dfs_type == "nfs":
            try:
                if collect and self.server_cov_ready:
                    ok = self.server_cov.end_round(
                        self.round_dir, self.round_id, collect=True)
                    if not ok:
                        if self.server_cov_ready:
                            self.server_cov_ready = False
                            self.server_cov_ready_failures += 1
                        self.diags.append(
                            "server coverage collection failed this round")
                        self._record_collector_failure()
                else:
                    self.server_cov.end_round(
                        self.round_dir, self.round_id, collect=False)
            except Exception as exc:
                if collect and self.server_cov_ready:
                    self.server_cov_ready = False
                    self.server_cov_ready_failures += 1
                    self._record_collector_failure()
                self._diag_exc("end_exec server cov", exc)
        if self.ucov_server is not None:
            if collect:
                try:
                    self.ucov_server.collect(self.round_dir, self.round_id)
                except Exception as exc:
                    self._diag_exc("end_exec ucov collect", exc)
            try:
                self.ucov_server.reset()
            except Exception as exc:
                self._diag_exc("end_exec ucov server reset", exc)
        if self.ucov_clients is not None:
            try:
                self.ucov_clients.reset()
            except Exception as exc:
                self._diag_exc("end_exec ucov client reset", exc)
        for component in (self.trace, self.server_cov,
                          self.ucov_server, self.ucov_clients):
            self._take_component_diags(component)
        self.exec_ended = True

    def discard_round(self, reason: str = "") -> None:
        if not self.enabled or not self.round_dir:
            return
        try:
            if reason:
                self.diags.append(
                    "round %d discarded: %s" % (self.round_id, reason))
            if not self.exec_ended:
                try:
                    self.end_exec(collect=False)
                except Exception as exc:
                    self._diag_exc("discard_round end_exec", exc)
            if not self.trace_ready or (
                    self.dfs_type == "nfs" and not self.server_cov_ready):
                self._record_collector_failure()
            try:
                self.trace.stop()
            except Exception as exc:
                self._diag_exc("discard_round trace stop", exc)
            for label, reset in (
                    ("ucov clients reset", self.ucov_clients),
                    ("ucov server reset", self.ucov_server)):
                if reset is not None:
                    try:
                        reset.reset()
                    except Exception as exc:
                        self._diag_exc("discard_round " + label, exc)
            try:
                shutil.rmtree(self.round_dir)
            except Exception as exc:
                self._diag_exc("discard_round rmtree %s" % self.round_dir, exc)
        finally:
            self.round_dir = None
            self._clear_env()

    def finish_round(
        self,
        passed: bool,
        snapshots: Iterable[Mapping[str, object]],
        *,
        exec_start: float = 0.0,
        exec_end: float = 0.0,
        reason: str = "",
    ) -> None:
        if not self.enabled:
            return
        if not passed:
            self.discard_round(reason or "inconsistent")
            return
        if not self.round_dir:
            return
        if not self.exec_ended:
            # A passing round must have closed its collection window before
            # the oracle.  Do not collect/commit after the fact (that would
            # include oracle traffic); drop the round instead.
            self.discard_round("end_exec missing")
            return
        if not self.trace_ready or (
                self.dfs_type == "nfs" and not self.server_cov_ready):
            self.diags.append(
                "feedback round discarded: collector not ready")
            self._record_collector_failure()
            self.discard_round("collector not ready")
            return
        final_dir = os.path.join(self.root, "round-%06d" % self.round_id)
        try:
            if os.path.isdir(final_dir):
                shutil.rmtree(final_dir)
            try:
                os.replace(self.round_dir, final_dir)
            except OSError:
                os.makedirs(final_dir, exist_ok=True)
                shutil.copytree(self.round_dir, final_dir, dirs_exist_ok=True)
                shutil.rmtree(self.round_dir, ignore_errors=True)
        except Exception as exc:
            self._diag_exc(
                "finish_round move %s failed (temp round preserved at %s)"
                % (final_dir, self.round_dir), exc)
            try:
                os.makedirs(final_dir, exist_ok=True)
                self._write_dag_diag(final_dir)
            except Exception as diag_exc:
                self._diag_exc("finish_round move diag", diag_exc)
            self.round_dir = None
            self._clear_env()
            return
        self.round_dir = None

        raw_ok = False
        try:
            raw_ok = self._finish_raw(final_dir, snapshots)
        except Exception as exc:
            self._diag_exc("finish_round raw", exc)
        coverage_ok = False
        try:
            coverage_ok = self._finish_coverage(final_dir)
        except Exception as exc:
            self._diag_exc("finish_round coverage", exc)
        dag_ok = False
        if raw_ok:
            try:
                dag_ok = self._finish_dag(final_dir)
            except Exception as exc:
                self._diag_exc("finish_round dag", exc)
        else:
            self.diags.append("dag skipped: raw input incomplete")
            try:
                self._write_dag_diag(final_dir)
            except Exception as exc:
                self._diag_exc("finish_round dag diag", exc)
        if self.feedback_keep == "summary":
            if raw_ok and coverage_ok and dag_ok:
                try:
                    shutil.rmtree(final_dir)
                except Exception as exc:
                    self._diag_exc("finish_round summary cleanup", exc)
            else:
                self.diags.append(
                    "summary keep: raw round retained because "
                    "raw=%s coverage=%s dag=%s"
                    % (raw_ok, coverage_ok, dag_ok))
        self._clear_env()

    def close(self) -> None:
        try:
            try:
                self._stop_stats_thread()
            except Exception as exc:
                self._diag_exc("close stats stop", exc)
            if self.round_dir is not None and not self.exec_ended:
                try:
                    self.end_exec(collect=False)
                except Exception as exc:
                    self._diag_exc("close end_exec", exc)
            try:
                self.trace.stop()
            except Exception as exc:
                self._diag_exc("close trace stop", exc)
            try:
                self.server_cov.close()
            except Exception as exc:
                self._diag_exc("close server cov", exc)
            for label, component in (("ucov server", self.ucov_server),
                                     ("ucov clients", self.ucov_clients)):
                if component is not None:
                    try:
                        component.close()
                    except Exception as exc:
                        self._diag_exc("close " + label, exc)
            self._take_component_diags(self.trace)
            self._take_component_diags(self.server_cov)
            self._take_component_diags(self.ucov_server)
            self._take_component_diags(self.ucov_clients)
        finally:
            if self.round_dir is not None:
                try:
                    shutil.rmtree(self.round_dir)
                except Exception as exc:
                    self._diag_exc("close rmtree %s" % self.round_dir, exc)
                self.round_dir = None
            self._clear_env()
            try:
                self._reconcile_state_csv()
            except Exception as exc:
                self._diag_exc("close CSV reconcile", exc)
            self._flush_diags()

    def summary(self) -> Dict[str, object]:
        if not self.enabled:
            return {}
        with self._stats_lock:
            return {
                "feedback_enabled": True,
                "coverage_cli_total": len(self.coverage_seen),
                "coverage_srv_total": len(self.server_seen),
                "dag_semantics": self.dag_semantics,
                "dag_vertices_total": self.dag_vertices_total,
                "dag_hb_total": self.dag_hb_total,
                "dag_cc_total": self.dag_cc_total,
                "dag_pair_hashes_total": len(self.pair_seen),
                "dag_sched_total": len(self.sched_seen),
                "trace_ready_failures": self.trace_ready_failures,
                "server_cov_ready_failures": self.server_cov_ready_failures,
            }

    def _diag_exc(self, where: str, exc: BaseException) -> None:
        self.diags.append("%s: %s" % (where, exc))

    def _diag_record(self, message: str, source: str) -> dict:
        return {
            "time": time.strftime("%Y/%m/%d %H:%M:%S"),
            "round": self.round_id,
            "source": source,
            "diag": str(message),
        }

    def _write_diag_items(self, path: str, items: List[str],
                          source: str) -> int:
        written = 0
        for item in items:
            try:
                append_jsonl(path, self._diag_record(item, source))
            except Exception as exc:
                self._notify_warning(
                    "feedback_diags write failed: %s" % exc)
                break
            written += 1
        return written

    def _flush_diags(self) -> None:
        """Persist close-time diagnostics that would otherwise be lost."""
        if not self.enabled:
            return
        path = os.path.join(self.run_dir, "feedback_diags.jsonl")
        written = self._write_diag_items(
            path, list(self.diags), "close")
        if written:
            del self.diags[:written]
        written = self._write_diag_items(
            path, list(self._stats_warnings), "manager.log")
        if written:
            del self._stats_warnings[:written]

    def _record_collector_failure(self) -> None:
        if self._collector_failure_recorded:
            return
        self._collector_failure_recorded = True
        payload = {
            "round_id": self.round_id,
            "trace_ready": bool(self.trace_ready),
            "server_cov_ready": bool(self.server_cov_ready),
            "trace_detail": getattr(self.trace, "ready_detail", {}),
            "server_detail": getattr(self.server_cov, "ready_detail", {}),
            "diags": list(self.diags),
        }
        try:
            append_jsonl(
                os.path.join(self.run_dir, "collector_failures.jsonl"),
                payload)
        except Exception as exc:
            self._diag_exc("collector failure log", exc)

    def _take_component_diags(self, component: object) -> None:
        if component is None:
            return
        try:
            self.diags.extend(component.diag)
            component.diag.clear()
        except Exception:
            pass

    def _write_dag_diag(self, final_dir: str) -> None:
        write_json(os.path.join(final_dir, "dag.json"), {
            "diag": {"collector": list(self.diags)},
        })
        self.diags.clear()

    def _clear_env(self) -> None:
        for key in (ENV_ENABLED, ENV_ROUND_DIR, ENV_ROUND_ID, ENV_DFS):
            os.environ.pop(key, None)

    # ------------------------------------------------------------------
    # outputs
    # ------------------------------------------------------------------
    def _mount_roots(self) -> Dict[str, str]:
        roots: Dict[str, str] = {}
        for idx, mount in enumerate(self.mounts):
            if self.dfs_type == "hmdfs":
                roots[str(idx)] = os.path.dirname(os.path.normpath(mount))
            else:
                roots[str(idx)] = os.path.normpath(mount)
        return roots

    def _finish_raw(self, final_dir: str,
                    snapshots: Iterable[Mapping[str, object]]) -> bool:
        raw_ok = True
        try:
            names = sorted(os.listdir(final_dir))
        except OSError as exc:
            self._diag_exc("finish_raw listdir %s" % final_dir, exc)
            return False
        calls: List[dict] = []
        for name in names:
            if not name.endswith(".calls.jsonl"):
                continue
            parse_diags: List[str] = []
            rows = read_jsonl(os.path.join(final_dir, name), parse_diags)
            if parse_diags:
                self.diags.extend(parse_diags)
                raw_ok = False
            calls.extend(rows)
        parse_diags = []
        events = read_jsonl(os.path.join(final_dir, "events.jsonl"), parse_diags)
        if parse_diags:
            self.diags.extend(parse_diags)
            raw_ok = False
        pid_to_client = {}
        ambiguous_pids = set()
        for call in calls:
            try:
                pid = int(call.get("pid", -1))
                client = int(call.get("client", -1))
            except (TypeError, ValueError):
                continue
            if client < 0 or client >= len(self.mounts):
                self.diags.append(
                    "call pid %s has invalid client %s" % (pid, client))
                continue
            previous = pid_to_client.get(pid)
            if previous is None:
                pid_to_client[pid] = client
            elif previous != client:
                ambiguous_pids.add(pid)
                self.diags.append(
                    "pid %s maps to multiple clients: %s and %s"
                    % (pid, previous, client))
        for event in events:
            try:
                pid = int(event.get("pid", -1))
            except (TypeError, ValueError):
                pid = -1
            if pid in ambiguous_pids:
                event["prog_idx"] = -1
                continue
            client = pid_to_client.get(pid)
            if client is None:
                self.diags.append("trace event pid %s has no call client" % pid)
                event["prog_idx"] = -1
            else:
                event["prog_idx"] = client
        try:
            snap_list = list(snapshots or [])
        except Exception as exc:
            self._diag_exc("finish_raw snapshots", exc)
            snap_list = []
            raw_ok = False
        try:
            fs_md = project_fs_md(snap_list, self.dfs_type, skip_root=True)
        except Exception as exc:
            self._diag_exc("finish_raw project_fs_md", exc)
            fs_md = {}
            raw_ok = False
        try:
            write_fs_md_json(os.path.join(final_dir, "fs_md.json"), fs_md)
        except Exception as exc:
            self._diag_exc("finish_raw fs_md.json", exc)
            raw_ok = False
        testdir = 0
        if self.dfs_type == "nfs":
            try:
                testdir, diags = testdir_ino(snap_list, self.mounts)
                self.diags.extend(diags)
                if diags:
                    raw_ok = False
            except Exception as exc:
                self._diag_exc("finish_raw testdir_ino", exc)
                raw_ok = False
        try:
            payload = {
                "schema_version": 1,
                "dfs": self.dfs_type,
                "round_id": self.round_id,
                "mount_roots": self._mount_roots(),
                "fs_md": {
                    client: {
                        p: {"ino": e.ino, "mode": e.mode, "size": e.size}
                        for p, e in entries.items()
                    }
                    for client, entries in fs_md.items()
                },
                "testdir_ino": testdir,
                "calls": calls,
                "events": events,
            }
            write_json(os.path.join(final_dir, "input.json"), payload)
        except Exception as exc:
            self._diag_exc("finish_raw input.json", exc)
            raw_ok = False
        return raw_ok

    def _finish_coverage(self, final_dir: str) -> bool:
        client_pcs: set = set()
        server_pcs: set = set()
        client_count = 0
        server_count = 0
        try:
            names = sorted(os.listdir(final_dir))
        except OSError as exc:
            self._diag_exc("finish_coverage listdir %s" % final_dir, exc)
            return False
        for name in names:
            if not name.endswith((".kcov.jsonl", ".ucov.jsonl")):
                continue
            if self.dfs_type in ("glusterfs", "orangefs") and name.endswith(".kcov.jsonl"):
                continue
            parse_diags: List[str] = []
            rows = read_jsonl(os.path.join(final_dir, name), parse_diags)
            if parse_diags:
                self.diags.extend(parse_diags)
            is_server = name.startswith("server.")
            for row in rows:
                available = row.get("available", True)
                error = row.get("error")
                if available is False:
                    message = "coverage unavailable in %s" % name
                    if error:
                        message += ": %s" % error
                    self.diags.append(message)
                    continue
                if error:
                    self.diags.append(
                        "coverage error in %s: %s" % (name, error))
                if row.get("truncated"):
                    self.diags.append("coverage truncated in %s" % name)
                try:
                    pcs = row.get("pcs") or []
                    if not isinstance(pcs, (list, tuple)):
                        raise TypeError("pcs is not a list")
                    values = [int(v) for v in pcs]
                    if any(value < 0 or value > 0xFFFFFFFFFFFFFFFF
                           for value in values):
                        raise ValueError("pcs contains an out-of-range value")
                except (TypeError, ValueError) as exc:
                    # Match EIFuzz/Monarch: a missing or malformed client
                    # sample contributes no coverage, but does not invalidate
                    # samples from other clients/servers.
                    self.diags.append(
                        "finish_coverage invalid pcs in %s: %s" % (name, exc))
                    continue
                source = str(row.get("source", ""))
                target = server_pcs if (is_server or "server" in source) else client_pcs
                target.update(values)
                if target is server_pcs:
                    server_count += len(values)
                else:
                    client_count += len(values)
        client_new = len(client_pcs - self.coverage_seen)
        server_new = len(server_pcs - self.server_seen)
        client_total = len(self.coverage_seen | client_pcs)
        server_total = len(self.server_seen | server_pcs)
        new_cli = sorted(client_pcs - self.coverage_seen)
        new_srv = sorted(server_pcs - self.server_seen)
        # The journal is authoritative: commit it before the CSV so a crash
        # between the two can replay the missing CSV row on close/resume.
        if not self._append_state({
                "type": "coverage",
                "round": self.round_id,
                "cli": new_cli,
                "srv": new_srv,
                "cli_pcs": client_count,
                "srv_pcs": server_count,
        }):
            return False
        with self._stats_lock:
            self.coverage_seen.update(client_pcs)
            self.server_seen.update(server_pcs)
        try:
            append_csv(
                os.path.join(self.run_dir, "coverage.csv"),
                COVERAGE_HEADER,
                [
                    self.round_id, client_new, client_total,
                    server_new, server_total, client_count, server_count,
                ],
            )
        except Exception as exc:
            self._diag_exc("finish_coverage append_csv", exc)
            return False
        return True

    def _finish_dag(self, final_dir: str) -> bool:
        input_path = os.path.join(final_dir, "input.json")
        output_path = os.path.join(final_dir, "dag.json")
        if not self.dag_bin:
            self.diags.append("dag skipped: --dag-bin not configured")
            try:
                self._write_dag_diag(final_dir)
            except Exception as exc:
                self._diag_exc("dag skipped diag write", exc)
            return False
        dag = {}
        try:
            subprocess.run(
                [self.dag_bin, input_path, output_path],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
            with open(output_path, "r", encoding="utf-8") as handle:
                dag = json.load(handle)
        except Exception as exc:
            self._diag_exc("dag helper failed", exc)
            try:
                self._write_dag_diag(final_dir)
            except Exception as diag_exc:
                self._diag_exc("dag helper diag write", diag_exc)
            return False
        if not isinstance(dag, dict):
            self.diags.append("dag helper returned a non-object")
            try:
                self._write_dag_diag(final_dir)
            except Exception as exc:
                self._diag_exc("dag non-object diag write", exc)
            return False
        raw_hashes = dag.get("pair_hashes") or []
        if not isinstance(raw_hashes, list):
            self.diags.append("dag pair_hashes is not a list")
            return False
        hashes: List[int] = []
        for value in raw_hashes:
            if (isinstance(value, bool) or not isinstance(value, int) or
                    value < 0 or value > 0xFFFFFFFF):
                self.diags.append(
                    "dag pair_hashes contains an invalid value")
                return False
            hashes.append(value)
        raw_sched = dag.get("sched_bit", 0)
        if raw_sched is None:
            raw_sched = 0
        if (isinstance(raw_sched, bool) or not isinstance(raw_sched, int) or
                raw_sched < 0 or raw_sched > 0xFFFFFFFF):
            self.diags.append("dag sched_bit is invalid")
            return False
        sched_bit = raw_sched
        # Keep monarch-back semantics: an empty DAG still hashes to the FNV
        # basis and contributes one schedule bit, exactly like the baseline.
        sched_new = 1 if sched_bit and sched_bit not in self.sched_seen else 0
        sched_total = len(self.sched_seen) + sched_new
        hash_set = set(hashes)
        new_hash_set = hash_set - self.pair_seen
        new_hashes = len(new_hash_set)
        pair_total = len(self.pair_seen | hash_set)

        def int_field(name: str) -> int:
            value = dag.get(name, 0)
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        semantics = str(dag.get("dag_semantics") or "monarch-back")
        events_count = int_field("events")
        vertices_count = int_field("vertices")
        hb_count = int_field("hb_pairs")
        cc_count = int_field("cc_pairs")
        if min(events_count, vertices_count, hb_count, cc_count) < 0:
            self.diags.append("dag helper returned a negative count")
            return False
        # Commit the journal row before the CSV.  A crash between the two is
        # repaired by _replay_state_csv() on close or the next resume.
        state_record = {
            "type": "dag",
            "round": self.round_id,
            # pair_hashes is new-only for cumulative union; row_pair_hashes
            # is the exact per-round list written to dag.csv.
            "pair_hashes": sorted(new_hash_set),
            "row_pair_hashes": hashes,
            "events": events_count,
            "vertices": vertices_count,
            "hb": hb_count,
            "cc": cc_count,
            "semantics": semantics,
        }
        if sched_new:
            state_record["sched_bit"] = sched_bit
        if not self._append_state(state_record):
            return False
        with self._stats_lock:
            self.dag_semantics = semantics
            self.dag_vertices_total += vertices_count
            self.dag_hb_total += hb_count
            self.dag_cc_total += cc_count
            self.pair_seen.update(hash_set)
            if sched_new:
                self.sched_seen.add(sched_bit)
        try:
            append_csv(
                os.path.join(self.run_dir, "dag.csv"),
                DAG_HEADER,
                [
                    self.round_id,
                    semantics,
                    events_count,
                    vertices_count,
                    hb_count,
                    cc_count,
                    ",".join(str(h) for h in hashes),
                    new_hashes,
                    pair_total,
                    sched_new,
                    sched_total,
                ],
            )
        except Exception as exc:
            self._diag_exc("finish_dag append_csv", exc)
            return False
        diag = dag.get("diag")
        if not isinstance(diag, dict):
            diag = {}
            dag["diag"] = diag
        if self.diags:
            diag["collector"] = list(self.diags)
        try:
            write_json(output_path, dag)
        except Exception as exc:
            self._diag_exc("finish_dag write_json", exc)
            return False
        self.diags.clear()
        return True
