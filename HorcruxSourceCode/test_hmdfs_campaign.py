import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

import run_hmdfs_campaign as campaign

SAMPLE_CIDS = (
    "74cb462516cfffbafa9415c440ebfe7d60658c7b277dfc72ca03ac7c442791e9;"
    "edd5a2a95088dcc63f877562053c4cd8eda99290f867caf2fd80e269f19815f9;"
    "ab44c6adae414c8a0ec5e045488beff07fb95e7b11a9395d82263c088d44fa4a"
)


def _args(temp, **overrides):
    values = dict(
        run_dir=temp,
        feedback_dir="",
        mounts=[
            "/mnt/hmdfs/100/non_account",
            "/mnt/hmdfs/101/non_account",
            "/mnt/hmdfs/102/non_account",
        ],
        setup_sources=[
            "/data/service/el2/100/non_account",
            "/data/service/el2/101/non_account",
            "/data/service/el2/102/non_account",
        ],
        setup_caches=[
            "/var/cache/hmdfs/100",
            "/var/cache/hmdfs/101",
            "/var/cache/hmdfs/102",
        ],
        setup_baselines=[
            "/home/baseline/hmdfs/100",
            "/home/baseline/hmdfs/101",
            "/home/baseline/hmdfs/102",
        ],
        setup_agent_logs=[
            "/var/log/hmdfs/agent0.log",
            "/var/log/hmdfs/agent1.log",
            "/var/log/hmdfs/agent2.log",
        ],
        setup_agent_bin="/home/HorcruxSourceCode/hmdfs_agent_local3",
        setup_agent_pattern="hmdfs_agent_local3",
        setup_cids=SAMPLE_CIDS,
        setup_cid_list=SAMPLE_CIDS.split(";"),
        setup_init_ip="127.0.0.1",
        setup_base_port=12345,
        top_marker="merge_view",
        recovery_seed_sources=None,
        initial_seed_sources=None,
        max_remount_failures=1,
        setup_path=os.path.join(temp, "setup_hmdfs.py"),
        setup_timeout_sec=10.0,
        agent_stagger_sec=3.0,
        agent_exit_timeout_sec=10.0,
        mount_timeout_sec=30.0,
        umount_timeout_sec=30.0,
        rsync_timeout_sec=60.0,
        verify_timeout_sec=45.0,
        peer_settle_sec=3.0,
        hard_mount_age_sec=720.0,
        stall_timeout_sec=480.0,
        health_interval_sec=5.0,
        fuzz_checkpoint_interval_sec=10.0,
        allow_lazy_umount=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class HmdfsConfigTest(unittest.TestCase):
    def test_load_config_requires_hmdfs_and_trace_and_dag_for_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()

            # Missing --trace-bin
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "hmdfs", "--collect-feedback"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

            # Wrong dfs type
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "nfs", "--collect-feedback",
                    "--trace-bin", "/tmp/trace"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

            # --feedback-keep summary without --dag-bin
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "hmdfs", "--collect-feedback",
                    "--feedback-keep", "summary",
                    "--trace-bin", "/tmp/trace"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

            # Valid config
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "hmdfs", "--collect-feedback",
                    "--feedback-keep", "summary",
                    "--dag-bin", "/tmp/dag",
                    "--trace-bin", "/tmp/trace"]}, handle)
            config = campaign._load_fuzzer_config(path)
            self.assertEqual(config["dfs_type"], "hmdfs")
            self.assertEqual(config["trace_bin"], "/tmp/trace")
            self.assertEqual(config["dag_bin"], "/tmp/dag")

            # Reserved option rejected
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "hmdfs", "--collect-feedback",
                    "--trace-bin", "/tmp/trace",
                    "--run-dir", "/tmp/override"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_parse_defaults(self):
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/mnt/hmdfs/100/non_account",
            "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
            "--setup-cids", SAMPLE_CIDS,
            "--fuzzer-config", __file__,
            "--setup-path", __file__,
        ])
        self.assertEqual(args.top_marker, "merge_view")
        self.assertEqual(args.segment_sec, 600)
        self.assertEqual(args.hard_mount_age_sec, 720.0)
        self.assertEqual(args.stall_timeout_sec, 480.0)
        self.assertEqual(args.fuzz_checkpoint_interval_sec, 10.0)
        self.assertEqual(args.verify_timeout_sec, 45.0)
        self.assertEqual(args.peer_settle_sec, 3.0)
        self.assertEqual(args.setup_base_port, 12345)
        self.assertEqual(args.setup_init_ip, "127.0.0.1")

    def test_parse_rejects_bad_durations_and_local3(self):
        base = [
            "--run-dir", os.getcwd(),
            "--mounts", "/mnt/hmdfs/100/non_account",
            "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
            "--setup-cids", SAMPLE_CIDS,
            "--fuzzer-config", __file__,
            "--setup-path", __file__,
        ]
        bad_extras = [
            ["--fuzz-checkpoint-interval-sec", "-1"],
            ["--fuzz-checkpoint-interval-sec", "nan"],
            ["--segment-sec", "1e400h"],
            ["--total-fuzz-sec", "infh"],
            ["--segment-sec", "12m"],
            ["--setup-agent-bin", "/home/hmdfs_agent"],
            ["--setup-agent-pattern", "hmdfs_agent"],
            ["--setup-agent-pattern", "hmdfs_agent_local3 extra"],
            ["--setup-base-port", "65534"],
            ["--stop-grace-sec", "-1"],
            ["--term-grace-sec", "nan"],
            ["--setup-agent-logs", "/var/cache/hmdfs/100/a0.log",
             "/var/log/hmdfs/agent1.log", "/var/log/hmdfs/agent2.log"],
            ["--feedback-dir", "/mnt/hmdfs/100/non_account/fb"],
            ["--feedback-dir", "/var/cache/hmdfs/100/fb"],
        ]
        for extra in bad_extras:
            with self.subTest(extra=extra):
                with io.StringIO() as stderr, redirect_stderr(stderr):
                    with self.assertRaises(SystemExit):
                        campaign._parse_args(base + extra)


class HmdfsRecoveryAndCheckpointTest(unittest.TestCase):
    def test_recovery_runs_restore_then_wait_settle_check(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            config = {"restore_cmd": "bash restore_hmdfs.sh"}
            events = []

            def fake_restore(_parsed, _cfg):
                events.append("restore")

            def fake_setup(_parsed, **kwargs):
                events.append(("setup", kwargs.get("remount"),
                               kwargs.get("check"), kwargs.get("wait"),
                               kwargs.get("settle")))

            with mock.patch.object(
                    campaign.common, "_run_fuzzer_restore",
                    side_effect=fake_restore), \
                    mock.patch.object(
                        campaign, "_run_setup", side_effect=fake_setup), \
                    mock.patch.object(
                        campaign, "_check_hmdfs", return_value=(True, [])):
                self.assertTrue(campaign._perform_recovery(
                    args, state, config, "stalled", 3))
            self.assertEqual(events, [
                "restore",
                ("setup", None, True, True, True),
            ])
            self.assertFalse(os.path.exists(
                campaign.common._pending_path(temp)))
            self.assertEqual(state["total_recoveries"], 1)

    def test_recovery_prefers_recovery_seed_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp, recovery_seed_sources=["/s0", "/s1", "/s2"])
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            with mock.patch.object(campaign, "_run_setup") as setup, \
                    mock.patch.object(
                        campaign.common, "_run_fuzzer_restore") as restore, \
                    mock.patch.object(
                        campaign, "_check_hmdfs", return_value=(True, [])):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {"restore_cmd": "bash restore_hmdfs.sh"},
                    "bug", 1))
            setup.assert_called_once()
            self.assertEqual(setup.call_args.kwargs["seed_sources"],
                             ["/s0", "/s1", "/s2"])
            self.assertTrue(setup.call_args.kwargs["remount"])
            restore.assert_not_called()

    def test_checkpoint_is_monotonic_and_clamped(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp, hard_mount_age_sec=720.0)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            campaign._write_fuzz_checkpoint(args, state, 100.0, 20.0, 50.0)
            self.assertEqual(state["total_fuzz_sec"], 150.0)
            self.assertEqual(state["last_segment_elapsed_sec"], 50.0)
            # Clock jump backwards must not shrink checkpointed time.
            campaign._write_fuzz_checkpoint(args, state, 100.0, 20.0, 30.0)
            self.assertEqual(state["total_fuzz_sec"], 150.0)
            # Clamped to hard_mount_age_sec.
            campaign._write_fuzz_checkpoint(args, state, 100.0, 20.0, 999.0)
            self.assertEqual(state["total_fuzz_sec"], 820.0)

    def test_collector_failures_checks_trace_only(self):
        self.assertEqual(
            campaign._collector_failures({"trace_ready_failures": 2}), 2)
        self.assertEqual(
            campaign._collector_failures({"server_cov_ready_failures": 5}), 0)


class HmdfsMainTest(unittest.TestCase):
    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_runs_one_segment_without_remount(self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            fuzzer_cfg = os.path.join(temp, "fuzzer.json")
            with open(fuzzer_cfg, "w", encoding="utf-8") as handle:
                json.dump({
                    "fuzzer": fuzzer,
                    "args": [
                        "--dfs-type", "hmdfs",
                        "--top-marker", "merge_view",
                        "--restore-cmd", "bash restore_hmdfs.sh",
                        "--collect-feedback",
                        "--trace-bin", "/tmp/trace",
                    ],
                }, handle)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            proc = mock.Mock(returncode=0)
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 2.0,
                "bugs": 0,
            }
            lock_mock = mock.Mock()
            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=lock_mock), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_run_setup") as setup_call, \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=proc) as popen_call, \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      return_value=summary):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            setup_call.assert_not_called()
            launched_cmd = popen_call.call_args.args[0]
            self.assertNotIn("--server-cov-socket", launched_cmd)
            self.assertIn("--top-marker", launched_cmd)
            self.assertIn("merge_view", launched_cmd)

    def _make_fuzzer_cfg(self, temp):
        fuzzer = os.path.join(temp, "dfsFuzzer.py")
        open(fuzzer, "w", encoding="utf-8").close()
        fuzzer_cfg = os.path.join(temp, "fuzzer.json")
        with open(fuzzer_cfg, "w", encoding="utf-8") as handle:
            json.dump({
                "fuzzer": fuzzer,
                "args": [
                    "--dfs-type", "hmdfs",
                    "--top-marker", "merge_view",
                    "--restore-cmd", "bash restore_hmdfs.sh",
                    "--collect-feedback",
                    "--trace-bin", "/tmp/trace",
                ],
            }, handle)
        return fuzzer_cfg

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_startup_refusal_schedules_recovery_and_preserves_evidence(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            with open(os.path.join(temp, "startup_diff.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("mismatch\n")
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            procs = [mock.Mock(returncode=2), mock.Mock(returncode=0)]
            summaries = [
                {
                    "startup_ok": False,
                    "startup_allowed": False,
                    "elapsed_sec": 0.5,
                    "bugs": 0,
                },
                {
                    "startup_ok": True,
                    "startup_allowed": True,
                    "stop_reason": "duration",
                    "elapsed_sec": 2.0,
                    "bugs": 0,
                },
            ]
            recovered = []

            def fake_recovery(parsed, state, cfg, reason, seg):
                recovered.append((reason, seg))
                campaign.common._clear_pending(parsed.run_dir)
                return True

            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_perform_recovery",
                                      side_effect=fake_recovery), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      side_effect=procs), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summaries[0],
                                                   summaries[1]]):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            self.assertEqual(recovered, [("startup_inconsistent", 1)])
            self.assertTrue(os.path.isfile(os.path.join(
                temp, "campaign", "recovery", "startup-000001",
                "startup_diff.txt")))

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_stops_on_collector_failure(self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "10m",
                "--allow-missing-guidance",
            ])
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 5.0,
                "bugs": 0,
                "trace_ready_failures": 1,
            }
            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summary]):
                rc = campaign.main([])
            self.assertEqual(rc, 6)

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_soft_remounts_after_single_mount_failure(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            summaries = [
                {
                    "startup_ok": True,
                    "startup_allowed": True,
                    "stop_reason": "oracle_errors",
                    "elapsed_sec": 0.2,
                    "bugs": 0,
                },
                {
                    "startup_ok": True,
                    "startup_allowed": True,
                    "stop_reason": "duration",
                    "elapsed_sec": 2.0,
                    "bugs": 0,
                },
            ]
            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_remount_hmdfs") as remount, \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      side_effect=[mock.Mock(returncode=0),
                                                   mock.Mock(returncode=0)]), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summaries[0],
                                                   summaries[1]]):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            remount.assert_called_once()

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_reconciles_checkpoint_without_double_count(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["total_fuzz_sec"] = 50.0
            campaign.common._write_campaign_state(temp, state)
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "52",
                "--allow-missing-guidance",
            ])
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 1.0,
                "bugs": 0,
            }

            def fake_monitor(_proc, _args, _start, *, state, base_total,
                             base_invocation):
                state["total_fuzz_sec"] = base_total + 2.0
                state["last_invocation_fuzz_sec"] = base_invocation + 2.0
                state["last_segment_elapsed_sec"] = 2.0
                return "exited"

            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      side_effect=fake_monitor), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summary]):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            loaded = campaign.common._load_campaign_state(temp)
            self.assertEqual(loaded["total_fuzz_sec"], 52.0)
            self.assertEqual(loaded["last_invocation_fuzz_sec"], 2.0)

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_stops_on_new_bug_when_bug_recovery_disabled(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "10m",
                "--no-recover-on-bug",
                "--allow-missing-guidance",
            ])
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 2.0,
                "bugs": 1,
            }
            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summary]):
                rc = campaign.main([])
            self.assertEqual(rc, 3)

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_runs_pending_recovery_before_checking_mounts(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            campaign.common._write_pending(temp, "stalled", segment=1)
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 2.0,
                "bugs": 0,
            }
            recovered = []

            def fake_recovery(parsed, _state, _cfg, reason, seg):
                recovered.append((reason, seg))
                campaign.common._clear_pending(parsed.run_dir)
                return True

            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(False, ["unmounted"])) as check_call, \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_perform_recovery",
                                      side_effect=fake_recovery), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summary]):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            self.assertEqual(recovered, [("stalled", 1)])
            check_call.assert_not_called()

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_stops_on_guidance_regression(self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "10m",
            ])
            prev_guidance = {
                "iteration": 10, "max_period": 50.0,
                "last_confirm_period": 20.0, "update_count": 3,
                "last_update_iteration": 9, "baseline_dirty": False,
                "baseline_dirty_since_iteration": -1,
                "weights": {"r": {"p": 2}}, "nondefault_weights": 1,
            }
            regressed_guidance = dict(prev_guidance, update_count=1)
            summary = {
                "startup_ok": True,
                "startup_allowed": True,
                "stop_reason": "duration",
                "elapsed_sec": 2.0,
                "bugs": 0,
            }
            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign.common, "_read_guidance",
                                      side_effect=[prev_guidance,
                                                   regressed_guidance]), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summary]):
                rc = campaign.main([])
            self.assertEqual(rc, 6)

    @mock.patch.object(campaign.common, "_resume_ready", return_value=False)
    def test_main_escalates_repeated_mount_failure_to_recovery(
            self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            state["consecutive_mount_failures"] = 1
            campaign.common._write_campaign_state(temp, state)
            fuzzer_cfg = self._make_fuzzer_cfg(temp)
            args = campaign._parse_args([
                "--run-dir", temp,
                "--mounts", "/mnt/hmdfs/100/non_account",
                "/mnt/hmdfs/101/non_account", "/mnt/hmdfs/102/non_account",
                "--setup-cids", SAMPLE_CIDS,
                "--fuzzer-config", fuzzer_cfg,
                "--setup-path", __file__,
                "--total-fuzz-sec", "1",
                "--allow-missing-guidance",
            ])
            summaries = [
                {
                    "startup_ok": True, "startup_allowed": True,
                    "stop_reason": "oracle_errors", "elapsed_sec": 0.2,
                    "bugs": 0,
                },
                {
                    "startup_ok": True, "startup_allowed": True,
                    "stop_reason": "duration", "elapsed_sec": 2.0,
                    "bugs": 0,
                },
            ]
            recovered = []

            def fake_recovery(parsed, _state, _cfg, reason, seg):
                recovered.append((reason, seg))
                campaign.common._clear_pending(parsed.run_dir)
                return True

            with mock.patch.object(campaign, "_parse_args", return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid",
                                      return_value=0, create=True), \
                    mock.patch.object(campaign.common, "_acquire_lock",
                                      return_value=mock.Mock()), \
                    mock.patch.object(campaign.common,
                                      "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign.common,
                                      "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_check_hmdfs",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_fast_health",
                                      return_value=(True, [])), \
                    mock.patch.object(campaign, "_remount_hmdfs"), \
                    mock.patch.object(campaign, "_perform_recovery",
                                      side_effect=fake_recovery), \
                    mock.patch.object(campaign.subprocess, "Popen",
                                      side_effect=[mock.Mock(returncode=0),
                                                   mock.Mock(returncode=0)]), \
                    mock.patch.object(campaign, "_monitor_hmdfs_fuzzer",
                                      return_value="exited"), \
                    mock.patch.object(campaign.common, "_stop_fuzzer"), \
                    mock.patch.object(campaign.common, "_read_summary",
                                      side_effect=[None, summaries[0],
                                                   summaries[1]]):
                rc = campaign.main([])
            self.assertEqual(rc, 0)
            self.assertEqual(recovered, [("oracle_errors", 1)])


class HmdfsMonitorTest(unittest.TestCase):
    def test_monitor_detects_unhealthy_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp, fuzz_checkpoint_interval_sec=5.0,
                         health_interval_sec=1.0, hard_mount_age_sec=100.0)
            state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
            with open(campaign.common._started_marker_path(temp), "w",
                      encoding="utf-8") as handle:
                json.dump({"started_at": 1000.0}, handle)
            proc = mock.Mock()
            proc.poll.return_value = None
            clock_vals = iter([0.0, 6.0, 7.0, 7.0])
            health_vals = iter([(True, []), (False, ["agent gone"])])
            with mock.patch.object(campaign.time, "monotonic",
                                   side_effect=lambda: next(clock_vals)), \
                    mock.patch.object(campaign.time, "time",
                                      return_value=1012.0), \
                    mock.patch.object(campaign.time, "sleep"), \
                    mock.patch.object(campaign, "_fast_health",
                                      side_effect=lambda _a: next(health_vals)):
                outcome = campaign._monitor_hmdfs_fuzzer(
                    proc, args, 0.0, state=state,
                    base_total=100.0, base_invocation=10.0)
            self.assertEqual(outcome, "unhealthy")
            self.assertEqual(state["total_fuzz_sec"], 112.0)
            self.assertEqual(state["last_segment_elapsed_sec"], 12.0)


if __name__ == "__main__":
    unittest.main()
