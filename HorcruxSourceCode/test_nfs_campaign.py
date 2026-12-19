import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

import run_nfs_campaign as campaign


def _args(temp, **overrides):
    values = dict(
        run_dir=temp,
        mounts=["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"],
        setup_server_ips=["127.0.0.2", "127.0.0.3", "127.0.0.4"],
        setup_hostnames=["nfsA", "nfsB", "nfsC"],
        setup_export_top="/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer",
        setup_baseline="/mnt/tbdisk/horcrux-nfs-baseline",
        top_marker="test_dfs_fuzzer",
        recovery_seed_source="",
        initial_seed_source="",
        max_remount_failures=1,
        setup_path=os.path.join(temp, "setup_nfs.py"),
        setup_timeout_sec=10.0,
        mount_timeout_sec=10.0,
        umount_timeout_sec=10.0,
        verify_timeout_sec=0.0,
        setup_mount_opts="vers=4.2,timeo=1,retrans=1,soft",
        hard_mount_age_sec=720.0,
        stall_timeout_sec=420.0,
        health_interval_sec=5.0,
        fuzz_checkpoint_interval_sec=10.0,
        allow_lazy_umount=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class NfsConfigTest(unittest.TestCase):
    def test_load_config_requires_nfs_collectors(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "nfs", "--collect-feedback"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "nfs", "--collect-feedback",
                    "--trace-bin", "/tmp/trace",
                    "--server-cov-bin", "/tmp/cov"]}, handle)
            config = campaign._load_fuzzer_config(path)
            self.assertEqual(config["dfs_type"], "nfs")

    def test_parse_defaults_and_hard_age_over_600(self):
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/a", "/b", "/c",
            "--fuzzer-config", __file__,
            "--setup-path", __file__,
        ])
        self.assertEqual(args.segment_sec, 600)
        self.assertEqual(args.hard_mount_age_sec, 720.0)
        self.assertEqual(args.stall_timeout_sec, 420.0)
        self.assertEqual(args.mount_timeout_sec, 30.0)
        self.assertEqual(args.umount_timeout_sec, 30.0)
        self.assertEqual(args.verify_timeout_sec, 15.0)
        self.assertEqual(args.setup_timeout_sec, 540.0)
        self.assertEqual(args.setup_mount_opts,
                         "vers=4.2,timeo=1,retrans=1,soft")
        self.assertEqual(args.setup_baseline,
                         os.path.abspath("/home/baseline/nfs"))
        self.assertEqual(args.fuzz_checkpoint_interval_sec, 10.0)

    def test_parse_rejects_bad_checkpoint_interval(self):
        for value in ("-1", "nan", "inf"):
            with self.subTest(value=value):
                with io.StringIO() as stderr, redirect_stderr(stderr):
                    with self.assertRaises(SystemExit):
                        campaign._parse_args([
                            "--run-dir", os.getcwd(),
                            "--mounts", "/a", "/b", "/c",
                            "--fuzzer-config", __file__,
                            "--setup-path", __file__,
                            "--fuzz-checkpoint-interval-sec", value,
                        ])

    def test_parse_rejects_overflowing_durations(self):
        for option in ("--segment-sec", "--total-sec", "--total-fuzz-sec"):
            for value in ("1e400h", "infh", "nan"):
                with self.subTest(option=option, value=value):
                    with io.StringIO() as stderr, redirect_stderr(stderr):
                        with self.assertRaises(SystemExit):
                            campaign._parse_args([
                                "--run-dir", os.getcwd(),
                                "--mounts", "/a", "/b", "/c",
                                "--fuzzer-config", __file__,
                                "--setup-path", __file__,
                                option, value,
                            ])


class NfsRecoveryTest(unittest.TestCase):
    def test_recovery_runs_restore_then_remount(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            config = {"restore_cmd": "bash restore_nfs.sh"}
            events = []

            def fake_restore(parsed, cfg):
                events.append("restore")

            def fake_setup(parsed, **kwargs):
                events.append(("setup", kwargs.get("remount"),
                               kwargs.get("seed_source")))

            with mock.patch.object(
                    campaign.common, "_run_fuzzer_restore",
                    side_effect=fake_restore), \
                    mock.patch.object(
                        campaign, "_run_setup", side_effect=fake_setup), \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])):
                self.assertTrue(campaign._perform_recovery(
                    args, state, config, "stalled", 3))
            self.assertEqual(events[0], "restore")
            self.assertEqual(events[1], ("setup", True, None))
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))
            self.assertEqual(state["total_recoveries"], 1)

    def test_recovery_prefers_seed_source(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp, recovery_seed_source="/seed")
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            with mock.patch.object(campaign, "_run_setup") as setup, \
                    mock.patch.object(
                        campaign.common, "_run_fuzzer_restore") as restore, \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {"restore_cmd": "bash restore.sh"}, "bug", 1))
            setup.assert_called_once()
            self.assertEqual(setup.call_args.kwargs["seed_source"], "/seed")
            restore.assert_not_called()

    def test_recovery_restore_beats_initial_seed(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp, initial_seed_source="/initial")
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            events = []
            with mock.patch.object(campaign, "_run_setup",
                                   side_effect=lambda *a, **k:
                                   events.append("setup")), \
                    mock.patch.object(
                        campaign.common, "_run_fuzzer_restore",
                        side_effect=lambda *a: events.append("restore")), \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {"restore_cmd": "bash restore.sh"}, "bug", 1))
            self.assertEqual(events, ["restore", "setup"])

    def test_soft_remount_after_previous_mount_failure(self):
        state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
        self.assertFalse(campaign._needs_soft_remount(state))
        state["consecutive_mount_failures"] = 1
        self.assertTrue(campaign._needs_soft_remount(state))
        state["consecutive_mount_failures"] = "bad"
        self.assertFalse(campaign._needs_soft_remount(state))

    def test_collector_failure_counts(self):
        self.assertEqual(
            campaign._collector_failures(
                {"trace_ready_failures": 1,
                 "server_cov_ready_failures": 2}), 3)


class NfsMainTest(unittest.TestCase):
    def test_main_runs_one_segment_without_remount(self):
        with tempfile.TemporaryDirectory() as temp:
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC",
                "--fuzzer-config", __file__,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            args.initial_setup = False
            proc = mock.Mock()
            proc.poll.return_value = 0
            proc.pid = 123
            proc.returncode = 0
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 0, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            with mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid", create=True,
                                      return_value=0), \
                    mock.patch.object(campaign, "_parse_args",
                                      return_value=args), \
                    mock.patch.object(
                        campaign.common, "_install_signal_handlers",
                        return_value={}), \
                    mock.patch.object(
                        campaign.common, "_restore_signal_handlers"), \
                    mock.patch.object(
                        campaign, "_load_fuzzer_config",
                        return_value={
                            "fuzzer": "/tmp/dfsFuzzer.py", "args": [],
                            "restore_cmd": "bash restore_nfs.sh",
                            "restore_conf": "", "restore_timeout": 600.0,
                            "dfs_type": "nfs", "top_marker": None,
                            "server_cov_bin": "/tmp/cov",
                            "trace_bin": "/tmp/trace",
                        }), \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_fast_health", return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_monitor_nfs_fuzzer",
                        return_value="exited"), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_command",
                        return_value=["fuzzer"]), \
                    mock.patch.object(
                        campaign.subprocess, "Popen",
                        return_value=proc), \
                    mock.patch.object(
                        campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=True), \
                    mock.patch.object(
                        campaign.common, "_read_summary",
                        side_effect=[{}, summary]), \
                    mock.patch.object(
                        campaign.common, "_feedback_bug_count",
                        return_value=None), \
                    mock.patch.object(
                        campaign.common, "_read_guidance",
                        return_value=None):
                self.assertEqual(campaign.main([]), 0)
            state = campaign.common._load_campaign_state(temp)
            self.assertEqual(state["total_fuzz_sec"], 1.0)
            self.assertEqual(state["next_segment"], 2)
            self.assertEqual(state["total_recoveries"], 0)

    def test_main_soft_remounts_after_previous_mount_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["consecutive_mount_failures"] = 1
            campaign.common._write_campaign_state(temp, state)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC",
                "--fuzzer-config", __file__,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            args.initial_setup = False
            proc = mock.Mock()
            proc.poll.return_value = 0
            proc.pid = 123
            proc.returncode = 0
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 0, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            with mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(os, "geteuid", create=True,
                                      return_value=0), \
                    mock.patch.object(campaign, "_parse_args",
                                      return_value=args), \
                    mock.patch.object(
                        campaign.common, "_install_signal_handlers",
                        return_value={}), \
                    mock.patch.object(
                        campaign.common, "_restore_signal_handlers"), \
                    mock.patch.object(
                        campaign, "_load_fuzzer_config",
                        return_value={
                            "fuzzer": "/tmp/dfsFuzzer.py", "args": [],
                            "restore_cmd": "bash restore_nfs.sh",
                            "restore_conf": "", "restore_timeout": 600.0,
                            "dfs_type": "nfs", "top_marker": None,
                            "server_cov_bin": "/tmp/cov",
                            "trace_bin": "/tmp/trace",
                        }), \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_fast_health", return_value=(True, [])), \
                    mock.patch.object(campaign, "_remount_nfs") as remount, \
                    mock.patch.object(
                        campaign, "_monitor_nfs_fuzzer",
                        return_value="exited"), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_command",
                        return_value=["fuzzer"]), \
                    mock.patch.object(
                        campaign.subprocess, "Popen",
                        return_value=proc), \
                    mock.patch.object(
                        campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=True), \
                    mock.patch.object(
                        campaign.common, "_read_summary",
                        side_effect=[{}, summary]), \
                    mock.patch.object(
                        campaign.common, "_feedback_bug_count",
                        return_value=None), \
                    mock.patch.object(
                        campaign.common, "_read_guidance",
                        return_value=None):
                self.assertEqual(campaign.main([]), 0)
            remount.assert_called_once_with(args)
            state = campaign.common._load_campaign_state(temp)
            self.assertEqual(state["consecutive_mount_failures"], 0)
            self.assertEqual(state["total_fuzz_sec"], 1.0)

    def test_main_reconciles_checkpoint_without_double_count(self):
        with tempfile.TemporaryDirectory() as temp:
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["total_fuzz_sec"] = 50.0
            campaign.common._write_campaign_state(temp, state)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC",
                "--fuzzer-config", __file__,
                "--setup-path", __file__,
                "--total-fuzz-sec", "52",
                "--allow-missing-guidance",
            ])
            args.initial_setup = False
            proc = mock.Mock()
            proc.poll.return_value = 0
            proc.pid = 123
            proc.returncode = 0
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 0, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            seen = []

            def fake_monitor(parsed_proc, parsed_args, mount_start, *,
                             state, base_total, base_invocation):
                seen.append((base_total, base_invocation))
                state["total_fuzz_sec"] = base_total + 2.0
                state["last_invocation_fuzz_sec"] = base_invocation + 2.0
                state["last_segment_elapsed_sec"] = 2.0
                return "exited"

            with mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(os, "geteuid", create=True,
                                      return_value=0), \
                    mock.patch.object(campaign, "_parse_args",
                                      return_value=args), \
                    mock.patch.object(
                        campaign.common, "_install_signal_handlers",
                        return_value={}), \
                    mock.patch.object(
                        campaign.common, "_restore_signal_handlers"), \
                    mock.patch.object(
                        campaign, "_load_fuzzer_config",
                        return_value={
                            "fuzzer": "/tmp/dfsFuzzer.py", "args": [],
                            "restore_cmd": "bash restore_nfs.sh",
                            "restore_conf": "", "restore_timeout": 600.0,
                            "dfs_type": "nfs", "top_marker": None,
                            "server_cov_bin": "/tmp/cov",
                            "trace_bin": "/tmp/trace",
                        }), \
                    mock.patch.object(
                        campaign, "_check_nfs", return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_fast_health", return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_monitor_nfs_fuzzer",
                        side_effect=fake_monitor), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_command",
                        return_value=["fuzzer"]), \
                    mock.patch.object(
                        campaign.subprocess, "Popen",
                        return_value=proc), \
                    mock.patch.object(
                        campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=True), \
                    mock.patch.object(
                        campaign.common, "_read_summary",
                        side_effect=[{}, summary]), \
                    mock.patch.object(
                        campaign.common, "_feedback_bug_count",
                        return_value=None), \
                    mock.patch.object(
                        campaign.common, "_read_guidance",
                        return_value=None):
                self.assertEqual(campaign.main([]), 0)
            self.assertEqual(seen, [(50.0, 0.0)])
            state = campaign.common._load_campaign_state(temp)
            self.assertEqual(state["total_fuzz_sec"], 52.0)
            self.assertEqual(state["last_invocation_fuzz_sec"], 2.0)
            self.assertEqual(state["last_segment_elapsed_sec"], 2.0)


class NfsMonitorTest(unittest.TestCase):
    def _proc(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 123
        return proc

    def test_hard_timeout(self):
        proc = self._proc()
        args = _args("/tmp", hard_mount_age_sec=10.0, stall_timeout_sec=0)
        with mock.patch.object(campaign.time, "monotonic",
                               return_value=100.0), \
                mock.patch.object(campaign, "_fast_health",
                                  return_value=(True, [])):
            result = campaign._monitor_nfs_fuzzer(proc, args, 90.0)
        self.assertEqual(result, "hard_timeout")

    def test_checkpoint_helper_updates_and_persists_state(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["target_fuzz_sec"] = 100.0
            with mock.patch.object(campaign, "_fsync_directory") as sync:
                campaign._write_fuzz_checkpoint(
                    args, state, 50.0, 5.0, 12.5)
            sync.assert_called_once_with(
                campaign.common._campaign_dir(temp))
            self.assertEqual(state["total_fuzz_sec"], 62.5)
            self.assertEqual(state["last_invocation_fuzz_sec"], 17.5)
            self.assertEqual(state["last_segment_elapsed_sec"], 12.5)
            self.assertEqual(state["remaining_fuzz_sec"], 37.5)
            saved = campaign.common._load_campaign_state(temp)
            self.assertEqual(saved["total_fuzz_sec"], 62.5)

    def test_checkpoint_helper_does_not_regress_on_clock_backwards(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["last_segment_elapsed_sec"] = 20.0
            state["target_fuzz_sec"] = 100.0
            with mock.patch.object(campaign, "_fsync_directory"):
                campaign._write_fuzz_checkpoint(
                    args, state, 50.0, 5.0, 10.0)
            self.assertEqual(state["last_segment_elapsed_sec"], 20.0)
            self.assertEqual(state["total_fuzz_sec"], 70.0)
            self.assertEqual(state["last_invocation_fuzz_sec"], 25.0)
            saved = campaign.common._load_campaign_state(temp)
            self.assertEqual(saved["total_fuzz_sec"], 70.0)

    def test_checkpoint_helper_rejects_non_finite_elapsed(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), \
                    tempfile.TemporaryDirectory() as temp:
                args = _args(temp)
                state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
                state["total_fuzz_sec"] = 30.0
                with mock.patch.object(
                        campaign, "_fsync_directory") as sync:
                    with self.assertRaises(ValueError):
                        campaign._write_fuzz_checkpoint(
                            args, state, 50.0, 5.0, value)
                sync.assert_not_called()
                self.assertEqual(state["total_fuzz_sec"], 30.0)
                self.assertEqual(state["last_segment_elapsed_sec"], 0.0)
                self.assertFalse(os.path.exists(
                    campaign.common._state_path(temp)))

    def test_monitor_checkpoints_after_interval(self):
        with tempfile.TemporaryDirectory() as temp:
            started_at = 1000.0
            with open(os.path.join(temp, "fuzzer_started.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"pid": 123, "started_at": started_at}, handle)
            proc = self._proc()
            polls = iter([None, None, None, None, 0])
            proc.poll.side_effect = lambda: next(polls, 0)
            args = _args(temp, hard_mount_age_sec=100.0,
                         stall_timeout_sec=420.0,
                         fuzz_checkpoint_interval_sec=10.0)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["target_fuzz_sec"] = 100.0
            clock = [0.0]

            def fake_sleep(seconds):
                clock[0] += 15.0

            with mock.patch.object(
                    campaign.time, "monotonic",
                    side_effect=lambda: clock[0]), \
                    mock.patch.object(
                        campaign.time, "time",
                        return_value=started_at + 15.0), \
                    mock.patch.object(
                        campaign.time, "sleep", side_effect=fake_sleep), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=True), \
                    mock.patch.object(
                        campaign, "_file_signature",
                        return_value=(1, 1)), \
                    mock.patch.object(
                        campaign, "_fast_health",
                        return_value=(True, [])), \
                    mock.patch.object(campaign, "_fsync_directory"):
                result = campaign._monitor_nfs_fuzzer(
                    proc, args, 0.0, state=state,
                    base_total=0.0, base_invocation=0.0)
            self.assertEqual(result, "exited")
            self.assertEqual(state["total_fuzz_sec"], 15.0)
            self.assertEqual(state["last_invocation_fuzz_sec"], 15.0)
            self.assertEqual(state["last_segment_elapsed_sec"], 15.0)
            self.assertEqual(state["last_segment_stopped_at"], 0.0)
            saved = campaign.common._load_campaign_state(temp)
            self.assertEqual(saved["total_fuzz_sec"], 15.0)

    def test_monitor_does_not_checkpoint_before_started(self):
        with tempfile.TemporaryDirectory() as temp:
            proc = self._proc()
            polls = iter([None, None, 0])
            proc.poll.side_effect = lambda: next(polls, 0)
            args = _args(temp, hard_mount_age_sec=100.0,
                         stall_timeout_sec=420.0)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            clock = [0.0]

            def fake_sleep(seconds):
                clock[0] += 15.0

            with mock.patch.object(
                    campaign.time, "monotonic",
                    side_effect=lambda: clock[0]), \
                    mock.patch.object(
                        campaign.time, "sleep", side_effect=fake_sleep), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=False), \
                    mock.patch.object(
                        campaign, "_fast_health",
                        return_value=(True, [])):
                result = campaign._monitor_nfs_fuzzer(
                    proc, args, 0.0, state=state)
            self.assertEqual(result, "exited")
            self.assertEqual(state["total_fuzz_sec"], 0.0)
            self.assertFalse(os.path.exists(
                campaign.common._state_path(temp)))

    def test_monitor_checkpoint_failure_does_not_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            started_at = 1000.0
            with open(os.path.join(temp, "fuzzer_started.json"), "w",
                      encoding="utf-8") as handle:
                json.dump({"pid": 123, "started_at": started_at}, handle)
            proc = self._proc()
            polls = iter([None, None, None, None, 0])
            proc.poll.side_effect = lambda: next(polls, 0)
            args = _args(temp, hard_mount_age_sec=100.0,
                         fuzz_checkpoint_interval_sec=10.0)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            clock = [0.0]

            def fake_sleep(seconds):
                clock[0] += 15.0

            with mock.patch.object(
                    campaign.time, "monotonic",
                    side_effect=lambda: clock[0]), \
                    mock.patch.object(
                        campaign.time, "time",
                        return_value=started_at + 15.0), \
                    mock.patch.object(
                        campaign.time, "sleep", side_effect=fake_sleep), \
                    mock.patch.object(
                        campaign.common, "_fuzzer_started",
                        return_value=True), \
                    mock.patch.object(
                        campaign, "_file_signature",
                        return_value=(1, 1)), \
                    mock.patch.object(
                        campaign, "_fast_health",
                        return_value=(True, [])), \
                    mock.patch.object(
                        campaign, "_write_fuzz_checkpoint",
                        side_effect=OSError("disk full")) as checkpoint, \
                    mock.patch.object(campaign, "log") as log_mock:
                result = campaign._monitor_nfs_fuzzer(
                    proc, args, 0.0, state=state)
            self.assertEqual(result, "exited")
            checkpoint.assert_called()
            self.assertTrue(any(
                "checkpoint write failed" in str(call.args[0])
                for call in log_mock.call_args_list))

    def test_stall_when_no_new_round(self):
        proc = self._proc()
        args = _args("/tmp", hard_mount_age_sec=3720.0,
                     stall_timeout_sec=420.0)
        clock = [0.0]

        def tick():
            clock[0] += 500.0
            return clock[0]

        with mock.patch.object(campaign.time, "monotonic", side_effect=tick), \
                mock.patch.object(campaign.common, "_fuzzer_started",
                                  return_value=True), \
                mock.patch.object(campaign, "_file_signature",
                                  return_value=(1, 1)), \
                mock.patch.object(campaign, "_fast_health",
                                  return_value=(True, [])):
            result = campaign._monitor_nfs_fuzzer(proc, args, 0.0)
        self.assertEqual(result, "stalled")

    def test_exited_process_wins(self):
        proc = self._proc()
        proc.poll.return_value = 0
        args = _args("/tmp", stall_timeout_sec=0)
        with mock.patch.object(campaign, "_fast_health",
                               return_value=(False, [])):
            result = campaign._monitor_nfs_fuzzer(proc, args, 0.0)
        self.assertEqual(result, "exited")


if __name__ == "__main__":
    unittest.main()
