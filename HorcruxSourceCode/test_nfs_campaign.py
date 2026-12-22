import contextlib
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
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "nfs", "--collect-feedback",
                    "--trace-bin", "/tmp/trace",
                    "--server-cov-bin", "/tmp/cov",
                    "--server-cov-socket", "/tmp/override.sock"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_start_daemon_helper_uses_campaign_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            proc = mock.Mock(pid=99)
            with mock.patch.object(
                    campaign.servercov, "launch_campaign_daemon",
                    return_value=(proc, {"enabled_handles": 100})) as launch:
                daemon = campaign._start_server_cov_daemon(
                    args, {"server_cov_bin": "/tmp/cov"})
            self.assertEqual(daemon["proc"], proc)
            self.assertEqual(
                daemon["socket_path"],
                campaign._server_cov_daemon_paths(args)[0])
            self.assertEqual(launch.call_args.args[0], "/tmp/cov")
            with mock.patch.object(
                    campaign.servercov, "stop_campaign_daemon",
                    return_value=True) as stop:
                campaign._stop_server_cov_daemon(daemon)
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[1], daemon["socket_path"])
            with mock.patch.object(
                    campaign.servercov, "stop_campaign_daemon",
                    return_value=False):
                with self.assertRaises(RuntimeError):
                    campaign._stop_server_cov_daemon(daemon)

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
    def setUp(self):
        self._start_cov = mock.patch.object(
            campaign, "_start_server_cov_daemon",
            return_value={
                "proc": mock.Mock(pid=456),
                "socket_path": "/tmp/server_cov.sock",
                "ready_path": "/tmp/server_cov.ready",
                "pid_path": "/tmp/server_cov.pid",
            })
        self._stop_cov = mock.patch.object(
            campaign, "_stop_server_cov_daemon")
        self.start_cov = self._start_cov.start()
        self.stop_cov = self._stop_cov.start()
        self.addCleanup(self._start_cov.stop)
        self.addCleanup(self._stop_cov.stop)

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_runs_one_segment_without_remount(self, _resume_ready):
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
                        return_value=proc) as popen, \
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
            self.assertEqual(self.start_cov.call_count, 1)
            self.assertEqual(self.stop_cov.call_count, 1)
            command = popen.call_args.args[0]
            index = command.index("--server-cov-socket")
            self.assertEqual(
                command[index + 1], "/tmp/server_cov.sock")

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_soft_remounts_after_previous_mount_failure(
            self, _resume_ready):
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

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_reconciles_checkpoint_without_double_count(
            self, _resume_ready):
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


class NfsStartupRecoveryTest(unittest.TestCase):
    def _args(self, temp, total_fuzz_sec=1, **overrides):
        args = campaign._parse_args([
            "--run-dir", temp,
            "--mounts", "/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC",
            "--fuzzer-config", __file__,
            "--setup-path", __file__,
            "--total-fuzz-sec", str(total_fuzz_sec),
            "--allow-missing-guidance",
        ])
        args.initial_setup = False
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def _run_main(self, args, summaries, outcomes, *, recovery=None):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 123
        proc.returncode = None
        lock = mock.Mock()
        remaining = iter(outcomes)

        def fake_monitor(*_unused_args, **_unused_kwargs):
            outcome, returncode = next(remaining)
            proc.returncode = returncode
            return outcome

        if recovery is None:
            recovery = mock.Mock(return_value=True)
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(campaign.os, "name", "posix"))
            stack.enter_context(
                mock.patch.object(campaign.os, "geteuid", create=True,
                                  return_value=0))
            stack.enter_context(
                mock.patch.object(campaign, "_parse_args",
                                  return_value=args))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_install_signal_handlers",
                    return_value={}))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_restore_signal_handlers"))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_acquire_lock",
                    return_value=lock))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_load_fuzzer_config",
                    return_value={
                        "fuzzer": "/tmp/dfsFuzzer.py", "args": [],
                        "restore_cmd": "bash restore_nfs.sh",
                        "restore_conf": "", "restore_timeout": 600.0,
                        "dfs_type": "nfs", "top_marker": None,
                        "server_cov_bin": "/tmp/cov",
                        "trace_bin": "/tmp/trace",
                    }))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_recovery_source_available",
                    return_value=True))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_start_server_cov_daemon",
                    return_value={
                        "proc": mock.Mock(pid=456),
                        "socket_path": "/tmp/server_cov.sock",
                        "ready_path": "/tmp/server_cov.ready",
                        "pid_path": "/tmp/server_cov.pid",
                    }))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_stop_server_cov_daemon"))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_check_nfs", return_value=(True, [])))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_fast_health", return_value=(True, [])))
            remount = stack.enter_context(
                mock.patch.object(campaign, "_remount_nfs"))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_resume_ready",
                    return_value=False))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_read_summary",
                    side_effect=summaries))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_feedback_bug_count",
                    return_value=None))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_read_guidance",
                    return_value=None))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_fuzzer_command",
                    return_value=["fuzzer"]))
            stack.enter_context(
                mock.patch.object(
                    campaign.subprocess, "Popen",
                    return_value=proc))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_monitor_nfs_fuzzer",
                    side_effect=fake_monitor))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_stop_fuzzer"))
            stack.enter_context(
                mock.patch.object(
                    campaign.common, "_fuzzer_started",
                    return_value=False))
            recover_mock = stack.enter_context(
                mock.patch.object(
                    campaign, "_perform_recovery",
                    side_effect=recovery))
            result = campaign.main([])
        return result, recover_mock, remount

    @staticmethod
    def _records(run_dir):
        records = []
        path = os.path.join(run_dir, "campaign", "campaign.jsonl")
        if not os.path.exists(path):
            return records
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                records.append(json.loads(line))
        return records

    def test_startup_inconsistency_schedules_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            os.makedirs(
                campaign.common._campaign_dir(temp), exist_ok=True)
            with open(os.path.join(temp, "startup_diff.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("stale export\n")
            calls = []

            def fake_recovery(parsed, state, _cfg, reason, segment):
                calls.append((reason, segment))
                campaign.common._clear_pending(parsed.run_dir)
                state["total_recoveries"] = int(
                    state.get("total_recoveries", 0) or 0) + 1
                return True

            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
                "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            normal = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 4, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            result, recover, remount = self._run_main(
                args,
                [{"bugs": 4}, failed, normal],
                [("exited", 2), ("exited", 0)],
                recovery=fake_recovery)
            self.assertEqual(result, 0)
            recover.assert_called_once()
            self.assertEqual(calls, [("startup_inconsistent", 1)])
            remount.assert_not_called()

            records = self._records(temp)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["action"], "recovery")
            self.assertEqual(records[0]["recovery_reason"],
                             "startup_inconsistent")
            self.assertFalse(records[0]["used_recovery"])
            self.assertEqual(records[0]["bugs"], 4)
            self.assertIn("startup_evidence", records[0])
            self.assertTrue(any(
                os.path.basename(entry.get("copy", "")) ==
                "startup_diff.txt"
                for entry in records[0]["startup_evidence"]["files"]))
            self.assertEqual(records[1]["action"], "normal_segment")
            self.assertTrue(records[1]["used_recovery"])
            self.assertEqual(records[1]["bugs"], 4)
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))
            state = campaign.common._load_campaign_state(temp)
            self.assertEqual(state["total_recoveries"], 1)
            self.assertEqual(state["consecutive_failures"], 0)
            self.assertEqual(state["consecutive_streak"], 0)

    def test_dirty_startup_does_not_trigger_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            summary = {
                "startup_ok": False, "startup_allowed": True,
                "startup_dirty_continued": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 0, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            recovery = mock.Mock(
                side_effect=AssertionError("unexpected recovery"))
            result, recover, _remount = self._run_main(
                args, [{}, summary], [("exited", 0)],
                recovery=recovery)
            self.assertEqual(result, 0)
            recover.assert_not_called()
            records = self._records(temp)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["action"], "normal_segment")
            self.assertNotIn("startup_evidence", records[0])
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))

    def test_startup_failure_after_recovery_counts_until_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(
                temp, total_fuzz_sec=0, max_recovery_failures=3)
            campaign.common._write_pending(
                temp, "startup_inconsistent", segment=1)
            calls = []

            def fake_recovery(parsed, _state, _cfg, reason, _segment):
                calls.append(reason)
                campaign.common._clear_pending(parsed.run_dir)
                return True

            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
                "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            result, _recover, _remount = self._run_main(
                args, [failed, failed, failed, failed],
                [("exited", 2), ("exited", 2), ("exited", 2)],
                recovery=fake_recovery)
            self.assertEqual(result, 6)
            self.assertEqual(calls, [
                "startup_inconsistent", "recovery_startup",
                "recovery_startup"])
            records = self._records(temp)
            self.assertEqual(len(records), 3)
            for record in records:
                self.assertEqual(record["action"], "recovery")
                self.assertEqual(record["recovery_reason"],
                                 "startup_inconsistent")
                self.assertTrue(record["used_recovery"])
            state = campaign.common._load_campaign_state(temp)
            self.assertEqual(state["consecutive_failures"], 3)
            self.assertEqual(state["consecutive_streak"], 3)
            pending = campaign.common._read_pending(temp)
            self.assertIsNotNone(pending)
            self.assertEqual(pending["reason"], "recovery_startup")

    def test_collector_failure_keeps_priority_over_startup_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
                "trace_ready_failures": 1,
                "server_cov_ready_failures": 0,
            }
            recovery = mock.Mock(
                side_effect=AssertionError("unexpected recovery"))
            result, recover, _remount = self._run_main(
                args, [{}, failed], [("exited", 2)],
                recovery=recovery)
            self.assertEqual(result, 6)
            recover.assert_not_called()
            records = self._records(temp)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["action"], "stop")
            self.assertEqual(records[0]["recovery_reason"],
                             "collector_failure")
            self.assertIn("startup_evidence", records[0])
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))

    def test_other_fuzzer_failure_stops_with_status_6(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "interrupted", "elapsed_sec": 0.5,
                "bugs": 0, "trace_ready_failures": 0,
                "server_cov_ready_failures": 0,
            }
            recovery = mock.Mock(
                side_effect=AssertionError("unexpected recovery"))
            result, recover, _remount = self._run_main(
                args, [{}, summary], [("exited", 2)],
                recovery=recovery)
            self.assertEqual(result, 6)
            recover.assert_not_called()
            records = self._records(temp)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["action"], "stop")
            self.assertEqual(records[0]["recovery_reason"],
                             "fuzzer_failure")
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))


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
