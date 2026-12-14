# -*- coding: utf-8 -*-
"""Tests for the segmented GlusterFS campaign runner."""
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
    def test_hard_timeout_sends_signal(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 123
        with mock.patch.object(campaign, "_mounts_healthy",
                               return_value=(True, {})), \
                mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], time.monotonic() - 1, 0.1, 0.01)
        self.assertEqual(result, "hard_timeout")
        killpg.assert_called()

    def test_unhealthy_sends_signal(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.pid = 123
        with mock.patch.object(campaign, "_mounts_healthy",
                               return_value=(False, {})), \
                mock.patch.object(campaign.os, "name", "posix"), \
                mock.patch.object(campaign.os, "killpg", create=True) as killpg:
            result = campaign._monitor_fuzzer(
                proc, ["/mnt/a"], time.monotonic(), 100, 0.01)
        self.assertEqual(result, "unhealthy")
        killpg.assert_called()


class CampaignMainTest(unittest.TestCase):
    def test_main_reports_campaign_errors_without_traceback(self):
        with tempfile.TemporaryDirectory() as temp:
            args = SimpleNamespace(
                run_dir=temp, feedback_dir="", fuzzer_config="/missing")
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
