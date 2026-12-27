# -*- coding: utf-8 -*-
"""Focused unit tests for the ported oracle and tree state.

These do not need a DFS mount; they exercise the comparison policies with
synthetic metadata and a temporary local directory.
"""
import contextlib
import csv
import errno
import io
import json
import os
import random
import shutil
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from commands import (Ano, Command, Relation, configure_commands, get_commands)
from commands_map import CommandMap
from config import Config, parse_args, resolve_executable
from dfsFuzzer import (Eris, _startup_continue_dirty, _write_aborted_row,
                       _write_started_marker, _write_stop_marker,
                       hmdfs_same_dir_rename_target, remap_path, select_para,
                       select_para_under_guidance, should_update_guidance,
                       startup_oracle_settings,
                       top_level_param_indices, _valid_test_path)
from fileTree import FileTree
from feedback.fs_md import _is_nfs_silly
from oracle_generic import (FileMeta, OracleError, canonical_hmdfs_name,
                            check_round, compare_snapshots, filter_nfs,
                            is_nfs_silly_name, normalize_symlink, snapshot)
from run_utils import diff_signature
from tree_state import TreeState, is_nfs_silly_name as tree_nfs_silly_name


def meta(mode=stat.S_IFREG | 0o644, nlink=1, size=10, mtime=1, checksum=1,
         symlink="", xattr=None):
    return FileMeta(mode, nlink, size, mtime, checksum, symlink,
                    xattr or {})


class OracleMountErrorTest(unittest.TestCase):
    def test_root_scandir_enotconn_raises(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch("oracle_generic.os.scandir",
                            side_effect=OSError(errno.ENOTCONN,
                                                "transport endpoint")):
                with self.assertRaises(OracleError):
                    snapshot(root, "glusterfs")

    def test_root_lstat_enotconn_raises(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch("oracle_generic.os.lstat",
                            side_effect=OSError(errno.ENOTCONN,
                                                "transport endpoint")):
                with self.assertRaises(OracleError):
                    snapshot(root, "glusterfs")

    def test_nested_fatal_error_raises(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "f")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            real_lstat = os.lstat

            def failing_lstat(value):
                if value == path:
                    raise OSError(errno.ENOTCONN, "dead")
                return real_lstat(value)

            with mock.patch("oracle_generic.os.lstat",
                            side_effect=failing_lstat):
                with self.assertRaises(OracleError):
                    snapshot(root, "glusterfs")

    def test_nested_iteration_fatal_error_raises(self):
        class BadScandir:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def __iter__(self):
                return self

            def __next__(self):
                raise OSError(errno.ENOTCONN, "dead")

        with tempfile.TemporaryDirectory() as root:
            with mock.patch("oracle_generic.os.scandir",
                            return_value=BadScandir()):
                with self.assertRaises(OracleError):
                    snapshot(root, "glusterfs")

    def test_check_round_propagates_oracle_error(self):
        with mock.patch("oracle_generic.snapshot",
                        side_effect=OracleError("dead mount")):
            with self.assertRaises(OracleError):
                check_round(["/mnt/a"], "glusterfs", retries=1,
                            retry_sec=0.0, settle_sec=0.0)


class CampaignMarkerConfigTest(unittest.TestCase):
    def test_stop_marker_and_config(self):
        with tempfile.TemporaryDirectory() as mount, \
                tempfile.TemporaryDirectory() as out:
            marker = os.path.join(out, "recovery_pending.json")
            args = parse_args([
                "--dfs-type", "glusterfs",
                "--mounts", mount,
                "--stop-on-bug",
                "--stop-marker", marker,
            ])
            self.assertTrue(args.stop_on_bug)
            self.assertEqual(args.stop_marker, marker)
            _write_stop_marker(marker, {
                "reason": "bug", "bug_id": "bug_1", "iteration": 1})
            with open(marker, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["reason"], "bug")
            self.assertEqual(payload["bug_id"], "bug_1")

    def test_started_marker(self):
        with tempfile.TemporaryDirectory() as out:
            _write_started_marker(out)
            marker = os.path.join(out, "fuzzer_started.json")
            self.assertTrue(os.path.isfile(marker))
            with open(marker, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertIn("pid", payload)
            self.assertIn("started_at", payload)


class StartupDirtyBaselineTest(unittest.TestCase):
    def _config(self):
        return SimpleNamespace(
            oracle_retries=5,
            oracle_retry_sec=10.0,
            oracle_settle_sec=30.0,
            baseline_oracle_retries=3,
            baseline_settle_sec=40.0,
        )

    def test_clean_start_uses_normal_budget(self):
        self.assertEqual(
            startup_oracle_settings(self._config(), False),
            (5, 10.0, 30.0))

    def test_dirty_start_uses_baseline_budget(self):
        self.assertEqual(
            startup_oracle_settings(self._config(), True),
            (3, 40.0, 40.0))

    def test_only_completed_dirty_diff_continues(self):
        self.assertTrue(_startup_continue_dirty(True, None))
        self.assertFalse(_startup_continue_dirty(True, RuntimeError("dead")))
        self.assertFalse(_startup_continue_dirty(False, None))


class OracleRulesTest(unittest.TestCase):
    def test_hmdfs_ignores_mode_nlink_size_mtime(self):
        a = {"f": meta(mode=stat.S_IFREG | 0o600, nlink=2, size=11,
                      mtime=2, checksum=7)}
        b = {"f": meta(mode=stat.S_IFREG | 0o644, nlink=9, size=99,
                      mtime=3, checksum=7)}
        diffs, diags = compare_snapshots(a, b, "hmdfs")
        self.assertEqual(diffs, [])
        self.assertEqual(diags, [])

    def test_hmdfs_checksum_detected(self):
        a = {"f": meta(checksum=7)}
        b = {"f": meta(checksum=8)}
        diffs, _ = compare_snapshots(a, b, "hmdfs")
        self.assertTrue(any("checksum" in item for item in diffs))

    def test_gluster_nlink_mtime_are_diagnostics(self):
        a = {"f": meta(checksum=7, nlink=1, mtime=1)}
        b = {"f": meta(checksum=7, nlink=5, mtime=9)}
        diffs, diags = compare_snapshots(a, b, "glusterfs")
        self.assertEqual(diffs, [])
        self.assertEqual(len(diags), 2)

    def test_gluster_mode_detected(self):
        a = {"f": meta(mode=stat.S_IFREG | 0o600)}
        b = {"f": meta(mode=stat.S_IFREG | 0o644)}
        diffs, _ = compare_snapshots(a, b, "glusterfs")
        self.assertTrue(any("mode" in item for item in diffs))

    def test_nfs_sillyrename_filtered(self):
        snap = {"f": meta(), ".nfs0123456789abcdef01234567": meta()}
        filtered = filter_nfs(snap)
        self.assertIn("f", filtered)
        self.assertNotIn(".nfs0123456789abcdef01234567", filtered)

    def test_hmdfs_conflict_name(self):
        self.assertEqual(canonical_hmdfs_name("a/foo_conflict_dev1.txt"),
                         "a/foo.txt")
        self.assertEqual(canonical_hmdfs_name("d_remote_directory"), "d")

    def test_hmdfs_directory_type_detected(self):
        a = {"x": meta(mode=stat.S_IFDIR | 0o755)}
        b = {"x": meta(mode=stat.S_IFREG | 0o644)}
        diffs, _ = compare_snapshots(a, b, "hmdfs")
        self.assertTrue(any("dirtype" in item for item in diffs))

    def test_hmdfs_xattr_is_one_way(self):
        a = {"f": meta(xattr={"user.x": "01"})}
        b = {"f": meta(xattr={})}
        diffs, _ = compare_snapshots(a, b, "hmdfs")
        self.assertTrue(any("xattr" in item for item in diffs))
        diffs, _ = compare_snapshots(b, a, "hmdfs")
        self.assertEqual(diffs, [])

    def test_gluster_size_detected_for_regular_file(self):
        a = {"f": meta(size=10)}
        b = {"f": meta(size=11)}
        diffs, _ = compare_snapshots(a, b, "glusterfs")
        self.assertTrue(any("size" in item for item in diffs))

    def test_nfs_size_and_mode_detected(self):
        a = {"f": meta(size=10, mode=stat.S_IFREG | 0o644)}
        b = {"f": meta(size=11, mode=stat.S_IFREG | 0o600)}
        diffs, _ = compare_snapshots(a, b, "nfs")
        self.assertTrue(any("size" in item for item in diffs))
        self.assertTrue(any("mode" in item for item in diffs))

    def test_symlink_target_normalization(self):
        mount = tempfile.mkdtemp(prefix="horcrux_link_")
        try:
            target = os.path.join(mount, "d", "f")
            self.assertEqual(
                normalize_symlink(target, mount, "link"), "d/f")
        finally:
            shutil.rmtree(mount, ignore_errors=True)
        self.assertEqual(normalize_symlink("../x", "/mnt/a", "d/link"), "x")

    def test_symlink_target_other_mount(self):
        mount_a = tempfile.mkdtemp(prefix="horcrux_link_a_")
        mount_b = tempfile.mkdtemp(prefix="horcrux_link_b_")
        try:
            target = os.path.join(mount_b, "d", "f")
            self.assertEqual(
                normalize_symlink(target, mount_a, "link",
                                  [mount_a, mount_b]),
                "d/f")
            nested = os.path.join(mount_b, "sub", "d", "f")
            self.assertEqual(
                normalize_symlink(nested, mount_a, "link",
                                  [mount_b, os.path.join(mount_b, "sub")]),
                "d/f")
            outside = os.path.join(tempfile.gettempdir(),
                                   "horcrux_other_mount", "d", "f")
            self.assertEqual(
                normalize_symlink(outside, mount_a, "link",
                                  [mount_a, mount_b]),
                os.path.normpath(outside).replace(os.sep, "/"))
        finally:
            shutil.rmtree(mount_a, ignore_errors=True)
            shutil.rmtree(mount_b, ignore_errors=True)


class SignatureTest(unittest.TestCase):
    def test_same_path_and_field_ignores_values(self):
        a = ["client1-client2: dir/a: mtime 100 vs 200"]
        b = ["client1-client2: dir/a: mtime 101 vs 201"]
        self.assertEqual(diff_signature(a), diff_signature(b))

    def test_different_field_is_different(self):
        a = ["client1-client2: dir/a: mtime 100 vs 200"]
        b = ["client1-client2: dir/a: size 100 vs 200"]
        self.assertNotEqual(diff_signature(a), diff_signature(b))

    def test_file_count_and_missing(self):
        self.assertEqual(
            diff_signature(["client1-client2: file count: 3 vs 4"]),
            diff_signature(["client1-client2: file count: 5 vs 6"]))
        self.assertEqual(
            diff_signature(["client1-client2: dir/a: missing from client2"]),
            diff_signature(["client1-client2: dir/a: missing from client2"]))


class ConfigDefaultsTest(unittest.TestCase):
    def test_per_dfs_settle_defaults(self):
        hmdfs = Config(dfs_type="hmdfs", mounts=["/m"], duration_sec=1,
                       seed=1, run_dir="/r")
        nfs = Config(dfs_type="nfs", mounts=["/m"], duration_sec=1,
                     seed=1, run_dir="/r")
        gluster = Config(dfs_type="glusterfs", mounts=["/m"], duration_sec=1,
                         seed=1, run_dir="/r")
        self.assertEqual(hmdfs.oracle_retries, 5)
        self.assertEqual(hmdfs.oracle_settle_sec, 30.0)
        self.assertEqual(hmdfs.oracle_retry_sec, 10.0)
        self.assertEqual(hmdfs.restore_settle_sec, 30.0)
        self.assertEqual(hmdfs.restore_retry_settle_sec, 40.0)
        self.assertEqual(nfs.oracle_retries, 5)
        self.assertEqual(nfs.oracle_settle_sec, 15.0)
        self.assertEqual(nfs.oracle_retry_sec, 10.0)
        self.assertEqual(nfs.restore_settle_sec, 15.0)
        self.assertEqual(nfs.restore_retry_settle_sec, 25.0)
        self.assertEqual(gluster.oracle_retries, 5)
        self.assertEqual(gluster.oracle_settle_sec, 10.0)
        self.assertEqual(gluster.oracle_retry_sec, 10.0)
        self.assertEqual(gluster.restore_settle_sec, 10.0)
        self.assertEqual(gluster.restore_retry_settle_sec, 20.0)
        self.assertEqual(nfs.baseline_confirm_sec, 10.0)

    def test_cli_defaults_match_constructor(self):
        cfg = parse_args([
            "--dfs-type", "nfs", "--mounts", "/m",
            "--run-dir", "/r", "--dry-run"])
        self.assertEqual(cfg.oracle_retries, 5)
        self.assertEqual(cfg.oracle_settle_sec, 15.0)
        self.assertEqual(cfg.oracle_retry_sec, 10.0)
        self.assertEqual(cfg.restore_settle_sec, 15.0)
        self.assertEqual(cfg.restore_retry_settle_sec, 25.0)
        self.assertEqual(cfg.feedback_keep, "raw")
        self.assertEqual(cfg.feedback_stats_interval_sec, 10.0)

    def test_feedback_keep_validation(self):
        with self.assertRaises(ValueError):
            Config(dfs_type="nfs", mounts=["/m"], duration_sec=1,
                   seed=1, run_dir="/r", feedback_keep="bogus")
        for value in (-1, float("nan"), float("inf"), 0.05, 1e-6):
            with self.assertRaises(ValueError):
                Config(dfs_type="nfs", mounts=["/m"], duration_sec=1,
                       seed=1, run_dir="/r",
                       feedback_stats_interval_sec=value)

    def test_cli_rejects_invalid_stats_interval(self):
        for value in ("nan", "inf", "0.05", "0.000001"):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args([
                        "--dfs-type", "nfs", "--mounts", "/m",
                        "--run-dir", "/r", "--dry-run",
                        "--feedback-stats-interval-sec", value,
                    ])

    def test_cli_resolves_dag_bin(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mount")
            run_dir = os.path.join(root, "run")
            os.makedirs(mount)
            os.makedirs(run_dir)
            dag = os.path.join(root, "horcrux-dag")
            with open(dag, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(dag, 0o755)
            cfg = parse_args([
                "--dfs-type", "nfs", "--mounts", mount,
                "--run-dir", run_dir, "--collect-feedback",
                "--dag-bin", dag,
            ])
            self.assertEqual(cfg.dag_bin, os.path.abspath(dag))

    def test_cli_rejects_missing_dag_bin(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mount")
            run_dir = os.path.join(root, "run")
            os.makedirs(mount)
            os.makedirs(run_dir)
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args([
                        "--dfs-type", "nfs", "--mounts", mount,
                        "--run-dir", run_dir, "--collect-feedback",
                        "--dag-bin", os.path.join(root, "missing-dag"),
                    ])

    def test_cli_summary_requires_dag_bin(self):
        base = ["--dfs-type", "nfs", "--mounts", "/m",
                "--run-dir", "/r", "--dry-run", "--collect-feedback",
                "--feedback-keep", "summary"]
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(base)
        cfg = parse_args(base + ["--dag-bin", "/bin/horcrux-dag"])
        self.assertEqual(cfg.feedback_keep, "summary")
        self.assertEqual(cfg.dag_bin, "/bin/horcrux-dag")

    def test_explicit_settles_are_not_overridden(self):
        cfg = Config(
            dfs_type="nfs", mounts=["/m"], duration_sec=1, seed=1,
            run_dir="/r", oracle_settle_sec=5.0, oracle_retry_sec=7.0,
            restore_settle_sec=8.0, restore_retry_settle_sec=9.0,
            baseline_confirm_sec=3.0)
        self.assertEqual(cfg.oracle_settle_sec, 5.0)
        self.assertEqual(cfg.oracle_retry_sec, 7.0)
        self.assertEqual(cfg.restore_settle_sec, 8.0)
        self.assertEqual(cfg.restore_retry_settle_sec, 9.0)
        self.assertEqual(cfg.baseline_confirm_sec, 3.0)


class ExecutableResolutionTest(unittest.TestCase):
    def test_missing_returns_none(self):
        self.assertIsNone(resolve_executable(
            "definitely-not-a-real-binary-xyz"))

    def test_direct_path_requires_executable(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "horcrux-dag")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, 0o755)
            self.assertEqual(
                resolve_executable(path), os.path.abspath(path))


class ConfigPathValidationTest(unittest.TestCase):
    def _args(self, mount, run_dir, feedback_dir):
        return [
            "--dfs-type", "nfs", "--mounts", mount,
            "--run-dir", run_dir, "--feedback-dir", feedback_dir,
            "--collect-feedback",
        ]

    def test_feedback_dir_inside_mount_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mount")
            run_dir = os.path.join(root, "run")
            os.makedirs(mount)
            os.makedirs(run_dir)
            for feedback_dir in (mount, os.path.join(mount, "feedback")):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        parse_args(self._args(mount, run_dir, feedback_dir))

    def test_feedback_dir_outside_mount_accepted(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mount")
            run_dir = os.path.join(root, "run")
            feedback_dir = os.path.join(root, "feedback")
            os.makedirs(mount)
            os.makedirs(run_dir)
            cfg = parse_args(self._args(mount, run_dir, feedback_dir))
            self.assertEqual(cfg.feedback_dir, os.path.abspath(feedback_dir))
            self.assertEqual(cfg.run_dir, os.path.abspath(run_dir))


class GuidanceUpdateTest(unittest.TestCase):
    def test_clean_new_record_or_tie_updates(self):
        self.assertTrue(should_update_guidance(False, 55.0, 15.0))
        self.assertTrue(should_update_guidance(False, 55.0, 55.0))

    def test_clean_round_below_max_does_not_update(self):
        self.assertFalse(should_update_guidance(False, 54.9, 55.0))

    def test_dirty_round_never_updates(self):
        self.assertFalse(should_update_guidance(True, 100.0, 1.0))

    def test_clean_failed_round_is_eligible(self):
        # There is no passed/failed argument: a clean bug round still
        # advances the high-water mark, matching the original updater.
        self.assertTrue(should_update_guidance(False, 55.0, 15.0))


class CsvRowTest(unittest.TestCase):
    def test_aborted_row_has_fourteen_fields(self):
        buf = io.StringIO()
        _write_aborted_row(
            buf, 7, 100.0, 102.0, 2.0, "ORACLE_ERROR", 55.0, 3, 1)
        row = next(csv.reader(io.StringIO(buf.getvalue())))
        self.assertEqual(len(row), 14)
        self.assertEqual(row[0], "7")
        self.assertEqual(row[5], "ORACLE_ERROR")
        self.assertEqual(row[8], "1")
        self.assertEqual(row[9], "0.000000")
        self.assertEqual(row[10], "55.000000")
        self.assertEqual(row[11], "0")
        self.assertEqual(row[12], "3")
        self.assertEqual(row[13], "1")

    def test_oracle_error_row_records_elapsed(self):
        buf = io.StringIO()
        _write_aborted_row(
            buf, 7, 100.0, 102.0, 2.0, "ORACLE_ERROR", 55.0, 3, 1,
            oracle_sec=15.5, confirm_period=17.5)
        row = next(csv.reader(io.StringIO(buf.getvalue())))
        self.assertEqual(len(row), 14)
        self.assertEqual(row[4], "15.500000")
        self.assertEqual(row[9], "17.500000")


class CommandFilterTest(unittest.TestCase):
    def tearDown(self):
        configure_commands(None)

    def test_hmdfs_excludes_link_commands(self):
        configure_commands("hmdfs")
        names = {command["name"] for command in get_commands()}
        self.assertNotIn("symlink", names)
        self.assertNotIn("hardlink", names)
        self.assertIn("create", names)
        self.assertIn("rename", names)

    def test_nfs_keeps_link_commands(self):
        configure_commands("nfs")
        names = {command["name"] for command in get_commands()}
        self.assertIn("symlink", names)
        self.assertIn("hardlink", names)
        self.assertIn("rename", names)


class HmdfsRenameTargetTest(unittest.TestCase):
    def test_same_dir_unchanged(self):
        self.assertEqual(
            hmdfs_same_dir_rename_target(
                "/m/merge_view/a/f", "/m/merge_view/a/g"),
            "/m/merge_view/a/g")

    def test_cross_dir_target_moves_to_source_dir(self):
        self.assertEqual(
            hmdfs_same_dir_rename_target(
                "/m/merge_view/a/f", "/m/merge_view/b/g"),
            os.path.join("/m/merge_view/a", "g"))

    def test_hmdfs_select_para_keeps_rename_in_source_dir(self):
        root = tempfile.mkdtemp(prefix="horcrux_rename_test_")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "a"))
        os.makedirs(os.path.join(root, "b"))
        with open(os.path.join(root, "a", "f"), "w") as stream:
            stream.write("x")

        tree = FileTree(root)
        for _ in range(20):
            src, dst = select_para(tree, "rename", "hmdfs")
            self.assertEqual(os.path.dirname(src), os.path.dirname(dst))

    def test_hmdfs_guidance_rename_keeps_source_dir(self):
        root = tempfile.mkdtemp(prefix="horcrux_rename_guidance_")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "a"))
        os.makedirs(os.path.join(root, "b"))
        with open(os.path.join(root, "a", "f"), "w") as stream:
            stream.write("x")

        tree = FileTree(root)
        root_paras = [os.path.join(root, "a", "f")]
        parallel = Command(
            "rename", [Relation.SELF, Relation.NREL], Ano.NORMAL)
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(20):
                src, dst = select_para_under_guidance(
                    tree, parallel, root_paras, "hmdfs")
                self.assertEqual(os.path.dirname(src), os.path.dirname(dst))

    def test_hmdfs_guidance_two_param_rename_keeps_source_dir(self):
        root = tempfile.mkdtemp(prefix="horcrux_rename_two_param_")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "a"))
        os.makedirs(os.path.join(root, "b"))
        src = os.path.join(root, "a", "f")
        other = os.path.join(root, "b", "other")
        for path in (src, other):
            with open(path, "w") as stream:
                stream.write("x")

        tree = FileTree(root)
        parallel = Command(
            "rename", [Relation.SELF, Relation.NREL], Ano.NORMAL)
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(20):
                selected = select_para_under_guidance(
                    tree, parallel, [src, other], "hmdfs")
                self.assertEqual(
                    os.path.dirname(selected[0]),
                    os.path.dirname(selected[1]))

    def test_do_rename_guard_moves_cross_dir_target(self):
        root = tempfile.mkdtemp(prefix="horcrux_rename_guard_")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "a"))
        os.makedirs(os.path.join(root, "b"))
        src = os.path.join(root, "a", "f")
        dst = os.path.join(root, "b", "g")
        with open(src, "w") as stream:
            stream.write("x")

        eris = Eris()
        eris.dfs_type = "hmdfs"
        eris.opname = "rename"
        eris.do_rename([src, dst])

        self.assertTrue(os.path.exists(os.path.join(root, "a", "g")))
        self.assertFalse(os.path.exists(dst))


class PathSelectionSafetyTest(unittest.TestCase):
    def test_valid_test_path_rejects_root_and_outside(self):
        root = tempfile.mkdtemp(prefix="horcrux_valid_path_")
        self.addCleanup(shutil.rmtree, root, True)
        tree = FileTree(root)
        self.assertFalse(_valid_test_path(tree, root))
        self.assertTrue(_valid_test_path(tree, os.path.join(root, "a")))
        self.assertTrue(_valid_test_path(tree, os.path.join(root, "a", "b")))
        self.assertFalse(_valid_test_path(tree, root + "2/a"))
        self.assertFalse(_valid_test_path(tree, "/etc/passwd"))
        self.assertFalse(_valid_test_path(tree, os.path.join(root, "..", "x")))

    def test_select_para_keeps_root_children(self):
        root = tempfile.mkdtemp(prefix="horcrux_select_para_")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "a"))
        with open(os.path.join(root, "a", "f"), "w", encoding="utf-8") as handle:
            handle.write("x")
        tree = FileTree(root)
        for op in ("create", "mkdir", "rename", "hardlink", "symlink",
                   "rmdir", "append"):
            params = select_para(tree, op, "nfs")
            self.assertTrue(params, op)
            for path in params:
                self.assertTrue(_valid_test_path(tree, path), (op, path))

    def test_select_para_can_create_at_empty_root(self):
        root = tempfile.mkdtemp(prefix="horcrux_empty_root_")
        self.addCleanup(shutil.rmtree, root, True)
        tree = FileTree(root)
        for op in ("create", "mkdir"):
            params = select_para(tree, op, "nfs")
            self.assertEqual(len(params), 1, op)
            self.assertTrue(_valid_test_path(tree, params[0]), (op, params))
            self.assertEqual(os.path.dirname(params[0]), root)

    def test_top_level_param_indices(self):
        self.assertEqual(
            top_level_param_indices(
                ["/top/f", "/top/sub/g", "/top"], "/top"),
            {0, 2})

    def test_nfs_silly_regex_is_case_insensitive(self):
        lower = ".nfs0123456789abcdef01234567"
        upper = ".nfs0123456789ABCDEF01234567"
        self.assertTrue(is_nfs_silly_name(lower))
        self.assertTrue(is_nfs_silly_name(upper))
        self.assertTrue(_is_nfs_silly(lower))
        self.assertTrue(_is_nfs_silly(upper))
        self.assertTrue(tree_nfs_silly_name(lower))
        self.assertTrue(tree_nfs_silly_name(upper))

    def test_father_root_is_rejected(self):
        root = tempfile.mkdtemp(prefix="horcrux_father_root_")
        self.addCleanup(shutil.rmtree, root, True)
        path = os.path.join(root, "f")
        with open(path, "w") as stream:
            stream.write("x")

        tree = FileTree(root)
        parallel = Command("append", [Relation.FATHER], Ano.NORMAL)
        with contextlib.redirect_stdout(io.StringIO()):
            selected = select_para_under_guidance(
                tree, parallel, [path], "nfs")
        self.assertEqual(selected, [])


class ParallelRelationFilterTest(unittest.TestCase):
    def setUp(self):
        configure_commands(None)

    def tearDown(self):
        configure_commands(None)

    def test_forbid_father_filters_top_level_source(self):
        command_map = CommandMap()
        root = Command("create", [Relation.SELF], Ano.NORMAL)
        ops = command_map.select_parallel_ops(
            root, 100, forbid_father={0})
        self.assertTrue(ops)
        for op in ops:
            self.assertNotEqual(op.relation[0], Relation.FATHER)

    def test_nested_base_keeps_father(self):
        command_map = CommandMap()
        root = Command("create", [Relation.SELF], Ano.NORMAL)
        random.seed(7)
        ops = command_map.select_parallel_ops(
            root, 200, forbid_father=set())
        self.assertTrue(any(
            op.relation[0] == Relation.FATHER for op in ops))

    def test_two_param_filters_only_forbidden_index(self):
        command_map = CommandMap()
        root = Command("rename", [Relation.SELF, Relation.SELF], Ano.NORMAL)
        random.seed(11)
        ops = command_map.select_parallel_ops(
            root, 200, forbid_father={0})
        self.assertTrue(ops)
        for op in ops:
            self.assertNotEqual(op.relation[0], Relation.FATHER)
        self.assertTrue(any(
            len(op.relation) > 1 and op.relation[1] == Relation.FATHER
            for op in ops))


class TreeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="horcrux_test_")
        os.makedirs(os.path.join(self.root, "a", "b"))
        with open(os.path.join(self.root, "a", "f"), "wb") as handle:
            handle.write(b"x")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_tree_state_and_view(self):
        state = TreeState.from_mounts([self.root])
        self.assertIn("a/f", state.files)
        self.assertIn("a/b", state.dirs)
        view = FileTree(self.root, state)
        self.assertIn(os.path.join(self.root, "a", "f"), view.get_all_files())
        self.assertIn(os.path.join(self.root, "a", "b"), view.get_all_dirs())

    def test_remap_path(self):
        other = self.root + "_other"
        original = os.path.join(self.root, "a", "f")
        mapped = remap_path(original, self.root, other)
        self.assertEqual(mapped, os.path.join(other, "a", "f"))
        with self.assertRaises(ValueError):
            remap_path("/not/under", self.root, other)

    def test_union_prefers_directory(self):
        as_file = {"a": meta(mode=stat.S_IFREG | 0o644)}
        as_dir = {"a": meta(mode=stat.S_IFDIR | 0o755)}
        state = TreeState()
        state.rebuild_from_union([as_file, as_dir], "glusterfs")
        self.assertIn("a", state.dirs)
        self.assertNotIn("a", state.files)


class OrangefsOracleAndCommandsTest(unittest.TestCase):
    def test_orangefs_compare_meta_class_a_and_b_fields(self):
        from oracle_generic import compare_meta
        # nlink (0 vs 1) and mtime are B-class diagnostics for orangefs.
        m1 = meta(mode=stat.S_IFREG | 0o644, nlink=0, size=5, mtime=100,
                  checksum=12345)
        m2 = meta(mode=stat.S_IFREG | 0o644, nlink=1, size=5, mtime=200,
                  checksum=12345)
        diffs, diags = compare_meta("f1", m1, m2, "orangefs")
        self.assertEqual(diffs, [])
        self.assertEqual(len(diags), 2)

        # Class-A: mode, size, checksum, symlink target, type must fail hard.
        m_size = meta(mode=stat.S_IFREG | 0o644, nlink=0, size=9, checksum=12345)
        diffs, _ = compare_meta("f1", m1, m_size, "orangefs")
        self.assertTrue(any("size" in d for d in diffs))

        s1 = meta(mode=stat.S_IFLNK | 0o777, nlink=0, size=2, symlink="a")
        s2 = meta(mode=stat.S_IFLNK | 0o777, nlink=0, size=2, symlink="b")
        diffs, _ = compare_meta("s1", s1, s2, "orangefs")
        self.assertTrue(any("symlink target" in d for d in diffs))

        # OrangeFS internal user.pvfs2.* xattrs are filtered.
        mx1 = meta(mode=stat.S_IFREG | 0o644, xattr={"user.pvfs2.dist_name": "a"})
        mx2 = meta(mode=stat.S_IFREG | 0o644, xattr={})
        diffs, _ = compare_meta("f1", mx1, mx2, "orangefs")
        self.assertEqual(diffs, [])

    def test_orangefs_disables_hardlink_keeps_symlink(self):
        from commands import configure_commands, get_commands
        try:
            configure_commands("orangefs")
            names = {c["name"] for c in get_commands()}
            self.assertNotIn("hardlink", names)
            self.assertIn("symlink", names)
        finally:
            configure_commands(None)

    def test_orangefs_config_cli_flags_and_defaults(self):
        cfg = parse_args([
            "--dfs-type", "orangefs",
            "--mounts", "/mnt/ofsA/test_dfs_fuzzer",
            "--run-dir", "/tmp/ofs_run",
            "--orangefs-fuse-bin", "/opt/orangefs/bin/pvfs2fuse",
            "--orangefs-ucov-so", "/usr/local/lib/libucov.so",
            "--orangefs-libfuse-so", "/lib/x86_64-linux-gnu/libfuse.so.2",
            "--orangefs-trace-root", "test_dfs_fuzzer",
            "--dry-run",
        ])
        self.assertEqual(cfg.dfs_type, "orangefs")
        self.assertEqual(cfg.oracle_settle_sec, 10.0)
        self.assertEqual(cfg.orangefs_fuse_bin, "/opt/orangefs/bin/pvfs2fuse")
        self.assertEqual(cfg.orangefs_trace_root, "test_dfs_fuzzer")
        self.assertEqual(cfg.as_dict()["orangefs_ucov_so"], "/usr/local/lib/libucov.so")

    def test_orangefs_trace_daemon_stats_and_argv(self):
        from unittest import mock
        from feedback.tracer import TraceDaemon
        with tempfile.TemporaryDirectory() as tmp:
            td = TraceDaemon(
                binary="/usr/local/bin/horcrux-trace-ofs",
                dfs_type="orangefs",
                bpf_path="/tmp/orangefs_trace.bpf.o",
                orangefs_fuse_bin="/opt/orangefs/bin/pvfs2fuse",
                orangefs_ucov_so="/usr/local/lib/libucov.so",
                orangefs_libfuse_so="/lib/x86_64-linux-gnu/libfuse.so.2",
                orangefs_trace_root="test_dfs_fuzzer",
            )
            captured = []

            class FakePopen:
                def __init__(self, args, **_kw):
                    captured.append(list(args))
                    ready_path = args[args.index("--ready") + 1]
                    with open(ready_path, "w", encoding="utf-8") as h:
                        h.write('{"ready":true,"attached":42,"failed":0}\n')

                def poll(self):
                    return None

                def terminate(self):
                    pass

                def kill(self):
                    pass

                def wait(self, timeout=None):
                    return 0

            with mock.patch("feedback.tracer.subprocess.Popen", FakePopen):
                self.assertTrue(td.start(tmp))
            self.assertEqual(len(captured), 1)
            argv = captured[0]
            self.assertEqual(argv[0], "/usr/local/bin/horcrux-trace-ofs")
            self.assertEqual(argv[argv.index("--pvfs2fuse") + 1],
                             "/opt/orangefs/bin/pvfs2fuse")
            self.assertEqual(argv[argv.index("--ucov-so") + 1],
                             "/usr/local/lib/libucov.so")
            self.assertEqual(argv[argv.index("--libfuse-so") + 1],
                             "/lib/x86_64-linux-gnu/libfuse.so.2")
            self.assertEqual(argv[argv.index("--bpf") + 1],
                             "/tmp/orangefs_trace.bpf.o")
            self.assertEqual(argv[argv.index("--trace-root") + 1],
                             "test_dfs_fuzzer")

            stats_file = os.path.join(tmp, "trace.stats.json")
            with open(stats_file, "w", encoding="utf-8") as handle:
                handle.write(
                    '{"available":true,"dropped":2,"bpf_drop_count":3,'
                    '"missing_pid":4,"lookup_split":false}\n')
            td.stats_path = stats_file
            td._read_stats()
            self.assertTrue(any(
                "dropped=2 bpf_drop_count=3 missing_pid=4" in d
                for d in td.diag))
            self.assertTrue(any(
                "fuse_lib_lookup unavailable" in d for d in td.diag))

    def test_orangefs_snapshot_and_compare_skip_xattrs(self):
        import oracle_generic
        with tempfile.TemporaryDirectory() as tmp:
            fpath = os.path.join(tmp, "f1")
            with open(fpath, "wb") as handle:
                handle.write(b"abc")
            with mock.patch.object(oracle_generic, "read_xattrs",
                                   side_effect=AssertionError("must not call listxattr")):
                snap = oracle_generic.snapshot(tmp, "orangefs", skip_root=True)
            self.assertIn("f1", snap)
            self.assertEqual(snap["f1"].xattr, {})
        m1 = oracle_generic.FileMeta(
            mode=stat.S_IFREG | 0o644, nlink=0, size=3, mtime_sec=1,
            checksum=123, xattr={"user.a": "1"})
        m2 = oracle_generic.FileMeta(
            mode=stat.S_IFREG | 0o644, nlink=0, size=3, mtime_sec=1,
            checksum=123, xattr={"user.a": "2"})
        diffs, _ = oracle_generic.compare_meta("f1", m1, m2, "orangefs")
        self.assertEqual(diffs, [])


if __name__ == "__main__":
    unittest.main()
