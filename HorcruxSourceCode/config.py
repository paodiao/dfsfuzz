# -*- coding: utf-8 -*-
"""Configuration and command-line parsing for the Horcrux port.

The fuzzer engine treats every DFS the same way: a list of local mount
paths, one multiprocessing client per mount.  ``dfs_type`` only selects
the metadata comparison rules used by the oracle.
"""
from __future__ import annotations

import argparse
import math
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import List, Optional

# File-size distribution used for files created by the fuzzer.  This is the
# same weighted distribution used by generate_test_files.py; the user's own
# seed-tree generator may use different sizes, which is fine -- the fuzzer
# only needs the distribution for files it creates itself.
FILE_SIZES_KB = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512]
FILE_SIZE_WEIGHTS = [20, 20, 15, 15, 10, 5, 5, 5, 3, 2]

# Periodic stats are meant for long runs.  Reject absurdly small positive
# intervals that would turn the writer thread into a busy loop.
MIN_FEEDBACK_STATS_INTERVAL_SEC = 0.1


def valid_feedback_stats_interval(value: object) -> bool:
    """Return True for 0 (disabled) or a finite interval >= 0.1s."""
    try:
        interval = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return (math.isfinite(interval) and interval >= 0
            and (interval == 0
                 or interval >= MIN_FEEDBACK_STATS_INTERVAL_SEC))


def resolve_executable(value: str) -> Optional[str]:
    """Return a usable executable path, or None.

    A value with a path separator is expanded relative to the current
    directory and must be a regular executable file.  A bare command name is
    resolved through PATH, matching ``subprocess`` lookup semantics.
    """
    if not value:
        return None
    expanded = os.path.expanduser(value)
    if os.sep in expanded or (os.altsep and os.altsep in expanded):
        path = os.path.abspath(expanded)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        return None
    return shutil.which(expanded)


def parse_duration(value: str) -> int:
    """Parse ``48h`` / ``30m`` / ``3600s`` / ``3600`` into seconds."""
    text = str(value).strip().lower()
    if not text:
        return 0
    try:
        if text.endswith("h"):
            return int(float(text[:-1]) * 3600)
        if text.endswith("m"):
            return int(float(text[:-1]) * 60)
        if text.endswith("s"):
            return int(float(text[:-1]))
        return int(float(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid duration: %r" % value) from exc


@dataclass
class Config:
    dfs_type: str
    mounts: List[str]
    duration_sec: int
    seed: int
    run_dir: str

    initial_tree: str = "generated"       # generated | horcrux
    top_marker: str = "test_dfs_fuzzer"

    filesize: str = "weighted"            # weighted | fixed | exponential
    fixed_size_kb: int = 4
    exponential_mean_kb: int = 102400
    max_file_size_kb: int = 1024          # cap for append; 0 disables

    max_files: int = 2000                 # soft cap on files; 0 disables
    max_dirs: int = 1000                  # soft cap on dirs; 0 disables

    per_op_delay_sec: float = 1.0
    start_delay_sec: float = 2.0
    ano_delay_sec: float = 2.0
    operation_timeout_sec: float = 120.0

    oracle_retries: int = 5
    oracle_retry_sec: Optional[float] = None
    oracle_settle_sec: Optional[float] = None
    baseline_oracle_retries: int = 1
    baseline_settle_sec: float = 2.0
    baseline_confirm_sec: float = 10.0
    restore_settle_sec: Optional[float] = None
    restore_retry_settle_sec: Optional[float] = None
    baseline_recheck_every: int = 100

    restore_cmd: str = ""
    restore_conf: str = ""
    restore_timeout_sec: float = 600.0
    stop_on_bug: bool = False
    stop_marker: str = ""

    max_iterations: int = 0
    serial: bool = False
    verbose: bool = False
    skip_root: bool = False
    skip_initial_check: bool = False
    dry_run: bool = False

    collect_feedback: bool = False
    feedback_dir: str = ""
    feedback_keep: str = "raw"
    feedback_stats_interval_sec: float = 10.0
    resume_feedback: bool = False
    dag_bin: str = ""
    trace_bin: str = ""
    server_cov_bin: str = ""
    server_cov_socket: str = ""
    trace_bpf: str = ""
    glusterfs_fuse_so: str = ""
    glusterfs_trace_root: str = "test_dfs_fuzzer"
    orangefs_fuse_bin: str = ""
    orangefs_ucov_so: str = ""
    orangefs_libfuse_so: str = ""
    orangefs_trace_root: str = "test_dfs_fuzzer"
    trace_drain_ms: int = 100

    def __post_init__(self):
        # Keep direct Config(...) construction consistent with parse_args():
        # HMDFS/NFS need a longer first settle than GlusterFS.
        if self.oracle_settle_sec is None:
            if self.dfs_type == "hmdfs":
                self.oracle_settle_sec = 30.0
            elif self.dfs_type == "nfs":
                self.oracle_settle_sec = 15.0
            else:
                self.oracle_settle_sec = 10.0
        # The first check waits the per-DFS settle; each retry after that
        # waits a fixed ten seconds.
        if self.oracle_retry_sec is None:
            self.oracle_retry_sec = 10.0
        if self.restore_settle_sec is None:
            self.restore_settle_sec = self.oracle_settle_sec
        # The second restore attempt waits one increment longer.
        if self.restore_retry_settle_sec is None:
            self.restore_retry_settle_sec = self.restore_settle_sec + 10.0
        if self.feedback_keep not in ("raw", "summary"):
            raise ValueError(
                "feedback_keep must be 'raw' or 'summary': %r"
                % (self.feedback_keep,))
        try:
            stats_interval = float(self.feedback_stats_interval_sec)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "feedback_stats_interval_sec must be a number"
            ) from exc
        if not valid_feedback_stats_interval(stats_interval):
            raise ValueError(
                "feedback_stats_interval_sec must be 0 or a finite value "
                ">= %.1f: %r"
                % (MIN_FEEDBACK_STATS_INTERVAL_SEC,
                   self.feedback_stats_interval_sec))
        self.feedback_stats_interval_sec = stats_interval

    def as_dict(self) -> dict:
        return {
            "dfs_type": self.dfs_type,
            "mounts": list(self.mounts),
            "duration_sec": self.duration_sec,
            "seed": self.seed,
            "run_dir": self.run_dir,
            "initial_tree": self.initial_tree,
            "top_marker": self.top_marker,
            "filesize": self.filesize,
            "fixed_size_kb": self.fixed_size_kb,
            "exponential_mean_kb": self.exponential_mean_kb,
            "max_file_size_kb": self.max_file_size_kb,
            "max_files": self.max_files,
            "max_dirs": self.max_dirs,
            "per_op_delay_sec": self.per_op_delay_sec,
            "start_delay_sec": self.start_delay_sec,
            "ano_delay_sec": self.ano_delay_sec,
            "operation_timeout_sec": self.operation_timeout_sec,
            "oracle_retries": self.oracle_retries,
            "oracle_retry_sec": self.oracle_retry_sec,
            "oracle_settle_sec": self.oracle_settle_sec,
            "baseline_oracle_retries": self.baseline_oracle_retries,
            "baseline_settle_sec": self.baseline_settle_sec,
            "baseline_confirm_sec": self.baseline_confirm_sec,
            "restore_settle_sec": self.restore_settle_sec,
            "restore_retry_settle_sec": self.restore_retry_settle_sec,
            "baseline_recheck_every": self.baseline_recheck_every,
            "restore_cmd": self.restore_cmd,
            "restore_conf": self.restore_conf,
            "restore_timeout_sec": self.restore_timeout_sec,
            "stop_on_bug": self.stop_on_bug,
            "stop_marker": self.stop_marker,
            "max_iterations": self.max_iterations,
            "serial": self.serial,
            "verbose": self.verbose,
            "skip_root": self.skip_root,
            "skip_initial_check": self.skip_initial_check,
            "dry_run": self.dry_run,
            "collect_feedback": self.collect_feedback,
            "feedback_dir": self.feedback_dir,
            "feedback_keep": self.feedback_keep,
            "feedback_stats_interval_sec": self.feedback_stats_interval_sec,
            "resume_feedback": self.resume_feedback,
            "dag_bin": self.dag_bin,
            "trace_bin": self.trace_bin,
            "server_cov_bin": self.server_cov_bin,
            "server_cov_socket": self.server_cov_socket,
            "trace_bpf": self.trace_bpf,
            "glusterfs_fuse_so": self.glusterfs_fuse_so,
            "glusterfs_trace_root": self.glusterfs_trace_root,
            "orangefs_fuse_bin": self.orangefs_fuse_bin,
            "orangefs_ucov_so": self.orangefs_ucov_so,
            "orangefs_libfuse_so": self.orangefs_libfuse_so,
            "orangefs_trace_root": self.orangefs_trace_root,
            "trace_drain_ms": self.trace_drain_ms,
        }


def _path_within_mounts(path: str, mounts: List[str]) -> bool:
    if not path:
        return False
    for mount in mounts:
        try:
            if os.path.commonpath([mount, path]) == mount:
                return True
        except ValueError:
            # Different drives on Windows; definitely outside.
            continue
    return False


def _expand_mounts(values: List[str]) -> List[str]:
    mounts: List[str] = []
    for item in values:
        for part in str(item).split(","):
            part = part.strip()
            if part:
                mounts.append(os.path.normpath(os.path.abspath(os.path.expanduser(part))))
    # Preserve order but reject duplicates: duplicate mounts would make the
    # oracle compare a mount with itself and silently pass.
    if len(set(mounts)) != len(mounts):
        raise SystemExit("duplicate mount paths: %s" % mounts)
    if not mounts:
        raise SystemExit("at least one --mounts path is required")
    return mounts


def parse_args(argv=None) -> Config:
    parser = argparse.ArgumentParser(
        description="Horcrux DFS fuzzer (single-host, one process per mount)")
    parser.add_argument("--dfs-type",
                        choices=["hmdfs", "glusterfs", "nfs", "orangefs", "ceph"],
                        default="hmdfs")
    parser.add_argument("--mounts", nargs="+", required=True,
                        help="local mount paths; comma-separated or space-separated")
    parser.add_argument("--duration", default="48h",
                        help="fuzzing duration, e.g. 48h, 30m, 3600s, 0")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--initial-tree", choices=["generated", "horcrux"],
                        default="generated")
    parser.add_argument("--top-marker", default="test_dfs_fuzzer",
                        help="safety marker required by cleanup; '' disables")
    parser.add_argument("--filesize", choices=["weighted", "fixed", "exponential"],
                        default="weighted")
    parser.add_argument("--fixed-size-kb", type=int, default=4)
    parser.add_argument("--exponential-mean-kb", type=int, default=102400)
    parser.add_argument("--max-file-size-kb", type=int, default=1024)
    parser.add_argument("--max-files", type=int, default=2000)
    parser.add_argument("--max-dirs", type=int, default=1000)
    parser.add_argument("--per-op-delay-sec", type=float, default=1.0)
    parser.add_argument("--start-delay-sec", type=float, default=2.0)
    parser.add_argument("--ano-delay-sec", type=float, default=2.0)
    parser.add_argument("--operation-timeout-sec", type=float, default=120.0)
    parser.add_argument("--oracle-retries", type=int, default=5,
                        help="total consistency checks per round (default 5)")
    parser.add_argument("--oracle-retry-sec", type=float, default=None,
                        help="wait between checks; default 10s")
    parser.add_argument("--oracle-settle-sec", type=float, default=None,
                        help="first-check settle; default 30s hmdfs, 15s nfs, "
                             "10s otherwise")
    parser.add_argument("--baseline-oracle-retries", type=int, default=1)
    parser.add_argument("--baseline-settle-sec", type=float, default=2.0)
    parser.add_argument("--baseline-confirm-sec", type=float, default=10.0,
                        help="confirmation wait for a new diff while dirty")
    parser.add_argument("--restore-settle-sec", type=float, default=None,
                        help="first post-restore verification settle; "
                             "default = oracle settle")
    parser.add_argument("--restore-retry-settle-sec", type=float, default=None,
                        help="second post-restore verification settle; "
                             "default = restore settle + 10s")
    parser.add_argument("--baseline-recheck-every", type=int, default=100)
    parser.add_argument("--restore-cmd", default="",
                        help="shell command restoring all mounts to the seed tree")
    parser.add_argument("--restore-conf", default="",
                        help="config file exported to the restore script as "
                             "HORCRUX_RESTORE_CONF")
    parser.add_argument("--restore-timeout-sec", type=float, default=600.0)
    parser.add_argument("--stop-on-bug", action="store_true",
                        help="stop after the first new oracle bug")
    parser.add_argument("--stop-marker", default="",
                        help="write recovery_pending JSON here before "
                             "--stop-on-bug exits")
    parser.add_argument("--max-iterations", type=int, default=0)
    parser.add_argument("--serial", action="store_true",
                        help="run the per-client operations one after another")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--skip-root", action="store_true",
                        help="do not compare the mount-point root itself")
    parser.add_argument("--skip-initial-check", action="store_true",
                        help="skip the one-time startup consistency check")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--collect-feedback", action="store_true",
                        help="collect optional branch coverage / DAG feedback")
    parser.add_argument("--feedback-dir", default="",
                        help="feedback output root; defaults to --run-dir")
    parser.add_argument("--feedback-keep", choices=("raw", "summary"),
                        default="raw",
                        help="raw: keep feedback/round-*; summary: keep "
                             "feedback CSVs/logs and drop successful raw rounds")
    parser.add_argument("--feedback-stats-interval-sec", type=float,
                        default=10.0,
                        help="periodic manager.log interval; 0 disables; "
                             "positive values must be >= 0.1")
    parser.add_argument("--resume-feedback", action="store_true",
                        help="resume cumulative coverage/DAG counters from "
                             "feedback_state.jsonl in the feedback root")
    parser.add_argument("--dag-bin", default="",
                        help="path to the horcrux-dag helper; resolved and "
                             "validated when feedback is enabled")
    parser.add_argument("--trace-bin", default="",
                        help="path to the horcrux-trace daemon")
    parser.add_argument("--server-cov-bin", default="",
                        help="path to the NFS remote KCOV collector")
    parser.add_argument("--server-cov-socket", default="",
                        help="Unix socket of a campaign-owned NFS remote "
                             "KCOV daemon")
    parser.add_argument("--trace-bpf", default="",
                        help="BPF object path for horcrux-trace-gfs or "
                             "horcrux-trace-ofs")
    parser.add_argument("--glusterfs-fuse-so", default="",
                        help="instrumented GlusterFS fuse.so uprobe target")
    parser.add_argument("--glusterfs-trace-root", default="test_dfs_fuzzer",
                        help="GlusterFS trace root stripped from FUSE paths")
    parser.add_argument("--orangefs-fuse-bin", default="",
                        help="instrumented OrangeFS pvfs2fuse uprobe target")
    parser.add_argument("--orangefs-ucov-so", default="",
                        help="libucov.so path for OrangeFS caller PID uprobe")
    parser.add_argument("--orangefs-libfuse-so", default="",
                        help="libfuse.so.2 path for optional OrangeFS LOOKUP split")
    parser.add_argument("--orangefs-trace-root", default="test_dfs_fuzzer",
                        help="OrangeFS trace root stripped from FUSE paths")
    parser.add_argument("--trace-drain-ms", type=int, default=100,
                        help="post-exec drain before stopping trace/server "
                             "collectors (default: 100ms)")

    args = parser.parse_args(argv)
    mounts = _expand_mounts(args.mounts)
    if not valid_feedback_stats_interval(
            args.feedback_stats_interval_sec):
        parser.error(
            "--feedback-stats-interval-sec must be 0 or a finite value "
            ">= %.1f" % MIN_FEEDBACK_STATS_INTERVAL_SEC)
    if (args.collect_feedback and args.feedback_keep == "summary"
            and not args.dag_bin):
        parser.error("--feedback-keep summary requires --dag-bin")
    if args.resume_feedback and not args.collect_feedback:
        parser.error("--resume-feedback requires --collect-feedback")
    if args.resume_feedback and not args.run_dir and not args.feedback_dir:
        parser.error(
            "--resume-feedback requires --run-dir or --feedback-dir")
    if not args.dry_run and args.collect_feedback and args.dag_bin:
        resolved = resolve_executable(args.dag_bin)
        if not resolved:
            parser.error(
                "--dag-bin not found or not executable: %s" % args.dag_bin)
        args.dag_bin = resolved

    try:
        duration_sec = parse_duration(args.duration)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))

    if not args.dry_run:
        for mount in mounts:
            if not os.path.isdir(mount):
                raise SystemExit("mount path is not a directory: %s" % mount)

    seed = args.seed if args.seed is not None else int(time.time())
    if args.run_dir:
        run_dir = os.path.abspath(os.path.expanduser(args.run_dir))
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        run_dir = os.path.abspath(os.path.join(
            "runs", "%s_%s_%d" % (args.dfs_type, stamp, seed)))

    feedback_dir = (os.path.abspath(os.path.expanduser(args.feedback_dir))
                    if args.feedback_dir else "")

    # Output directories inside a mount would be fuzzed as part of the tree
    # (and their log files would be renamed/deleted).  Reject them early.
    if not args.dry_run:
        if _path_within_mounts(run_dir, mounts):
            parser.error("--run-dir must be outside the mounts: %s" % run_dir)
        if _path_within_mounts(feedback_dir, mounts):
            parser.error(
                "--feedback-dir must be outside the mounts: %s" % feedback_dir)
        feedback_root = feedback_dir or run_dir
        tmp_root = os.path.join(feedback_root, "feedback_tmp")
        if _path_within_mounts(tmp_root, mounts):
            parser.error(
                "feedback tmp root must be outside the mounts: %s" % tmp_root)

    # The first check waits the per-DFS settle; each retry after that
    # waits a fixed ten seconds.
    oracle_settle_sec = (
        args.oracle_settle_sec if args.oracle_settle_sec is not None
        else (30.0 if args.dfs_type == "hmdfs"
              else 15.0 if args.dfs_type == "nfs" else 10.0))
    oracle_retry_sec = (
        args.oracle_retry_sec if args.oracle_retry_sec is not None
        else 10.0)
    restore_settle_sec = (
        args.restore_settle_sec if args.restore_settle_sec is not None
        else oracle_settle_sec)
    restore_retry_settle_sec = (
        args.restore_retry_settle_sec
        if args.restore_retry_settle_sec is not None
        else restore_settle_sec + 10.0)

    restore_conf = ""
    if args.restore_conf:
        restore_conf = os.path.abspath(os.path.expanduser(args.restore_conf))
        if not os.path.isfile(restore_conf):
            parser.error("--restore-conf not found: %s" % restore_conf)
    stop_marker = (os.path.abspath(os.path.expanduser(args.stop_marker))
                   if args.stop_marker else "")

    return Config(
        dfs_type=args.dfs_type,
        mounts=mounts,
        duration_sec=duration_sec,
        seed=seed,
        run_dir=run_dir,
        initial_tree=args.initial_tree,
        top_marker=args.top_marker,
        filesize=args.filesize,
        fixed_size_kb=args.fixed_size_kb,
        exponential_mean_kb=args.exponential_mean_kb,
        max_file_size_kb=args.max_file_size_kb,
        max_files=args.max_files,
        max_dirs=args.max_dirs,
        per_op_delay_sec=args.per_op_delay_sec,
        start_delay_sec=args.start_delay_sec,
        ano_delay_sec=args.ano_delay_sec,
        operation_timeout_sec=args.operation_timeout_sec,
        oracle_retries=args.oracle_retries,
        oracle_retry_sec=oracle_retry_sec,
        oracle_settle_sec=oracle_settle_sec,
        baseline_oracle_retries=args.baseline_oracle_retries,
        baseline_settle_sec=args.baseline_settle_sec,
        baseline_confirm_sec=args.baseline_confirm_sec,
        restore_settle_sec=restore_settle_sec,
        restore_retry_settle_sec=restore_retry_settle_sec,
        baseline_recheck_every=args.baseline_recheck_every,
        restore_cmd=args.restore_cmd,
        restore_conf=restore_conf,
        restore_timeout_sec=args.restore_timeout_sec,
        stop_on_bug=args.stop_on_bug,
        stop_marker=stop_marker,
        max_iterations=args.max_iterations,
        serial=args.serial,
        verbose=args.verbose,
        skip_root=args.skip_root,
        skip_initial_check=args.skip_initial_check,
        dry_run=args.dry_run,
        collect_feedback=args.collect_feedback,
        feedback_dir=feedback_dir,
        feedback_keep=args.feedback_keep,
        feedback_stats_interval_sec=args.feedback_stats_interval_sec,
        resume_feedback=args.resume_feedback,
        dag_bin=args.dag_bin,
        trace_bin=args.trace_bin,
        server_cov_bin=args.server_cov_bin,
        server_cov_socket=args.server_cov_socket,
        trace_bpf=args.trace_bpf,
        glusterfs_fuse_so=args.glusterfs_fuse_so,
        glusterfs_trace_root=args.glusterfs_trace_root,
        orangefs_fuse_bin=args.orangefs_fuse_bin,
        orangefs_ucov_so=args.orangefs_ucov_so,
        orangefs_libfuse_so=args.orangefs_libfuse_so,
        orangefs_trace_root=args.orangefs_trace_root,
        trace_drain_ms=args.trace_drain_ms,
    )
