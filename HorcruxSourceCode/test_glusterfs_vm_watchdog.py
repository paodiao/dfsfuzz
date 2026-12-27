#!/usr/bin/env python3
"""Unit tests for glusterfs_vm_watchdog.py."""
from __future__ import annotations

import builtins
import copy
import json
import os
import tempfile
import unittest
from unittest import mock

import glusterfs_vm_watchdog as wd
import run_glusterfs_campaign as runner
from restore import setup_glusterfs as setup
import vm_watchdog_core as core


HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE_PATH = os.path.join(HERE, "glusterfs_vm_watchdog.example.json")
GUEST_SCRIPT = os.path.join(HERE, "glusterfs_vm_guest_recover.sh")


def _example_payload() -> dict:
    with open(EXAMPLE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


class GlusterfsWatchdogConfigTests(unittest.TestCase):
    def test_example_config_loads_and_builds_exact_17_arg_invocation(self):
        cfg = wd.load_glusterfs_config(EXAMPLE_PATH)
        self.assertIsInstance(cfg, wd.GlusterfsWatchdogConfig)
        self.assertEqual(cfg.campaign.setup_server, "127.0.0.1")
        self.assertEqual(cfg.campaign.setup_volume, "horcrux-test-volume")
        self.assertEqual(
            cfg.campaign.mounts, ("/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"))
        self.assertEqual(
            cfg.campaign.fifos,
            ("/root/shmID-tid-A", "/root/shmID-tid-B", "/root/shmID-tid-C"))
        self.assertEqual(cfg.campaign.hard_mount_age_sec, 510.0)
        self.assertEqual(cfg.campaign.health_interval_sec, 5.0)
        self.assertEqual(cfg.campaign.recover_reset_ucov, "on-ucov-failure")

        inv = wd.build_glusterfs_recovery_invocation(cfg)
        self.assertTrue(inv.script_path.endswith("glusterfs_vm_guest_recover.sh"))
        self.assertTrue(os.path.isfile(inv.script_path))
        self.assertEqual(inv.args, (
            "/root/horcrux-runs/gfs_campaign1",
            "/root/horcrux-runs/gfs_campaign1",
            "/home/HorcruxSourceCode/restore/gfs_campaign1.fuzzer.json",
            "test_dfs_fuzzer",
            "127.0.0.1",
            "horcrux-test-volume",
            "6m",
            "72h",
            "510",
            "5",
            "on-ucov-failure",
            "/mnt/gfsA",
            "/mnt/gfsB",
            "/mnt/gfsC",
            "/root/shmID-tid-A",
            "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ))

    def test_build_invocation_rejects_wrong_config_type(self):
        cfg = wd.load_glusterfs_config(EXAMPLE_PATH)
        base = core.VmWatchdogConfig(
            name=cfg.name,
            host_log_dir=cfg.host_log_dir,
            qemu=cfg.qemu,
            ssh=cfg.ssh,
            probe=cfg.probe,
            recovery=cfg.recovery,
        )
        with self.assertRaises(core.ConfigError):
            wd.build_glusterfs_recovery_invocation(base)

    def test_rejects_extra_or_missing_campaign_field(self):
        p1 = _example_payload()
        p1["campaign"]["extra"] = 1
        with self.assertRaises(core.ConfigError):
            wd.parse_glusterfs_config_payload(p1)

        p2 = _example_payload()
        del p2["campaign"]["setup_server"]
        with self.assertRaises(core.ConfigError):
            wd.parse_glusterfs_config_payload(p2)

    def test_accepts_zero_total_fuzz_hostname_always_reset_and_exact_float(self):
        payload = _example_payload()
        payload["campaign"]["total_fuzz_sec"] = "0"
        payload["campaign"]["setup_server"] = "gluster-node-1.local"
        payload["campaign"]["recover_reset_ucov"] = "always"
        payload["campaign"]["hard_mount_age_sec"] = 599.9999999999999
        payload["campaign"]["health_interval_sec"] = 0.3
        cfg = wd.parse_glusterfs_config_payload(payload)
        self.assertEqual(cfg.campaign.total_fuzz_sec, "0")
        self.assertEqual(cfg.campaign.setup_server, "gluster-node-1.local")
        self.assertEqual(cfg.campaign.recover_reset_ucov, "always")
        inv = wd.build_glusterfs_recovery_invocation(cfg, script_dir="")
        self.assertEqual(inv.script_path, "glusterfs_vm_guest_recover.sh")
        self.assertEqual(inv.args[7], "0")
        self.assertEqual(inv.args[8], "599.9999999999999")
        self.assertLess(float(inv.args[8]), 600.0)
        self.assertEqual(inv.args[9], "0.3")
        self.assertEqual(inv.args[10], "always")

    def test_rejects_invalid_timing_server_volume_top_marker_and_reset_ucov(self):
        for desc, mutate in (
            ("bad_ipv4", lambda c: c.__setitem__("setup_server", "192.168.0.999")),
            ("server_port", lambda c: c.__setitem__("setup_server", "127.0.0.1:24007")),
            ("server_slash", lambda c: c.__setitem__("setup_server", "host/path")),
            ("server_space", lambda c: c.__setitem__("setup_server", "bad host")),
            ("server_placeholder", lambda c: c.__setitem__("setup_server", "<FILL_SERVER>")),
            ("server_leading_dash", lambda c: c.__setitem__("setup_server", "-leading-dash")),
            ("server_empty_label", lambda c: c.__setitem__("setup_server", "a..b")),
            ("server_label_trailing_dash", lambda c: c.__setitem__("setup_server", "host-.local")),
            ("server_trailing_dot", lambda c: c.__setitem__("setup_server", "host.")),
            ("vol_leading_dash", lambda c: c.__setitem__("setup_volume", "-bad")),
            ("vol_dot", lambda c: c.__setitem__("setup_volume", ".")),
            ("vol_dotdot", lambda c: c.__setitem__("setup_volume", "..")),
            ("vol_slash", lambda c: c.__setitem__("setup_volume", "vol/sub")),
            ("vol_space", lambda c: c.__setitem__("setup_volume", "bad vol")),
            ("vol_placeholder", lambda c: c.__setitem__("setup_volume", "<FILL_VOL>")),
            ("marker_slash", lambda c: c.__setitem__("top_marker", "a/b")),
            ("marker_dot", lambda c: c.__setitem__("top_marker", ".")),
            ("marker_dotdot", lambda c: c.__setitem__("top_marker", "..")),
            ("marker_leading_dash", lambda c: c.__setitem__("top_marker", "-bad")),
            ("marker_help_flag", lambda c: c.__setitem__("top_marker", "-h")),
            ("marker_space", lambda c: c.__setitem__("top_marker", "bad marker")),
            ("marker_placeholder", lambda c: c.__setitem__("top_marker", "<FILL_TOP>")),
            ("seg_zero", lambda c: c.__setitem__("segment_sec", "0")),
            ("seg_ge_hard", lambda c: c.__setitem__("segment_sec", "10m")),
            ("seg_neg", lambda c: c.__setitem__("segment_sec", "-6m")),
            ("seg_ws", lambda c: c.__setitem__("segment_sec", " 6m")),
            ("total_neg_zero", lambda c: c.__setitem__("total_fuzz_sec", "-0s")),
            ("total_neg_frac", lambda c: c.__setitem__("total_fuzz_sec", "-0.5")),
            ("total_neg_hours", lambda c: c.__setitem__("total_fuzz_sec", "-1h")),
            ("total_spaces", lambda c: c.__setitem__("total_fuzz_sec", "   ")),
            ("total_overflow", lambda c: c.__setitem__("total_fuzz_sec", "1e400h")),
            ("total_inf", lambda c: c.__setitem__("total_fuzz_sec", "infh")),
            ("total_nan", lambda c: c.__setitem__("total_fuzz_sec", "nanh")),
            ("hard_zero", lambda c: c.__setitem__("hard_mount_age_sec", 0)),
            ("hard_eq_seg", lambda c: c.__setitem__("hard_mount_age_sec", 360)),
            ("hard_600", lambda c: c.__setitem__("hard_mount_age_sec", 600)),
            ("hard_720", lambda c: c.__setitem__("hard_mount_age_sec", 720)),
            ("hard_bool", lambda c: c.__setitem__("hard_mount_age_sec", True)),
            ("hard_nan", lambda c: c.__setitem__("hard_mount_age_sec", float("nan"))),
            ("hard_inf", lambda c: c.__setitem__("hard_mount_age_sec", float("inf"))),
            ("hard_str", lambda c: c.__setitem__("hard_mount_age_sec", "510")),
            ("health_zero", lambda c: c.__setitem__("health_interval_sec", 0)),
            ("health_neg", lambda c: c.__setitem__("health_interval_sec", -1)),
            ("health_bool", lambda c: c.__setitem__("health_interval_sec", True)),
            ("health_nan", lambda c: c.__setitem__("health_interval_sec", float("nan"))),
            ("health_inf", lambda c: c.__setitem__("health_interval_sec", float("inf"))),
            ("reset_never", lambda c: c.__setitem__("recover_reset_ucov", "never")),
            ("reset_bad", lambda c: c.__setitem__("recover_reset_ucov", "sometimes")),
        ):
            with self.subTest(desc=desc):
                payload = copy.deepcopy(_example_payload())
                mutate(payload["campaign"])
                with self.assertRaises(core.ConfigError):
                    wd.parse_glusterfs_config_payload(payload)

    def test_rejects_path_overlaps_whitespace_and_placeholders(self):
        for desc, mutate in (
            ("mounts_overlap", lambda c: c.__setitem__("mounts", ["/mnt/gfsA", "/mnt/gfsA/sub", "/mnt/gfsC"])),
            ("mounts_space", lambda c: c.__setitem__("mounts", ["/mnt/gfs A", "/mnt/gfsB", "/mnt/gfsC"])),
            ("mounts_reserved", lambda c: c.__setitem__("mounts", ["/root", "/mnt/gfsB", "/mnt/gfsC"])),
            ("fifos_overlap", lambda c: c.__setitem__("fifos", ["/root/f", "/root/f/sub", "/root/c"])),
            ("fifos_mount", lambda c: c.__setitem__("fifos", ["/mnt/gfsA/f", "/root/b", "/root/c"])),
            ("fifos_areas", lambda c: c.__setitem__("fifos", ["/root/areas", "/root/b", "/root/c"])),
            ("fifos_collect", lambda c: c.__setitem__("fifos", ["/root/areas-collect", "/root/b", "/root/c"])),
            ("fifos_pool", lambda c: c.__setitem__("fifos", ["/root/horcrux-ucov-pool.json", "/root/b", "/root/c"])),
            ("run_mount", lambda c: c.__setitem__("run_dir", "/mnt/gfsA/run")),
            ("run_reserved", lambda c: c.__setitem__("run_dir", "/root/areas")),
            ("run_root_parent", lambda c: c.__setitem__("run_dir", "/root")),
            ("fb_fifo", lambda c: c.__setitem__("feedback_dir", "/root/shmID-tid-B/fb")),
            ("fb_reserved", lambda c: c.__setitem__("feedback_dir", "/root/areas-collect")),
            ("cfg_mount", lambda c: c.__setitem__("fuzzer_config", "/mnt/gfsB/cfg.json")),
            ("cfg_fifo", lambda c: c.__setitem__("fuzzer_config", "/root/shmID-tid-A")),
            ("cfg_reserved", lambda c: c.__setitem__("fuzzer_config", "/root/horcrux-ucov-pool.json")),
            ("cfg_placeholder", lambda c: c.__setitem__("fuzzer_config", "/root/<FILL_CFG>.json")),
        ):
            with self.subTest(desc=desc):
                payload = copy.deepcopy(_example_payload())
                mutate(payload["campaign"])
                with self.assertRaises(core.ConfigError):
                    wd.parse_glusterfs_config_payload(payload)

    def test_parse_duration_import_error_raises_config_error(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "config":
                raise ImportError("simulated missing config module")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", side_effect=fake_import):
            with self.assertRaises(core.ConfigError) as ctx:
                wd.parse_glusterfs_config_payload(_example_payload())
        self.assertIn("config.parse_duration", str(ctx.exception))

    def test_cli_main_maps_missing_and_invalid_config_to_exit_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.json")
            self.assertEqual(wd.main(["--config", missing]), core.EXIT_CONFIG)
            bad = os.path.join(tmp, "bad.json")
            with open(bad, "w", encoding="utf-8") as handle:
                handle.write("{not valid json")
            self.assertEqual(wd.main(["--config", bad]), core.EXIT_CONFIG)

    def test_guest_script_argv_matches_real_runner_and_setup_parsers(self):
        """Contract test: flags built from example config parse cleanly in
        both real ``run_glusterfs_campaign._parse_args`` and
        ``restore.setup_glusterfs.parse_args``.
        """
        cfg = wd.load_glusterfs_config(EXAMPLE_PATH)
        inv = wd.build_glusterfs_recovery_invocation(cfg)
        (
            run_dir, feedback_dir, fuzzer_config, top_marker,
            setup_server, setup_volume, segment_sec, total_fuzz_sec,
            hard_mount_age_sec, health_interval_sec, recover_reset_ucov,
            mount_0, mount_1, mount_2, fifo_0, fifo_1, fifo_2,
        ) = inv.args

        runner_argv = [
            "--fuzzer-config", fuzzer_config,
            "--run-dir", run_dir,
            "--feedback-dir", feedback_dir,
            "--mounts", mount_0, mount_1, mount_2,
            "--top-marker", top_marker,
            "--setup-server", setup_server,
            "--setup-volume", setup_volume,
            "--setup-fifos", fifo_0, fifo_1, fifo_2,
            "--segment-sec", segment_sec,
            "--total-fuzz-sec", total_fuzz_sec,
            "--hard-mount-age-sec", hard_mount_age_sec,
            "--health-interval-sec", health_interval_sec,
            "--recover-reset-ucov", recover_reset_ucov,
        ]
        parsed_runner = runner._parse_args(runner_argv)
        self.assertEqual(parsed_runner.setup_server, "127.0.0.1")
        self.assertEqual(parsed_runner.setup_volume, "horcrux-test-volume")
        self.assertEqual(parsed_runner.top_marker, "test_dfs_fuzzer")
        self.assertEqual(parsed_runner.segment_sec, 360)
        self.assertEqual(parsed_runner.total_fuzz_sec, 72 * 3600)
        self.assertEqual(parsed_runner.hard_mount_age_sec, 510.0)
        self.assertEqual(parsed_runner.health_interval_sec, 5.0)
        self.assertEqual(parsed_runner.recover_reset_ucov, "on-ucov-failure")
        self.assertEqual(parsed_runner.setup_fifos, [fifo_0, fifo_1, fifo_2])

        setup_argv = [
            "--server", setup_server,
            "--volume", setup_volume,
            "--mounts", mount_0, mount_1, mount_2,
            "--fifos", fifo_0, fifo_1, fifo_2,
            "--baseline", "/home/baseline/glusterfs",
            "--top-name", top_marker,
            "--rebootstrap",
            "--reset-ucov",
        ]
        parsed_setup = setup.parse_args(setup_argv)
        self.assertTrue(parsed_setup.rebootstrap)
        self.assertTrue(parsed_setup.reset_ucov)
        self.assertEqual(parsed_setup.server, "127.0.0.1")
        self.assertEqual(parsed_setup.volume, "horcrux-test-volume")
        self.assertEqual(parsed_setup.mounts, [mount_0, mount_1, mount_2])
        self.assertEqual(parsed_setup.fifos, [fifo_0, fifo_1, fifo_2])
        self.assertEqual(parsed_setup.top_name, top_marker)

        with open(GUEST_SCRIPT, "rb") as handle:
            raw = handle.read()
        self.assertNotIn(b"\r\n", raw, "guest recover script must use LF")
        text = raw.decode("utf-8")
        for marker in (
            "ensure_glusterfs_path",
            "HORCRUX_RESTORE_DRY_RUN=\"0\"",
            "watchdog-setup.log",
            "--fuzzer-config", "--run-dir", "--feedback-dir", "--mounts",
            "--top-marker", "--setup-server", "--setup-volume",
            "--setup-fifos", "--segment-sec", "--total-fuzz-sec",
            "--hard-mount-age-sec", "--health-interval-sec",
            "--recover-reset-ucov", "--rebootstrap", "--reset-ucov",
        ):
            self.assertIn(marker, text)


if __name__ == "__main__":
    unittest.main()
