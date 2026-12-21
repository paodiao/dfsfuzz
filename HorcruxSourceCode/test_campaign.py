# -*- coding: utf-8 -*-
"""Tests for the segmented GlusterFS campaign runner."""
import contextlib
import hashlib
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import run_glusterfs_campaign as campaign
from commands_map import CommandMap
from guidance_state import save_guidance


def _args(run_dir):
    return SimpleNamespace(
        run_dir=run_dir,
        setup_path=os.path.join(run_dir, "setup.py"),
        setup_server="192.168.0.59",
        setup_volume="horcrux-test-volume",
        mounts=["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
        setup_fifos=["/root/a", "/root/b", "/root/c"],
        top_marker="test_dfs_fuzzer",
        initial_reset_ucov=False,
        initial_seed_source="",
        remount_timeout_sec=10,
        rebootstrap_timeout_sec=10,
    )


class CampaignConfigTest(unittest.TestCase):
    def test_valid_config(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "glusterfs", "--collect-feedback"]}, handle)
            config = campaign._load_fuzzer_config(path)
            self.assertEqual(config["fuzzer"], os.path.abspath(fuzzer))

    def test_requires_glusterfs(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "nfs", "--collect-feedback"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_rejects_reserved_option(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--collect-feedback", "--duration", "1m"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_rejects_horcrux_initial_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--collect-feedback", "--initial-tree", "horcrux"]}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_command_appends_segment_and_resume(self):
        config = {"fuzzer": "/tmp/fuzzer.py",
                  "args": ["--collect-feedback"]}
        command = campaign._fuzzer_command(
            config, run_dir="/run", mounts=["/mnt/a", "/mnt/b", "/mnt/c"],
            top_marker="top", segment_sec=360, feedback_dir="/fb",
            resume=True)
        self.assertIn("--mounts", command)
        self.assertIn(os.path.join("/mnt/a", "top"), command)
        self.assertIn("--duration", command)
        self.assertIn("360s", command)
        self.assertIn("--feedback-dir", command)
        self.assertIn("--resume-feedback", command)
        top_index = command.index("--top-marker")
        self.assertEqual(command[top_index + 1], "top")

    def test_command_appends_stop_on_bug_and_marker(self):
        config = {"fuzzer": "/tmp/fuzzer.py",
                  "args": ["--collect-feedback"]}
        command = campaign._fuzzer_command(
            config, run_dir="/run", mounts=["/mnt/a"], top_marker="top",
            segment_sec=360, feedback_dir="", resume=False,
            recover_on_bug=True, stop_marker="/run/campaign/pending.json")
        index = command.index("--stop-on-bug")
        self.assertEqual(command[index + 1:index + 3],
                         ["--stop-marker", "/run/campaign/pending.json"])

    def test_config_keeps_restore_command(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            conf = os.path.join(temp, "restore.conf")
            open(fuzzer, "w", encoding="utf-8").close()
            open(conf, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "glusterfs", "--collect-feedback",
                    "--restore-cmd", "  bash restore.sh  ",
                    "--restore-conf", conf]}, handle)
            config = campaign._load_fuzzer_config(path)
            self.assertEqual(config["restore_cmd"], "bash restore.sh")
            self.assertEqual(config["restore_conf"], os.path.abspath(conf))

    def test_config_resolves_relative_restore_conf(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            conf = os.path.join(temp, "restore.conf")
            open(fuzzer, "w", encoding="utf-8").close()
            open(conf, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "glusterfs", "--collect-feedback",
                    "--restore-cmd", "bash restore.sh",
                    "--restore-conf", "restore.conf"]}, handle)
            cwd = os.getcwd()
            try:
                os.chdir(temp)
                config = campaign._load_fuzzer_config(path)
            finally:
                os.chdir(cwd)
            self.assertTrue(os.path.isabs(config["restore_conf"]))
            self.assertEqual(config["restore_conf"], os.path.abspath(conf))

    def test_config_rejects_missing_restore_conf(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "glusterfs", "--collect-feedback",
                    "--restore-conf", os.path.join(temp, "missing.conf")]},
                    handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._load_fuzzer_config(path)

    def test_config_keeps_top_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "fuzzer.json")
            fuzzer = os.path.join(temp, "dfsFuzzer.py")
            open(fuzzer, "w", encoding="utf-8").close()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"fuzzer": fuzzer, "args": [
                    "--dfs-type", "glusterfs", "--collect-feedback",
                    "--top-marker", "custom"]}, handle)
            config = campaign._load_fuzzer_config(path)
            self.assertEqual(config["top_marker"], "custom")

    def test_total_duration_allows_zero(self):
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/a", "/b", "/c",
            "--setup-server", "192.168.0.59",
            "--fuzzer-config", __file__,
            "--total-sec", "0",
        ])
        self.assertEqual(args.total_sec, 0)
        self.assertEqual(args.segment_sec, 360)

    def test_total_fuzz_zero_clears_and_omitted_is_none(self):
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/a", "/b", "/c",
            "--setup-server", "192.168.0.59",
            "--fuzzer-config", __file__,
            "--total-fuzz-sec", "0",
        ])
        self.assertEqual(args.total_fuzz_sec, 0)
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/a", "/b", "/c",
            "--setup-server", "192.168.0.59",
            "--fuzzer-config", __file__,
        ])
        self.assertIsNone(args.total_fuzz_sec)

    def test_seed_sources_are_validated_as_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            args = campaign._parse_args([
                "--run-dir", os.getcwd(),
                "--mounts", "/a", "/b", "/c",
                "--setup-server", "192.168.0.59",
                "--fuzzer-config", __file__,
                "--recovery-seed-source", temp,
            ])
            self.assertEqual(args.recovery_seed_source, os.path.abspath(temp))
            with self.assertRaises(SystemExit):
                campaign._parse_args([
                    "--run-dir", os.getcwd(),
                    "--mounts", "/a", "/b", "/c",
                    "--setup-server", "192.168.0.59",
                    "--fuzzer-config", __file__,
                    "--recovery-seed-source", os.path.join(temp, "missing"),
                ])
            with self.assertRaises(SystemExit):
                campaign._parse_args([
                    "--run-dir", os.getcwd(),
                    "--mounts", "/a", "/b", "/c",
                    "--setup-server", "192.168.0.59",
                    "--fuzzer-config", __file__,
                    "--initial-rebootstrap",
                    "--initial-seed-source", os.path.join(temp, "missing"),
                ])


class CampaignStateTest(unittest.TestCase):
    def test_resume_state(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(campaign._resume_ready(temp))
            path = os.path.join(temp, "feedback_state.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"type":"meta"}\n')
            self.assertTrue(campaign._resume_ready(temp))

    def test_empty_resume_state_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "feedback_state.jsonl")
            open(path, "w", encoding="utf-8").close()
            with self.assertRaises(campaign.CampaignError):
                campaign._resume_ready(temp)

    def test_leftover_artifact_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with open(os.path.join(temp, "coverage.csv"), "w",
                      encoding="utf-8") as handle:
                handle.write("x\n")
            with self.assertRaises(campaign.CampaignError):
                campaign._resume_ready(temp)

    def test_read_guidance(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = SimpleNamespace(dfs_type="glusterfs",
                                   mounts=["/a", "/b", "/c"], seed=1,
                                   resume_feedback=True)
            command_map = CommandMap()
            command_map.increase_weight(
                command_map.temp_root_command_list[0],
                command_map.temp_parallel_command_list[0])
            save_guidance(
                campaign.guidance_path(temp), config=cfg, iteration=2,
                command_map=command_map, max_period=3.5,
                last_confirm_period=3.5, update_count=1,
                last_update_iteration=2, baseline_dirty=False,
                baseline_dirty_since_iteration=-1)
            data = campaign._read_guidance(temp)
            self.assertIsNotNone(data)
            self.assertEqual(data["max_period"], 3.5)
            self.assertGreaterEqual(data["nondefault_weights"], 1)
            self.assertTrue(data["weights"])

    def test_missing_guidance(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertIsNone(campaign._read_guidance(temp))

    def test_invalid_guidance_number_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with open(campaign.guidance_path(temp), "w",
                      encoding="utf-8") as handle:
                json.dump({"max_period": "not-a-number"}, handle)
            with self.assertRaises(campaign.CampaignError):
                campaign._read_guidance(temp)

    def test_weights_regressed_detects_value_drop(self):
        self.assertTrue(campaign._weights_regressed(
            {"root": {"parallel": 2}}, {"root": {}}))
        self.assertTrue(campaign._weights_regressed(
            {"root": {}}, {"root": {"parallel": 0}}))
        self.assertEqual(campaign._weights_regressed(
            {"root": {"parallel": 2}},
            {"root": {"parallel": 3, "other": 3}}), "")
        self.assertEqual(campaign._weights_regressed(
            {"root": {"parallel": 2}},
            {"root": {"parallel": 3}}), "")

    def test_startup_allowed(self):
        self.assertTrue(campaign._startup_allowed({}))
        self.assertTrue(campaign._startup_allowed({"startup_ok": True}))
        self.assertFalse(campaign._startup_allowed({"startup_ok": False}))
        self.assertTrue(campaign._startup_allowed({
            "startup_ok": False, "startup_allowed": True}))
        self.assertTrue(campaign._startup_allowed({
            "startup_ok": False, "startup_dirty_continued": True}))
        self.assertFalse(campaign._startup_allowed({
            "startup_ok": False, "startup_allowed": False,
            "startup_dirty_continued": True}))

    def test_initial_state_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(campaign._initial_run_state_exists(temp, temp))
            with open(campaign.guidance_path(temp), "w",
                      encoding="utf-8") as handle:
                handle.write("{}")
            self.assertTrue(campaign._initial_run_state_exists(temp, temp))
        with tempfile.TemporaryDirectory() as temp:
            with open(os.path.join(temp, "feedback_state.jsonl"), "w",
                      encoding="utf-8") as handle:
                handle.write('{"type":"meta"}\n')
            self.assertTrue(campaign._initial_run_state_exists(temp, temp))


class CampaignAsanTest(unittest.TestCase):
    def test_known_and_real(self):
        with tempfile.TemporaryDirectory() as temp:
            known = os.path.join(temp, "daemon-log.1")
            real = os.path.join(temp, "daemon-log.2")
            with open(known, "w", encoding="utf-8") as handle:
                handle.write("AddressSanitizer CHECK failed: "
                             "asan_poisoning.cc:37\n"
                             "__nptl_deallocate_tsd\n")
            with open(real, "w", encoding="utf-8") as handle:
                handle.write("ERROR: AddressSanitizer: heap-use-after-free\n")
            with mock.patch.object(campaign.glob, "glob",
                                   return_value=[known]), \
                    mock.patch.object(campaign.os.path, "getmtime",
                                      return_value=100):
                self.assertEqual(
                    campaign._classify_asan_since(0), "known")
            with mock.patch.object(campaign.glob, "glob",
                                   return_value=[real]), \
                    mock.patch.object(campaign.os.path, "getmtime",
                                      return_value=100):
                self.assertEqual(
                    campaign._classify_asan_since(0), "real")


class CampaignStartupEvidenceTest(unittest.TestCase):
    def test_preserve_startup_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            os.makedirs(os.path.join(temp, "campaign"))
            files = {
                "startup_diff.txt": "diff\n",
                "startup_diffs.json": '["diff"]\n',
                "summary.json": '{"startup_allowed": false}\n',
                os.path.join("campaign",
                             "segment-000007.fuzzer.log"): "log\n",
            }
            for relative, content in files.items():
                with open(os.path.join(temp, relative), "w",
                          encoding="utf-8") as handle:
                    handle.write(content)
            evidence = campaign._preserve_startup_evidence(temp, 7)
            self.assertNotIn("error", evidence)
            self.assertEqual(len(evidence["files"]), 4)
            out_dir = os.path.join(temp, "campaign", "recovery",
                                   "startup-000007")
            for entry in evidence["files"]:
                self.assertTrue(entry["copy"].startswith(out_dir))
                with open(entry["copy"], "rb") as handle:
                    data = handle.read()
                self.assertEqual(entry["size"], len(data))
                self.assertEqual(entry["sha256"],
                                 hashlib.sha256(data).hexdigest())

    def test_preserve_startup_evidence_copy_error_is_recorded(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "startup_diff.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("diff\n")
            with mock.patch.object(campaign.shutil, "copy2",
                                   side_effect=OSError("denied")):
                evidence = campaign._preserve_startup_evidence(temp, 8)
            self.assertEqual(len(evidence["files"]), 1)
            self.assertEqual(evidence["files"][0]["source"], path)
            self.assertIn("denied", evidence["files"][0]["error"])


class CampaignAsanWindowTest(unittest.TestCase):
    def test_old_log_skipped_by_wall_clock(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "daemon-log.1")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("AddressSanitizer CHECK failed: "
                             "asan_poisoning.cc:37\n"
                             "__nptl_deallocate_tsd\n")
            old = time.time() - 3600
            os.utime(path, (old, old))
            with mock.patch.object(campaign.glob, "glob",
                                   return_value=[path]):
                self.assertEqual(
                    campaign._classify_asan_since(time.time()), "none")
                self.assertEqual(
                    campaign._classify_asan_since(time.time() - 7200),
                    "known")

    def test_known_requires_both_markers(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "daemon-log.1")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("AddressSanitizer CHECK failed: "
                             "asan_poisoning.cc:37\n")
            with mock.patch.object(campaign.glob, "glob",
                                   return_value=[path]), \
                    mock.patch.object(campaign.os.path, "getmtime",
                                      return_value=100):
                self.assertEqual(
                    campaign._classify_asan_since(0), "real")

    def test_known_does_not_mask_other_check(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "daemon-log.1")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("AddressSanitizer CHECK failed: "
                             "asan_poisoning.cc:37\n"
                             "__nptl_deallocate_tsd\n"
                             "AddressSanitizer CHECK failed: "
                             "asan_descriptions.cc:80\n")
            with mock.patch.object(campaign.glob, "glob",
                                   return_value=[path]), \
                    mock.patch.object(campaign.os.path, "getmtime",
                                      return_value=100):
                self.assertEqual(
                    campaign._classify_asan_since(0), "real")


class CampaignMonitorTest(unittest.TestCase):
    def _proc(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 123
        return proc

    def test_hard_timeout_returns_without_signal(self):
        proc = self._proc()
        with mock.patch.object(campaign, "_mounts_healthy",
                               return_value=(True, {})), \
                mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], ["/a"], time.monotonic() - 1, 0.1, 0.01)
        self.assertEqual(result, "hard_timeout")
        killpg.assert_not_called()

    def test_unhealthy_returns_without_signal(self):
        proc = self._proc()
        with mock.patch.object(campaign, "_mounts_healthy",
                               return_value=(False, {})), \
                mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], ["/a"], time.monotonic(), 100, 0.01)
        self.assertEqual(result, "unhealthy")
        killpg.assert_not_called()

    def test_deadline_wins_after_slow_probe_even_if_unhealthy(self):
        proc = self._proc()
        clock = [100.0]

        def slow_probe(mounts, fifos):
            clock[0] += 20.0
            return False, {}

        with mock.patch.object(campaign.time, "monotonic",
                               side_effect=lambda: clock[0]), \
                mock.patch.object(campaign, "_mounts_healthy",
                                  side_effect=slow_probe):
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], ["/a"], 100.0, 10.0, 5.0)
        self.assertEqual(result, "hard_timeout")

    def test_probe_returning_exited_is_not_unhealthy(self):
        proc = self._proc()
        proc.poll.side_effect = [None, 0]
        with mock.patch.object(campaign, "_mounts_healthy",
                               return_value=(False, {})):
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], ["/a"], time.monotonic(), 100, 0.01)
        self.assertEqual(result, "exited")

    def test_fast_health_uses_fifo_and_mountinfo(self):
        mounts = ["/mnt/gfsA"]
        fifos = ["/root/a"]
        with mock.patch.object(
                campaign.setup, "fuse_processes_by_fifo",
                return_value={"/root/a": [101]}), \
                mock.patch.object(
                    campaign.setup, "mountinfo_exact",
                    return_value={"target": "/mnt/gfsA",
                                  "fstype": "fuse.glusterfs"}):
            healthy, pids = campaign._mounts_healthy(mounts, fifos)
        self.assertTrue(healthy)
        self.assertEqual(pids, {"/mnt/gfsA": [101]})

        with mock.patch.object(
                campaign.setup, "fuse_processes_by_fifo",
                return_value={}), \
                mock.patch.object(
                    campaign.setup, "mountinfo_exact",
                    return_value={"target": "/mnt/gfsA",
                                  "fstype": "fuse.glusterfs"}):
            healthy, _ = campaign._mounts_healthy(mounts, fifos)
        self.assertFalse(healthy)

        with mock.patch.object(
                campaign.setup, "fuse_processes_by_fifo",
                return_value={"/root/a": [101]}), \
                mock.patch.object(
                    campaign.setup, "mountinfo_exact",
                    return_value={"target": "/mnt/gfsA",
                                  "fstype": "ext4"}):
            healthy, _ = campaign._mounts_healthy(mounts, fifos)
        self.assertFalse(healthy)

    def test_stop_fuzzer_sends_one_sigint_urgent_profile(self):
        proc = self._proc()
        proc.wait.return_value = 0
        with mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            campaign._stop_fuzzer(proc, 30.0, 10.0, urgent=True)
        killpg.assert_called_once_with(123, campaign.signal.SIGINT)
        self.assertEqual(proc.wait.call_args.kwargs["timeout"], 10.0)

    def test_stop_fuzzer_normal_profile(self):
        proc = self._proc()
        proc.wait.return_value = 0
        with mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            campaign._stop_fuzzer(proc, 30.0, 10.0)
        killpg.assert_called_once_with(123, campaign.signal.SIGINT)
        self.assertEqual(proc.wait.call_args.kwargs["timeout"], 30.0)


class CampaignRecoveryTest(unittest.TestCase):
    def _args(self, temp, **overrides):
        values = dict(
            run_dir=temp,
            mounts=["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
            setup_fifos=["/root/a", "/root/b", "/root/c"],
            top_marker="test_dfs_fuzzer",
            recovery_seed_source="",
            initial_seed_source="",
            recover_reset_ucov="on-ucov-failure",
            recover_on_asan=True,
            recover_on_bug=True,
            recover_on_timeout=True,
            mount_failure_escalate_after=2,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def _state(self):
        state = dict(campaign.DEFAULT_CAMPAIGN_STATE)
        state["first_started_at"] = 1.0
        state["next_segment"] = 4
        return state

    def test_state_roundtrip_and_remaining(self):
        with tempfile.TemporaryDirectory() as temp:
            state = self._state()
            state["target_fuzz_sec"] = 100.0
            state["total_fuzz_sec"] = 40.0
            campaign._write_campaign_state(temp, state)
            loaded = campaign._load_campaign_state(temp)
            self.assertEqual(loaded["target_fuzz_sec"], 100.0)
            self.assertEqual(loaded["total_fuzz_sec"], 40.0)
            self.assertEqual(loaded["remaining_fuzz_sec"], 60.0)
            self.assertEqual(loaded["next_segment"], 4)

    def test_feedback_bug_count_tail(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "feedback_state.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"type":"meta"}\n')
                handle.write('{"type":"progress","executed":5,"bugs":2}\n')
                handle.write('{"type":"progress","executed":9,"bugs":4}\n')
                handle.write('{"type":"partial"')
            self.assertEqual(campaign._feedback_bug_count(temp), 4)
        with tempfile.TemporaryDirectory() as temp:
            self.assertIsNone(campaign._feedback_bug_count(temp))

    def test_marker_detects_lost_summary_bug(self):
        summary = {"bugs": 4, "elapsed_sec": 10}
        self.assertEqual(
            campaign._segment_bug_count(
                summary, {"reason": "bug"}, 4), (5, True))
        self.assertEqual(
            campaign._segment_bug_count(
                summary, {"reason": "remount_failure"}, 4), (4, False))
        self.assertEqual(
            campaign._segment_bug_count({}, {"reason": "bug"}, 9), (10, True))

    def test_missing_summary_elapsed_is_capped(self):
        self.assertEqual(
            campaign._segment_elapsed(
                {}, missing=True, wall_sec=530.0, segment_sec=360,
                hard_age_sec=510.0), 510.0)
        self.assertEqual(
            campaign._segment_elapsed(
                {}, missing=True, wall_sec=12.5, segment_sec=360,
                hard_age_sec=510.0), 12.5)
        self.assertEqual(
            campaign._segment_elapsed(
                {"elapsed_sec": 42}, missing=False, wall_sec=500,
                segment_sec=360, hard_age_sec=510.0), 42.0)

    def test_progress_uses_dag_and_coverage(self):
        state = self._state()
        summary = {
            "stop_reason": "duration",
            "dag_pair_hashes_total": 10,
            "dag_sched_total": 2,
            "coverage_cli_total": 20,
            "coverage_srv_total": 5,
        }
        self.assertTrue(campaign._segment_progress(
            summary, state, asan="none", new_bug=False,
            outcome="exited", returncode=0, segment_sec=360))
        state["last_dag_pairs"] = 10
        state["last_dag_sched"] = 2
        state["last_coverage_cli"] = 20
        state["last_coverage_srv"] = 5
        summary["stop_reason"] = "interrupted"
        self.assertFalse(campaign._segment_progress(
            summary, state, asan="none", new_bug=False,
            outcome="exited", returncode=0, segment_sec=360))
        summary["dag_pair_hashes_total"] = 11
        self.assertTrue(campaign._segment_progress(
            summary, state, asan="none", new_bug=False,
            outcome="exited", returncode=0, segment_sec=360))

    def test_recovery_reason_policy(self):
        args = self._args("/tmp", recover_on_asan=True, recover_on_bug=True,
                          recover_on_timeout=True)
        self.assertEqual(campaign._recovery_reason_for(
            "real", False, "exited", args), "asan_real")
        self.assertEqual(campaign._recovery_reason_for(
            "none", True, "exited", args), "bug")
        self.assertEqual(campaign._recovery_reason_for(
            "none", False, "hard_timeout", args), "hard_timeout")
        self.assertEqual(campaign._recovery_reason_for(
            "known", False, "exited", args), "")
        args.recover_on_asan = False
        args.recover_on_bug = False
        args.recover_on_timeout = False
        self.assertEqual(campaign._recovery_reason_for(
            "real", True, "hard_timeout", args), "")

    def test_mount_failure_and_unexpected_stop_classification(self):
        self.assertEqual(
            campaign._mount_failure_kind("unhealthy", {}), "unhealthy")
        self.assertEqual(
            campaign._mount_failure_kind(
                "exited", {"stop_reason": "oracle_errors"}),
            "oracle_errors")
        self.assertEqual(
            campaign._mount_failure_kind(
                "exited", {"stop_reason": "duration"}), "")
        self.assertEqual(
            campaign._unexpected_stop_reason(
                "exited", {"stop_reason": "interrupted"}, False),
            "interrupted")
        self.assertEqual(
            campaign._unexpected_stop_reason(
                "exited", {"stop_reason": "stop_on_bug"}, True), "")
        self.assertEqual(
            campaign._unexpected_stop_reason(
                "exited", {"stop_reason": "stop_on_bug"}, False),
            "stop_on_bug")
        self.assertEqual(
            campaign._unexpected_stop_reason(
                "unhealthy", {"stop_reason": "interrupted"}, False), "")

    def test_mount_failure_layered_counters(self):
        args = self._args("/tmp", mount_failure_escalate_after=2,
                          max_recovery_streak=10)
        state = self._state()
        count, escalate, limit = campaign._register_mount_failure(
            state, False, args)
        self.assertEqual((count, escalate, limit), (1, False, False))
        self.assertEqual(state["consecutive_mount_failures"], 1)
        self.assertEqual(state["consecutive_streak"], 1)
        count, escalate, limit = campaign._register_mount_failure(
            state, False, args)
        self.assertEqual((count, escalate, limit), (2, True, False))
        state["consecutive_streak"] = 9
        count, escalate, limit = campaign._register_mount_failure(
            state, False, args)
        self.assertTrue(limit)
        state["consecutive_streak"] = 5
        count, escalate, limit = campaign._register_mount_failure(
            state, True, args)
        self.assertEqual(state["consecutive_streak"], 0)
        self.assertFalse(limit)

    def test_started_marker_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(campaign._fuzzer_started(temp))
            path = campaign._started_marker_path(temp)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{}")
            self.assertTrue(campaign._fuzzer_started(temp))
            campaign._clear_started_marker(temp)
            self.assertFalse(campaign._fuzzer_started(temp))
            campaign._clear_started_marker(temp)

    def test_setup_log_ucov_error_detection(self):
        with tempfile.TemporaryDirectory() as temp:
            campaign_dir = os.path.join(temp, "campaign")
            os.makedirs(campaign_dir)
            path = os.path.join(campaign_dir, "setup-rebootstrap.log")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("+ python setup.py --rebootstrap\n"
                             "[setup-glusterfs] ucov preflight ok: libucov.so\n"
                             "[setup-glusterfs] server ucov ok: 1=2 areas\n")
            self.assertFalse(campaign._setup_log_has_ucov_error(temp))
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("[setup-glusterfs] ERROR: ucov pool not found\n")
            self.assertTrue(campaign._setup_log_has_ucov_error(temp))

    def test_recovery_source_seed(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp, recovery_seed_source="/seed")
            with mock.patch.object(campaign, "_run_setup") as run_setup, \
                    mock.patch.object(campaign, "_run_fuzzer_restore") as restore:
                campaign._run_recovery_restore(
                    args, {"restore_cmd": ""}, reset_ucov=False)
            run_setup.assert_called_once()
            self.assertEqual(run_setup.call_args.kwargs["seed_source"], "/seed")
            restore.assert_not_called()

    def test_recovery_source_fuzzer_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            config = {"restore_cmd": "bash restore.sh"}
            with mock.patch.object(campaign, "_run_setup") as run_setup, \
                    mock.patch.object(campaign, "_run_fuzzer_restore") as restore:
                campaign._run_recovery_restore(
                    args, config, reset_ucov=False)
            run_setup.assert_called_once()
            restore.assert_called_once_with(args, config)

    def test_recovery_source_fuzzer_restore_beats_initial_seed(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp, initial_seed_source="/initial")
            config = {"restore_cmd": "bash restore.sh"}
            with mock.patch.object(campaign, "_run_setup") as run_setup, \
                    mock.patch.object(campaign, "_run_fuzzer_restore") as restore:
                campaign._run_recovery_restore(
                    args, config, reset_ucov=False)
            self.assertNotIn("seed_source", run_setup.call_args.kwargs)
            restore.assert_called_once_with(args, config)

    def test_recovery_reset_always_uses_reset_first(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp, recover_reset_ucov="always")
            state = self._state()
            state["consecutive_mount_failures"] = 2
            with mock.patch.object(
                    campaign, "_run_recovery_restore") as recover, \
                    mock.patch.object(
                        campaign, "_mounts_healthy",
                        return_value=(True, {})):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {}, "bug", 4))
            recover.assert_called_once()
            self.assertTrue(recover.call_args.kwargs["reset_ucov"])
            self.assertEqual(state["coverage_epoch"], 2)
            self.assertEqual(state["consecutive_mount_failures"], 0)

    def test_recovery_success_keeps_failure_streak(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            state = self._state()
            state["consecutive_failures"] = 2
            with mock.patch.object(
                    campaign, "_run_recovery_restore"), \
                    mock.patch.object(
                        campaign, "_mounts_healthy",
                        return_value=(True, {})):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {}, "bug", 4))
            self.assertEqual(state["consecutive_failures"], 2)

    def test_clear_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "summary.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{}")
            campaign._clear_summary(temp)
            self.assertFalse(os.path.exists(path))
            campaign._clear_summary(temp)

    def test_recovery_reset_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            state = self._state()
            with mock.patch.object(
                    campaign, "_run_recovery_restore",
                    side_effect=[campaign.CampaignError("ucov pool stale"),
                                 None]) as recover, \
                    mock.patch.object(
                        campaign, "_setup_log_has_ucov_error",
                        return_value=True), \
                    mock.patch.object(
                        campaign, "_mounts_healthy",
                        return_value=(True, {})):
                self.assertTrue(campaign._perform_recovery(
                    args, state, {}, "bug", 4))
            self.assertEqual(recover.call_count, 2)
            self.assertFalse(recover.call_args_list[0].kwargs["reset_ucov"])
            self.assertTrue(recover.call_args_list[1].kwargs["reset_ucov"])
            self.assertFalse(os.path.exists(campaign._pending_path(temp)))
            self.assertEqual(state["total_recoveries"], 1)
            self.assertEqual(state["consecutive_failures"], 0)

    def test_recovery_failure_keeps_pending(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            state = self._state()
            with mock.patch.object(
                    campaign, "_run_recovery_restore",
                    side_effect=campaign.CampaignError("boom")):
                self.assertFalse(campaign._perform_recovery(
                    args, state, {}, "hard_timeout", 4))
            self.assertTrue(os.path.exists(campaign._pending_path(temp)))
            self.assertEqual(state["consecutive_failures"], 1)

    def test_recovery_source_available(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(campaign._recovery_source_available(
                self._args(temp, recovery_seed_source="/seed"), {}))
            self.assertTrue(campaign._recovery_source_available(
                self._args(temp), {"restore_cmd": "bash restore.sh"}))
            self.assertFalse(campaign._recovery_source_available(
                self._args(temp), {}))

    def test_parse_defaults_recovery_and_hard_cap(self):
        args = campaign._parse_args([
            "--run-dir", os.getcwd(),
            "--mounts", "/a", "/b", "/c",
            "--setup-server", "192.168.0.59",
            "--fuzzer-config", __file__,
        ])
        self.assertEqual(args.hard_mount_age_sec, 510.0)
        self.assertTrue(args.recover_on_bug)
        self.assertTrue(args.recover_on_asan)
        self.assertTrue(args.recover_on_timeout)
        self.assertEqual(args.max_recovery_failures, 3)
        self.assertEqual(args.max_recovery_streak, 10)
        self.assertEqual(args.mount_failure_escalate_after, 2)
        self.assertIsNone(args.total_fuzz_sec)


class CampaignMainTest(unittest.TestCase):
    @mock.patch.object(campaign, "_resume_ready", return_value=False)
    def test_main_layered_unhealthy_soft_then_recovery(self, _resume_ready):
        with tempfile.TemporaryDirectory() as temp:
            args = SimpleNamespace(
                run_dir=temp, feedback_dir="", mounts=[
                    "/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
                setup_fifos=["/root/a", "/root/b", "/root/c"],
                top_marker="test_dfs_fuzzer",
                fuzzer_config="/tmp/fuzzer.json",
                setup_path=os.path.join(temp, "setup.py"),
                setup_server="192.168.0.59",
                setup_volume="horcrux-test-volume",
                segment_sec=360, total_sec=0, total_fuzz_sec=1.0,
                hard_mount_age_sec=510.0, health_interval_sec=5.0,
                initial_rebootstrap=False, initial_reset_ucov=False,
                initial_seed_source="", recovery_seed_source="",
                recover_reset_ucov="on-ucov-failure",
                recover_on_bug=True, recover_on_asan=True,
                recover_on_timeout=True, continue_on_bug=False,
                max_remount_failures=1, max_segment_failures=2,
                stop_grace_sec=30.0, term_grace_sec=10.0,
                remount_timeout_sec=180.0, rebootstrap_timeout_sec=900.0,
                max_recovery_failures=3, max_recovery_streak=10,
                mount_failure_escalate_after=2,
                allow_missing_guidance=True,
            )
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "interrupted", "elapsed_sec": 0.6,
                "bugs": 0,
            }
            proc = mock.Mock()
            proc.poll.return_value = None
            proc.pid = 123
            proc.returncode = 0
            lock = mock.Mock()
            recovery_calls = []

            def fake_recovery(parsed, state, cfg, reason, segment):
                recovery_calls.append(reason)
                campaign._clear_pending(parsed.run_dir)
                state["consecutive_mount_failures"] = 0
                state["total_recoveries"] = int(
                    state.get("total_recoveries", 0) or 0) + 1
                return True

            with mock.patch.object(campaign, "_parse_args",
                                   return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid", create=True,
                                      return_value=0), \
                    mock.patch.object(campaign, "_install_signal_handlers",
                                      return_value={}), \
                    mock.patch.object(campaign, "_restore_signal_handlers"), \
                    mock.patch.object(campaign, "_acquire_lock",
                                      return_value=lock), \
                    mock.patch.object(
                        campaign, "_load_fuzzer_config",
                        return_value={
                            "fuzzer": "/tmp/fuzzer.py", "args": [],
                            "restore_cmd": "", "restore_conf": "",
                            "restore_timeout": 600.0,
                            "dfs_type": "glusterfs", "top_marker": None,
                        }), \
                    mock.patch.object(campaign, "_recovery_source_available",
                                      return_value=True), \
                    mock.patch.object(
                        campaign, "_read_summary",
                        side_effect=[{}, summary, summary]), \
                    mock.patch.object(campaign, "_feedback_bug_count",
                                      return_value=None), \
                    mock.patch.object(campaign, "_read_guidance",
                                      return_value=None), \
                    mock.patch.object(campaign, "_remount_clients"), \
                    mock.patch.object(
                        campaign, "_mounts_healthy",
                        return_value=(True, {})), \
                    mock.patch.object(
                        campaign, "_fuzzer_command",
                        return_value=["fuzzer"]), \
                    mock.patch.object(
                        campaign.subprocess, "Popen",
                        return_value=proc), \
                    mock.patch.object(
                        campaign, "_monitor_fuzzer",
                        side_effect=["unhealthy", "unhealthy"]), \
                    mock.patch.object(campaign, "_stop_fuzzer"), \
                    mock.patch.object(campaign, "_classify_asan_since",
                                      return_value="none"), \
                    mock.patch.object(campaign, "_fuzzer_started",
                                      return_value=True), \
                    mock.patch.object(campaign, "_perform_recovery",
                                      side_effect=fake_recovery):
                self.assertEqual(campaign.main([]), 0)

            self.assertEqual(recovery_calls, ["unhealthy"])
            records = []
            with open(os.path.join(temp, "campaign", "campaign.jsonl"),
                      "r", encoding="utf-8") as handle:
                for line in handle:
                    records.append(json.loads(line))
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["action"], "normal_remount")
            self.assertEqual(records[0]["mount_failure"], "unhealthy")
            self.assertEqual(records[0]["mount_failure_count"], 1)
            self.assertEqual(records[1]["action"], "recovery")
            self.assertEqual(records[1]["recovery_reason"], "unhealthy")
            self.assertEqual(records[1]["mount_failure_count"], 2)
            state = campaign._load_campaign_state(temp)
            self.assertEqual(state["total_recoveries"], 1)
            self.assertEqual(state["consecutive_mount_failures"], 0)

    def test_main_reports_campaign_errors_without_traceback(self):
        with tempfile.TemporaryDirectory() as temp:
            args = SimpleNamespace(
                run_dir=temp, feedback_dir="", fuzzer_config="/missing",
                total_fuzz_sec=0, recovery_seed_source="",
                initial_seed_source="", recover_on_bug=True,
                total_sec=0)
            lock = mock.Mock()
            with mock.patch.object(campaign, "_parse_args",
                                   return_value=args), \
                    mock.patch.object(campaign.os, "name", "posix"), \
                    mock.patch.object(campaign.os, "geteuid", create=True,
                                      return_value=0), \
                    mock.patch.object(campaign, "_acquire_lock",
                                      return_value=lock), \
                    mock.patch.object(
                        campaign, "_load_fuzzer_config",
                        side_effect=campaign.CampaignError("bad config")):
                self.assertEqual(campaign.main([]), 2)
            lock.close.assert_called_once()


class CampaignStartupRecoveryTest(unittest.TestCase):
    def _args(self, temp, **overrides):
        values = dict(
            run_dir=temp, feedback_dir="", mounts=[
                "/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
            setup_fifos=["/root/a", "/root/b", "/root/c"],
            top_marker="test_dfs_fuzzer",
            fuzzer_config="/tmp/fuzzer.json",
            setup_path=os.path.join(temp, "setup.py"),
            setup_server="192.168.0.59",
            setup_volume="horcrux-test-volume",
            segment_sec=360, total_sec=0, total_fuzz_sec=1.0,
            hard_mount_age_sec=510.0, health_interval_sec=5.0,
            initial_rebootstrap=False, initial_reset_ucov=False,
            initial_seed_source="", recovery_seed_source="",
            recover_reset_ucov="on-ucov-failure",
            recover_on_bug=True, recover_on_asan=True,
            recover_on_timeout=True, continue_on_bug=False,
            max_remount_failures=1, max_segment_failures=2,
            stop_grace_sec=30.0, term_grace_sec=10.0,
            remount_timeout_sec=180.0, rebootstrap_timeout_sec=900.0,
            max_recovery_failures=3, max_recovery_streak=10,
            mount_failure_escalate_after=2,
            allow_missing_guidance=True,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def _run_main(self, args, summaries, outcomes, *, asan="none",
                  recovery=None):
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
                mock.patch.object(campaign, "_parse_args",
                                  return_value=args))
            stack.enter_context(
                mock.patch.object(campaign.os, "name", "posix"))
            stack.enter_context(
                mock.patch.object(campaign.os, "geteuid", create=True,
                                  return_value=0))
            stack.enter_context(
                mock.patch.object(campaign, "_install_signal_handlers",
                                  return_value={}))
            stack.enter_context(
                mock.patch.object(campaign, "_restore_signal_handlers"))
            stack.enter_context(
                mock.patch.object(campaign, "_acquire_lock",
                                  return_value=lock))
            stack.enter_context(
                mock.patch.object(
                    campaign, "_load_fuzzer_config",
                    return_value={
                        "fuzzer": "/tmp/fuzzer.py", "args": [],
                        "restore_cmd": "bash restore.sh",
                        "restore_conf": "", "restore_timeout": 600.0,
                        "dfs_type": "glusterfs", "top_marker": None,
                    }))
            stack.enter_context(
                mock.patch.object(campaign, "_recovery_source_available",
                                  return_value=True))
            stack.enter_context(
                mock.patch.object(campaign, "_read_summary",
                                  side_effect=summaries))
            stack.enter_context(
                mock.patch.object(campaign, "_feedback_bug_count",
                                  return_value=None))
            stack.enter_context(
                mock.patch.object(campaign, "_read_guidance",
                                  return_value=None))
            stack.enter_context(
                mock.patch.object(campaign, "_resume_ready",
                                  return_value=False))
            remount = stack.enter_context(
                mock.patch.object(campaign, "_remount_clients"))
            stack.enter_context(
                mock.patch.object(campaign, "_mounts_healthy",
                                  return_value=(True, {})))
            stack.enter_context(
                mock.patch.object(campaign, "_fuzzer_command",
                                  return_value=["fuzzer"]))
            stack.enter_context(
                mock.patch.object(campaign.subprocess, "Popen",
                                  return_value=proc))
            stack.enter_context(
                mock.patch.object(campaign, "_monitor_fuzzer",
                                  side_effect=fake_monitor))
            stack.enter_context(
                mock.patch.object(campaign, "_stop_fuzzer"))
            stack.enter_context(
                mock.patch.object(campaign, "_classify_asan_since",
                                  return_value=asan))
            stack.enter_context(
                mock.patch.object(campaign, "_preserve_asan_logs",
                                  return_value={"logs": []}))
            stack.enter_context(
                mock.patch.object(campaign, "_fuzzer_started",
                                  return_value=False))
            recover_mock = stack.enter_context(
                mock.patch.object(campaign, "_perform_recovery",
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
            os.makedirs(os.path.join(temp, "campaign"), exist_ok=True)
            with open(os.path.join(temp, "startup_diff.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("mount missing\n")
            calls = []

            def fake_recovery(parsed, state, _cfg, reason, segment):
                calls.append((reason, segment))
                campaign._clear_pending(parsed.run_dir)
                state["total_recoveries"] = int(
                    state.get("total_recoveries", 0) or 0) + 1
                return True

            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
            }
            normal = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "duration", "elapsed_sec": 1.0,
                "bugs": 6,
            }
            result, recover, remount = self._run_main(
                args,
                [{"bugs": 6}, failed, normal],
                [("exited", 2), ("exited", 0)],
                recovery=fake_recovery)
            self.assertEqual(result, 0)
            recover.assert_called_once()
            self.assertEqual(calls, [("startup_inconsistent", 1)])
            remount.assert_called_once()

            records = self._records(temp)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["action"], "recovery")
            self.assertEqual(records[0]["recovery_reason"],
                             "startup_inconsistent")
            self.assertFalse(records[0]["used_recovery"])
            self.assertEqual(records[0]["bugs"], 6)
            self.assertIn("startup_evidence", records[0])
            self.assertTrue(any(
                os.path.basename(entry.get("copy", "")) ==
                "startup_diff.txt"
                for entry in records[0]["startup_evidence"]["files"]))
            self.assertEqual(records[1]["action"], "normal_remount")
            self.assertTrue(records[1]["used_recovery"])
            self.assertEqual(records[1]["bugs"], 6)
            self.assertFalse(os.path.exists(
                campaign._pending_path(temp)))
            state = campaign._load_campaign_state(temp)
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
                "bugs": 0,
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
            self.assertEqual(records[0]["action"], "normal_remount")
            self.assertNotIn("startup_evidence", records[0])
            self.assertFalse(os.path.exists(
                campaign._pending_path(temp)))

    def test_startup_failure_after_recovery_counts_until_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(
                temp, total_fuzz_sec=0, max_recovery_failures=3)
            campaign._write_pending(
                temp, "startup_inconsistent", segment=1)
            calls = []

            def fake_recovery(parsed, _state, _cfg, reason, _segment):
                calls.append(reason)
                campaign._clear_pending(parsed.run_dir)
                return True

            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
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
            state = campaign._load_campaign_state(temp)
            self.assertEqual(state["consecutive_failures"], 3)
            self.assertEqual(state["consecutive_streak"], 3)
            pending = campaign._read_pending(temp)
            self.assertIsNotNone(pending)
            self.assertEqual(pending["reason"], "recovery_startup")

    def test_startup_refusal_preserves_disabled_asan_priority(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp, recover_on_asan=False)
            failed = {
                "startup_ok": False, "startup_allowed": False,
                "bugs": 0, "elapsed_sec": 10.0,
            }
            recovery = mock.Mock(
                side_effect=AssertionError("unexpected recovery"))
            result, recover, _remount = self._run_main(
                args, [{}, failed], [("exited", 2)], asan="real",
                recovery=recovery)
            self.assertEqual(result, 4)
            recover.assert_not_called()
            records = self._records(temp)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["action"], "stop")
            self.assertEqual(records[0]["recovery_reason"],
                             "asan_real_disabled")
            self.assertIn("startup_evidence", records[0])
            self.assertFalse(os.path.exists(
                campaign._pending_path(temp)))

    def test_other_fuzzer_failure_stops_with_status_6(self):
        with tempfile.TemporaryDirectory() as temp:
            args = self._args(temp)
            summary = {
                "startup_ok": True, "startup_allowed": True,
                "stop_reason": "interrupted", "elapsed_sec": 0.5,
                "bugs": 0,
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
                campaign._pending_path(temp)))


class CampaignSetupTest(unittest.TestCase):
    def test_top_name_is_passed_to_setup(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            args.top_marker = "custom_top"
            with mock.patch.object(
                    campaign.subprocess, "run",
                    return_value=SimpleNamespace(returncode=0)) as run:
                campaign._run_setup(args, rebootstrap=True, initial=False)
            command = run.call_args.args[0]
            index = command.index("--top-name")
            self.assertEqual(command[index + 1], "custom_top")

    def test_guidance_record_strips_weights(self):
        guidance = {"max_period": 1.5, "nondefault_weights": 1,
                    "weights": {"root": {"parallel": 2}}}
        record = campaign._guidance_record(guidance)
        self.assertNotIn("weights", record)
        self.assertIn("weights_sha256", record)
        self.assertEqual(record["nondefault_weights"], 1)
        self.assertEqual(record["max_period"], 1.5)
        self.assertIn("weights", guidance)

    def test_guidance_record_hash_is_order_independent(self):
        one = campaign._guidance_record(
            {"weights": {"root": {"a": 2, "b": 3}}})
        two = campaign._guidance_record(
            {"weights": {"root": {"b": 3, "a": 2}}})
        self.assertEqual(one["weights_sha256"], two["weights_sha256"])

    def test_segment_record_omits_weights(self):
        with tempfile.TemporaryDirectory() as temp:
            args = SimpleNamespace(run_dir=temp)
            guidance = {"max_period": 1.5, "nondefault_weights": 1,
                        "weights": {"root": {"parallel": 2}}}
            campaign._write_segment_record(
                args, {"segment": 1, "guidance": guidance})
            path = os.path.join(temp, "campaign", "campaign.jsonl")
            with open(path, "r", encoding="utf-8") as handle:
                record = json.loads(handle.readline())
            self.assertNotIn("weights", record["guidance"])
            self.assertIn("weights_sha256", record["guidance"])
            self.assertIn("weights", guidance)

    def test_recovery_setup_passes_seed_and_reset(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            with mock.patch.object(
                    campaign.subprocess, "run",
                    return_value=SimpleNamespace(returncode=0)) as run:
                campaign._run_setup(
                    args, rebootstrap=True, initial=False,
                    seed_source="/seed", reset_ucov=True)
            command = run.call_args.args[0]
            self.assertIn("--reset-ucov", command)
            index = command.index("--seed-source")
            self.assertEqual(command[index + 1], "/seed")

    def test_initial_seed_not_used_on_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            args = _args(temp)
            args.initial_reset_ucov = True
            args.initial_seed_source = "/seed"
            with mock.patch.object(
                    campaign.subprocess, "run",
                    return_value=SimpleNamespace(returncode=0)) as run:
                campaign._run_setup(args, rebootstrap=True, initial=False)
                fallback = run.call_args.args[0]
                self.assertNotIn("--reset-ucov", fallback)
                self.assertNotIn("--seed-source", fallback)
            with mock.patch.object(
                    campaign.subprocess, "run",
                    return_value=SimpleNamespace(returncode=0)) as run:
                campaign._run_setup(args, rebootstrap=True, initial=True)
                initial = run.call_args.args[0]
                self.assertIn("--reset-ucov", initial)
                self.assertIn("--seed-source", initial)


if __name__ == "__main__":
    unittest.main()
