#!/usr/bin/env python3
"""Unit tests for run_orangefs_campaign.py."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import campaign_common as common
import run_orangefs_campaign as runner


def _write_fuzzer_cfg(directory: str, extra_args=None, dfs_type="orangefs",
                      *, include_restore: bool = True):
    fake_fuzzer = os.path.join(directory, "dfsFuzzer.py")
    with open(fake_fuzzer, "w", encoding="utf-8") as handle:
        handle.write("# fake fuzzer\n")
    args = [
        "--dfs-type", dfs_type,
        "--initial-tree", "generated",
        "--collect-feedback",
        "--feedback-keep", "summary",
        "--dag-bin", "/bin/true",
        "--trace-bin", "/bin/true",
    ]
    if include_restore:
        args.extend([
            "--restore-cmd",
            "bash /home/HorcruxSourceCode/restore/restore_orangefs.sh",
        ])
    if extra_args:
        args.extend(extra_args)
    cfg_path = os.path.join(directory, "ofs.fuzzer.json")
    with open(cfg_path, "w", encoding="utf-8") as handle:
        json.dump({"fuzzer": fake_fuzzer, "args": args}, handle)
    return cfg_path


def _write_guidance(run_dir: str, *, max_period: float = 1.0,
                    update_count: int = 1, weights=None) -> None:
    os.makedirs(run_dir, exist_ok=True)
    payload = {
        "iteration": 1,
        "max_period": max_period,
        "last_confirm_period": max_period,
        "update_count": update_count,
        "last_update_iteration": 1,
        "baseline_dirty": False,
        "baseline_dirty_since_iteration": -1,
        "weights": weights if weights is not None else {"create": {"write": 2}},
    }
    with open(os.path.join(run_dir, "guidance_state.json"), "w",
              encoding="utf-8") as handle:
        json.dump(payload, handle)


class OrangefsCampaignConfigTests(unittest.TestCase):
    def test_load_fuzzer_config_valid_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid = _write_fuzzer_cfg(tmp)
            parsed = runner._load_fuzzer_config(valid)
            self.assertEqual(parsed["dfs_type"], "orangefs")

            wrong_dfs = _write_fuzzer_cfg(tmp, dfs_type="glusterfs")
            with self.assertRaises(runner.CampaignError):
                runner._load_fuzzer_config(wrong_dfs)

            reserved = _write_fuzzer_cfg(tmp, extra_args=["--duration", "10s"])
            with self.assertRaises(runner.CampaignError):
                runner._load_fuzzer_config(reserved)

            bad_tree = _write_fuzzer_cfg(
                tmp, extra_args=["--initial-tree", "horcrux"])
            with self.assertRaises(runner.CampaignError):
                runner._load_fuzzer_config(bad_tree)

    def test_parse_args_rejects_bad_grace_equal_hard_age_and_overlaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fuzzer_cfg(tmp)
            base = [
                "--fuzzer-config", cfg,
                "--run-dir", os.path.join(tmp, "run"),
                "--mounts", "/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC",
                "--fifos", "/root/shm-A", "/root/shm-B", "/root/shm-C",
                "--servers", "127.0.0.2", "127.0.0.3", "127.0.0.4",
                "--server-root", "/var/lib/horcrux-orangefs",
            ]
            parsed = runner._parse_args(base)
            self.assertEqual(parsed.fs_name, "orangefs")
            self.assertIsNone(parsed.total_fuzz_sec)

            zero_target = runner._parse_args(base + ["--total-fuzz-sec", "0"])
            self.assertEqual(zero_target.total_fuzz_sec, 0)

            for bad_extra in (
                ["--stop-grace-sec", "-1"],
                ["--term-grace-sec", "nan"],
                ["--hard-mount-age-sec", "10", "--segment-sec", "60s"],
                ["--hard-mount-age-sec", "60", "--segment-sec", "60s"],
                ["--max-recovery-failures", "-1"],
                ["--feedback-dir", "/mnt/ofsB/fb"],
                ["--feedback-dir", "/root/areas/fb"],
                ["--initial-seed-source", "/var/lib/horcrux-orangefs/seed"],
                ["--initial-seed-source", "/root/areas-collect/seed"],
            ):
                with self.assertRaises(runner.CampaignError):
                    runner._parse_args(base + bad_extra)

            # fuzzer-config overlapping mounts/reserved paths is rejected too
            bad_cfg_args = list(base)
            bad_cfg_args[1] = "/mnt/ofsA/ofs.fuzzer.json"
            with self.assertRaises(runner.CampaignError):
                runner._parse_args(bad_cfg_args)

    def test_main_rejects_fuse_bin_trace_root_and_missing_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run")

            cfg_bad_fuse = _write_fuzzer_cfg(
                tmp, extra_args=["--orangefs-fuse-bin", "/other/pvfs2fuse"])
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_bad_fuse, "--run-dir", run_dir,
                "--dry-run",
            ]), 2)

            # Omitting --orangefs-fuse-bin defaults TraceDaemon to
            # /opt/orangefs/bin/pvfs2fuse; custom --fuse-bin must fail unless
            # fuzzer config sets matching --orangefs-fuse-bin.
            cfg_default_fuse = _write_fuzzer_cfg(tmp)
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_default_fuse, "--run-dir", run_dir,
                "--fuse-bin", "/custom/pvfs2fuse", "--dry-run",
            ]), 2)

            cfg_custom_fuse = _write_fuzzer_cfg(
                tmp, extra_args=["--orangefs-fuse-bin", "/custom/pvfs2fuse"])
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_custom_fuse, "--run-dir", run_dir,
                "--fuse-bin", "/custom/pvfs2fuse", "--dry-run",
            ]), 0)

            cfg_bad_trace = _write_fuzzer_cfg(tmp)
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_bad_trace, "--run-dir", run_dir,
                "--top-marker", "custom_top", "--dry-run",
            ]), 2)

            cfg_match_trace = _write_fuzzer_cfg(
                tmp, extra_args=["--orangefs-trace-root", "custom_top"])
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_match_trace, "--run-dir", run_dir,
                "--top-marker", "custom_top", "--dry-run",
            ]), 0)

            cfg_no_restore = _write_fuzzer_cfg(tmp, include_restore=False)
            self.assertEqual(runner.main([
                "--fuzzer-config", cfg_no_restore, "--run-dir", run_dir,
                "--dry-run",
            ]), 2)

    def test_setup_log_has_ucov_error_ignores_command_line_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run")
            cdir = common._campaign_dir(run_dir)
            os.makedirs(cdir, exist_ok=True)
            log_path = runner._setup_log_path(run_dir)

            # Command line mentions ucov/fifos, but actual error is port bind.
            with open(log_path, "w", encoding="utf-8") as h:
                h.write(
                    "\n+ python3 setup_orangefs.py --fifos /root/shmID-tid-A "
                    "--rebootstrap\n"
                    "[setup-orangefs] + python3 native/ucov/bootstrap.py\n"
                    "[setup-orangefs] ERROR: pvfs2-server 127.0.0.2:3334 did "
                    "not start listening\n")
            self.assertFalse(runner._setup_log_has_ucov_error(run_dir))

            with open(log_path, "a", encoding="utf-8") as h:
                h.write(
                    "\n+ python3 setup_orangefs.py --rebootstrap\n"
                    "bootstrap: existing pool is invalid/stale; use --reset\n")
            self.assertTrue(runner._setup_log_has_ucov_error(run_dir))

    def test_perform_recovery_retries_reset_ucov_and_persists_epoch_on_restore_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fuzzer_cfg(tmp)
            run_dir = os.path.join(tmp, "run")
            args = runner._parse_args([
                "--fuzzer-config", cfg,
                "--run-dir", run_dir,
                "--recover-reset-ucov", "on-ucov-failure",
            ])
            fcfg = runner._load_fuzzer_config(cfg)
            state = dict(common.DEFAULT_CAMPAIGN_STATE)
            calls = []

            def fake_setup(a, **kw):
                calls.append(kw)
                os.makedirs(common._campaign_dir(a.run_dir), exist_ok=True)
                with open(runner._setup_log_path(a.run_dir), "a",
                          encoding="utf-8") as h:
                    h.write("\n+ setup_orangefs.py --rebootstrap\n")
                    if len(calls) == 1:
                        h.write("ERROR: ucov pool not found\n")
                        return 1
                    h.write("rebootstrap complete\n")
                    return 0

            with mock.patch.object(runner, "_run_setup", side_effect=fake_setup), \
                 mock.patch.object(common, "_run_fuzzer_restore",
                                   autospec=True) as mock_restore, \
                 mock.patch.object(runner, "_cluster_healthy",
                                   return_value=(True, "ok")):
                ok = runner._perform_recovery(args, state, fcfg, "bug", 1)

            self.assertTrue(ok)
            self.assertEqual(len(calls), 2)
            self.assertFalse(calls[0]["reset_ucov"])
            self.assertTrue(calls[1]["reset_ucov"])
            self.assertEqual(state["coverage_epoch"], 2)
            self.assertEqual(state["total_recoveries"], 1)
            mock_restore.assert_called_once_with(args, fcfg)

            # Even if restore fails AFTER --reset-ucov, coverage_epoch must persist.
            with mock.patch.object(runner, "_run_setup", return_value=0), \
                 mock.patch.object(common, "_run_fuzzer_restore",
                                   autospec=True,
                                   side_effect=runner.CampaignError("restore failed")):
                args.recover_reset_ucov = "always"
                ok2 = runner._perform_recovery(args, state, fcfg, "bug", 2)
            self.assertFalse(ok2)
            persisted = common._load_campaign_state(run_dir)
            self.assertEqual(persisted["coverage_epoch"], 3)
            self.assertEqual(persisted["consecutive_failures"], 1)

    def test_asan_detection_and_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run")
            log_file = os.path.join(tmp, "daemon-log.1234")
            with open(log_file, "w", encoding="utf-8") as h:
                h.write("==1234==ERROR: AddressSanitizer: heap-use-after-free\n")
            with mock.patch.object(runner, "ASAN_LOG_GLOB",
                                   os.path.join(tmp, "daemon-log.*")):
                self.assertEqual(
                    runner._classify_orangefs_asan_since(0.0), "real")
                info = runner._preserve_orangefs_asan_logs(run_dir, 3, 0.0)
            self.assertEqual(len(info["logs"]), 1)
            self.assertTrue(os.path.isfile(info["logs"][0]["copy"]))


class OrangefsCampaignLoopTests(unittest.TestCase):
    def _base_argv(self, tmp: str, extra=None):
        cfg = _write_fuzzer_cfg(tmp)
        run_dir = os.path.join(tmp, "run")
        argv = [
            "--fuzzer-config", cfg,
            "--run-dir", run_dir,
            "--segment-sec", "10s",
            "--hard-mount-age-sec", "30",
            "--max-segments", "1",
        ]
        if extra:
            argv.extend(extra)
        return argv, run_dir

    def _run_main(self, argv, *, popen_factory, extra_patches=None):
        stack = [
            mock.patch.object(runner.os, "name", "posix"),
            mock.patch.object(runner.os, "geteuid", return_value=0, create=True),
            mock.patch.object(common, "_acquire_lock", autospec=True,
                              return_value=mock.MagicMock()),
            mock.patch.object(common, "_install_signal_handlers", return_value={}),
            mock.patch.object(common, "_restore_signal_handlers"),
            mock.patch.object(common, "_stop_fuzzer", autospec=True),
            mock.patch.object(runner.subprocess, "Popen",
                              side_effect=popen_factory),
            mock.patch.object(runner, "_cluster_healthy",
                              return_value=(True, "ok")),
            mock.patch.object(runner, "_classify_orangefs_asan_since",
                              return_value="none"),
            mock.patch.object(runner.time, "sleep"),
        ]
        if extra_patches:
            stack.extend(extra_patches)
        entered = []
        try:
            for p in stack:
                entered.append((p, p.start()))
            return runner.main(argv), entered
        finally:
            for p, _ in reversed(entered):
                p.stop()

    def test_lock_path_is_campaign_lock_file_and_segment_log_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp)

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=0, pid=1234)
                proc.poll.return_value = 0
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"elapsed_sec": 10.0, "stop_reason": "duration"}, h)
                _write_guidance(run_dir)
                return proc

            rc, entered = self._run_main(argv, popen_factory=fake_popen)
            self.assertEqual(rc, 0)
            lock_mock = entered[2][1]
            lock_mock.assert_called_once_with(
                os.path.join(run_dir, "campaign.lock"))
            self.assertTrue(os.path.isfile(
                os.path.join(run_dir, "campaign", "segment-000001.fuzzer.log")))
            self.assertTrue(os.path.isfile(
                os.path.join(run_dir, "campaign", "campaign.log")))

    def test_no_recover_on_asan_exits_4_and_archives_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp, ["--no-recover-on-asan"])
            asan_file = os.path.join(tmp, "daemon-log.99")
            with open(asan_file, "w", encoding="utf-8") as h:
                h.write("==99==ERROR: AddressSanitizer: stack-buffer-overflow\n")

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=0, pid=1234)
                proc.poll.return_value = 0
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"elapsed_sec": 5.0, "stop_reason": "duration"}, h)
                _write_guidance(run_dir)
                return proc

            rc, _ = self._run_main(
                argv, popen_factory=fake_popen,
                extra_patches=[
                    mock.patch.object(runner, "ASAN_LOG_GLOB",
                                      os.path.join(tmp, "daemon-log.*")),
                    mock.patch.object(runner, "_classify_orangefs_asan_since",
                                      return_value="real"),
                ])
            self.assertEqual(rc, 4)
            self.assertTrue(os.path.isfile(
                os.path.join(run_dir, "campaign", "recovery",
                             "asan-000001", "daemon-log.99")))

    def test_no_recover_on_bug_exits_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp, ["--no-recover-on-bug"])

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=0, pid=1234)
                proc.poll.return_value = 0
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"bugs": 1, "elapsed_sec": 5.0,
                               "stop_reason": "stop_on_bug"}, h)
                _write_guidance(run_dir)
                return proc

            rc, _ = self._run_main(argv, popen_factory=fake_popen)
            self.assertEqual(rc, 3)

    def test_fuzzer_nonzero_crash_stops_with_exit_6_not_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(
                tmp, ["--max-segments", "5", "--allow-missing-guidance"])

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=2, pid=1234)
                proc.poll.return_value = 2
                return proc

            rc, _ = self._run_main(argv, popen_factory=fake_popen)
            self.assertEqual(rc, 6)
            state = common._load_campaign_state(run_dir)
            self.assertEqual(state["total_fuzz_sec"], 0.0)

    def test_keyboard_interrupt_stops_fuzzer_and_exits_130(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, _ = self._base_argv(tmp)

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=None, pid=1234)
                proc.poll.return_value = None
                return proc

            rc, entered = self._run_main(
                argv, popen_factory=fake_popen,
                extra_patches=[
                    mock.patch.object(runner, "_monitor_orangefs_fuzzer",
                                      side_effect=KeyboardInterrupt()),
                ])
            self.assertEqual(rc, 130)
            stop_mock = entered[5][1]
            stop_mock.assert_called_once()

    def test_completed_campaign_skips_initial_unhealthy_rebootstrap(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(
                tmp, ["--total-fuzz-sec", "60s", "--max-segments", "5"])
            state = dict(common.DEFAULT_CAMPAIGN_STATE)
            state["total_fuzz_sec"] = 60.0
            common._write_campaign_state(run_dir, state)

            with mock.patch.object(runner, "_perform_recovery") as mock_rec:
                rc, _ = self._run_main(
                    argv,
                    popen_factory=lambda *a, **k: self.fail("must not run"),
                    extra_patches=[
                        mock.patch.object(runner, "_cluster_healthy",
                                          return_value=(False, "stopped")),
                    ])
            self.assertEqual(rc, 0)
            mock_rec.assert_not_called()

    def test_collector_failure_and_guidance_regression_exit_6(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp)

            def popen_cf(_cmd, **_kw):
                proc = mock.MagicMock(returncode=0, pid=1234)
                proc.poll.return_value = 0
                os.makedirs(run_dir, exist_ok=True)
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"trace_ready_failures": 1, "elapsed_sec": 5.0,
                               "stop_reason": "duration"}, h)
                _write_guidance(run_dir)
                return proc

            rc, _ = self._run_main(argv, popen_factory=popen_cf)
            self.assertEqual(rc, 6)

            # Guidance max_period / weights regression across segments.
            argv2, run_dir2 = self._base_argv(tmp, ["--max-segments", "1"])
            _write_guidance(run_dir2, max_period=5.0, update_count=3,
                            weights={"create": {"write": 4}})

            def popen_reg(_cmd, **_kw):
                proc = mock.MagicMock(returncode=0, pid=1234)
                proc.poll.return_value = 0
                with open(os.path.join(run_dir2, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"elapsed_sec": 5.0, "stop_reason": "duration"}, h)
                _write_guidance(run_dir2, max_period=4.0, update_count=3,
                                weights={"create": {"write": 2}})
                return proc

            rc2, _ = self._run_main(argv2, popen_factory=popen_reg)
            self.assertEqual(rc2, 6)

    def test_repeated_mount_failure_escalates_and_respects_streak(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(
                tmp, [
                    "--max-segments", "2",
                    "--mount-failure-escalate-after", "2",
                    "--allow-missing-guidance",
                ])

            def fake_popen(_cmd, **_kw):
                proc = mock.MagicMock(returncode=-15, pid=1234)
                proc.poll.return_value = None
                return proc

            with mock.patch.object(runner, "_run_setup", return_value=0) as mock_setup, \
                 mock.patch.object(common, "_run_fuzzer_restore",
                                   autospec=True) as mock_restore:
                rc, _ = self._run_main(
                    argv, popen_factory=fake_popen,
                    extra_patches=[
                        mock.patch.object(runner, "_monitor_orangefs_fuzzer",
                                          return_value="unhealthy"),
                    ])
            self.assertEqual(rc, 0)
            self.assertEqual(mock_setup.call_count, 2)
            self.assertTrue(mock_setup.call_args_list[0].kwargs.get("remount"))
            self.assertTrue(mock_setup.call_args_list[1].kwargs.get("rebootstrap"))
            mock_restore.assert_called_once()
            self.assertIsNone(common._read_pending(run_dir))

    def test_segment1_startup_refusal_and_mount_fail_recover_without_allow_missing_guidance(self):
        # Segment 1 startup refusal (no guidance_state.json yet) must schedule
        # recovery rather than aborting with guidance_missing.
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp, ["--max-segments", "2"])
            calls = [0]

            def fake_popen(_cmd, **_kw):
                calls[0] += 1
                os.makedirs(run_dir, exist_ok=True)
                if calls[0] == 1:
                    proc = mock.MagicMock(returncode=2, pid=1234)
                    proc.poll.return_value = 2
                    with open(os.path.join(run_dir, "summary.json"), "w",
                              encoding="utf-8") as h:
                        json.dump({"startup_ok": False, "startup_allowed": False,
                                   "elapsed_sec": 0.1}, h)
                    return proc
                proc = mock.MagicMock(returncode=0, pid=1235)
                proc.poll.return_value = 0
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"elapsed_sec": 10.0, "stop_reason": "duration"}, h)
                _write_guidance(run_dir)
                return proc

            with mock.patch.object(runner, "_run_setup", return_value=0) as mock_setup, \
                 mock.patch.object(common, "_run_fuzzer_restore", autospec=True):
                rc, _ = self._run_main(argv, popen_factory=fake_popen)
            self.assertEqual(rc, 0)
            self.assertEqual(calls[0], 2)
            self.assertEqual(mock_setup.call_count, 1)
            self.assertTrue(mock_setup.call_args.kwargs.get("rebootstrap"))

        # Segment 1 unhealthy (mount_fail, no guidance_state.json yet) must
        # attempt --remount rather than aborting with guidance_missing.
        with tempfile.TemporaryDirectory() as tmp:
            argv, run_dir = self._base_argv(tmp, ["--max-segments", "2"])
            seg = [0]

            def fake_popen2(_cmd, **_kw):
                seg[0] += 1
                os.makedirs(run_dir, exist_ok=True)
                if seg[0] == 1:
                    proc = mock.MagicMock(returncode=-15, pid=2001)
                    proc.poll.return_value = None
                    return proc
                proc = mock.MagicMock(returncode=0, pid=2002)
                proc.poll.return_value = 0
                with open(os.path.join(run_dir, "summary.json"), "w",
                          encoding="utf-8") as h:
                    json.dump({"elapsed_sec": 10.0, "stop_reason": "duration"}, h)
                _write_guidance(run_dir)
                return proc

            outcomes = iter(["unhealthy", "exited"])
            with mock.patch.object(runner, "_run_setup", return_value=0) as mock_setup:
                rc, _ = self._run_main(
                    argv, popen_factory=fake_popen2,
                    extra_patches=[
                        mock.patch.object(
                            runner, "_monitor_orangefs_fuzzer",
                            side_effect=lambda *a, **k: next(outcomes)),
                    ])
            self.assertEqual(rc, 0)
            self.assertEqual(seg[0], 2)
            self.assertEqual(mock_setup.call_count, 1)
            self.assertTrue(mock_setup.call_args.kwargs.get("remount"))

    def test_monitor_checkpoint_resilience_unhealthy_reason_and_startup_stall_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fuzzer_cfg(tmp)
            run_dir = os.path.join(tmp, "run")
            os.makedirs(run_dir, exist_ok=True)
            args = runner._parse_args([
                "--fuzzer-config", cfg,
                "--run-dir", run_dir,
                "--segment-sec", "30s",
                "--hard-mount-age-sec", "100",
                "--stall-timeout-sec", "10",
                "--fuzz-checkpoint-interval-sec", "1",
                "--health-poll-sec", "0.5",
            ])

            # 1) _write_fuzz_checkpoint must NOT overwrite last_stopped_at.
            state = dict(common.DEFAULT_CAMPAIGN_STATE)
            state["last_stopped_at"] = 123.0
            runner._write_fuzz_checkpoint(args, state, 10.0, 2.0, 5.0)
            self.assertEqual(state["last_stopped_at"], 123.0)
            self.assertEqual(state["total_fuzz_sec"], 15.0)

            # 2) Checkpoint OSError must not abort the segment, and unhealthy
            #    reason is captured in details.
            proc = mock.MagicMock()
            proc.poll.return_value = None
            clock = [100.0, 101.0, 101.5, 103.0, 103.5]

            def fake_mono():
                return clock.pop(0) if clock else 104.0

            health = iter([(True, "ok"), (False, "pvfs2-server 127.0.0.2 missing")])
            details: dict = {}
            with mock.patch.object(runner.time, "monotonic", side_effect=fake_mono), \
                 mock.patch.object(runner.time, "sleep"), \
                 mock.patch.object(common, "_fuzzer_started", return_value=True), \
                 mock.patch.object(runner, "_cluster_healthy",
                                   side_effect=lambda _a: next(health)), \
                 mock.patch.object(runner, "_write_fuzz_checkpoint",
                                   side_effect=OSError("transient disk error")):
                outcome = runner._monitor_orangefs_fuzzer(
                    proc, args, 100.0, state=state, details=details)
            self.assertEqual(outcome, "unhealthy")
            self.assertEqual(details.get("unhealthy_reason"),
                             "pvfs2-server 127.0.0.2 missing")

    def test_guest_recover_runner_flags_match_real_parse_args(self):
        import re
        script_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "orangefs_vm_guest_recover.sh",
        )
        with open(script_path, "r", encoding="utf-8") as handle:
            text = handle.read()
        match = re.search(r"runner_flags=\((.*?)\n\)", text, re.S)
        self.assertIsNotNone(match)
        block = match.group(1)
        flags = re.findall(r"--[a-z0-9-]+", block)
        self.assertGreaterEqual(len(flags), 16)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fuzzer_cfg(tmp)
            # Build concrete argv using the exact flag order extracted from the script.
            values = {
                "--run-dir": os.path.join(tmp, "run"),
                "--feedback-dir": os.path.join(tmp, "fb"),
                "--fuzzer-config": cfg,
                "--mounts": ["/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC"],
                "--fifos": ["/root/shm-A", "/root/shm-B", "/root/shm-C"],
                "--servers": ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                "--port": "3334",
                "--fs-name": "orangefs",
                "--server-root": "/var/lib/horcrux-orangefs",
                "--server-bin": "/opt/orangefs/sbin/pvfs2-server",
                "--fuse-bin": "/opt/orangefs/bin/pvfs2fuse",
                "--top-marker": "test_dfs_fuzzer",
                "--segment-sec": "10m",
                "--total-fuzz-sec": "72h",
                "--hard-mount-age-sec": "720",
                "--stall-timeout-sec": "300",
                "--fuzz-checkpoint-interval-sec": "10",
                "--recover-reset-ucov": "on-ucov-failure",
            }
            argv = []
            for flag in flags:
                self.assertIn(flag, values, "unexpected runner_flags option: %s" % flag)
                argv.append(flag)
                val = values[flag]
                if isinstance(val, list):
                    argv.extend(val)
                else:
                    argv.append(val)
            parsed = runner._parse_args(argv)
            self.assertEqual(parsed.fs_name, "orangefs")

    def test_cluster_healthy_tolerates_active_storage_restore_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fuzzer_cfg(tmp)
            parsed = runner._parse_args([
                "--fuzzer-config", cfg,
                "--run-dir", os.path.join(tmp, "run"),
                "--server-root", "/var/lib/horcrux-orangefs",
            ])
            # Default allow_restoring=False (pre-check & post-recovery) must NOT
            # treat a held restore.lock as healthy.
            with mock.patch.object(runner.ofs_setup, "broker_pid_alive", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "is_restore_in_progress", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "server_processes_by_alias", return_value={}):
                ok, why = runner._cluster_healthy(parsed)
                self.assertFalse(ok)
                self.assertIn("pvfs2-server", why)

            # Active restore lock allows missing servers/clients transiently
            # ONLY when allow_restoring=True (in-segment monitor).
            with mock.patch.object(runner.ofs_setup, "broker_pid_alive", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "is_restore_in_progress", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "server_processes_by_alias", return_value={}):
                ok, why = runner._cluster_healthy(parsed, allow_restoring=True)
                self.assertTrue(ok)
                self.assertEqual(why, "restoring")

            # Dead broker still fails immediately even during restore.
            with mock.patch.object(runner.ofs_setup, "broker_pid_alive", return_value=False), \
                 mock.patch.object(runner.ofs_setup, "is_restore_in_progress", return_value=True):
                ok, why = runner._cluster_healthy(parsed, allow_restoring=True)
                self.assertFalse(ok)
                self.assertIn("broker", why)

            # Without restore lock, missing server is caught as unhealthy.
            with mock.patch.object(runner.ofs_setup, "broker_pid_alive", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "is_restore_in_progress", return_value=False), \
                 mock.patch.object(runner.ofs_setup, "server_processes_by_alias", return_value={}):
                ok, why = runner._cluster_healthy(parsed, allow_restoring=True)
                self.assertFalse(ok)
                self.assertIn("pvfs2-server", why)

            # Race window: restore lock acquired mid-probe is still treated as restoring.
            with mock.patch.object(runner.ofs_setup, "broker_pid_alive", return_value=True), \
                 mock.patch.object(runner.ofs_setup, "is_restore_in_progress", side_effect=[False, True]), \
                 mock.patch.object(runner.ofs_setup, "server_processes_by_alias", return_value={}):
                ok, why = runner._cluster_healthy(parsed, allow_restoring=True)
                self.assertTrue(ok)
                self.assertEqual(why, "restoring")

    def test_validate_restore_conf_rejects_mismatched_server_root_and_bad_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "restore.conf")
            with open(conf, "w", encoding="utf-8") as handle:
                handle.write(
                    'ORANGEFS_RESTORE_MODE="storage" # inline comment\n'
                    'ORANGEFS_SERVER_ROOT="" # inherit\n')
            runner._validate_restore_conf(conf, "/custom/srv")

            with open(conf, "w", encoding="utf-8") as handle:
                handle.write('ORANGEFS_RESTORE_MODE="storage"\nORANGEFS_SERVER_ROOT="/other/srv"\n')
            with self.assertRaises(runner.CampaignError):
                runner._validate_restore_conf(conf, "/custom/srv")

            with open(conf, "w", encoding="utf-8") as handle:
                handle.write('ORANGEFS_RESTORE_MODE="bogus"\n')
            with self.assertRaises(runner.CampaignError):
                runner._validate_restore_conf(conf, "/custom/srv")


if __name__ == "__main__":
    unittest.main()
