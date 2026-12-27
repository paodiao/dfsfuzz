#!/usr/bin/env python3
"""Unit tests for orangefs_vm_watchdog.py."""
from __future__ import annotations

import copy
import json
import os
import unittest

import orangefs_vm_watchdog as wd
import vm_watchdog_core as core


EXAMPLE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "orangefs_vm_watchdog.example.json",
)


def _example_payload() -> dict:
    with open(EXAMPLE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


class OrangefsWatchdogConfigTests(unittest.TestCase):
    def test_example_config_loads_and_builds_24_arg_invocation(self):
        cfg = wd.load_orangefs_config(EXAMPLE_PATH)
        self.assertIsInstance(cfg, wd.OrangefsWatchdogConfig)
        self.assertEqual(cfg.campaign.fs_name, "orangefs")
        self.assertEqual(cfg.campaign.port, 3334)
        self.assertEqual(cfg.campaign.servers, ("127.0.0.2", "127.0.0.3", "127.0.0.4"))
        inv = wd.build_orangefs_recovery_invocation(cfg)
        self.assertTrue(inv.script_path.endswith("orangefs_vm_guest_recover.sh"))
        self.assertEqual(len(inv.args), 24)
        self.assertTrue(all(isinstance(a, str) and a for a in inv.args))

    def test_rejects_extra_or_missing_campaign_field(self):
        p1 = _example_payload()
        p1["campaign"]["extra"] = 1
        with self.assertRaises(core.ConfigError):
            wd.parse_orangefs_config_payload(p1)

        p2 = _example_payload()
        del p2["campaign"]["servers"]
        with self.assertRaises(core.ConfigError):
            wd.parse_orangefs_config_payload(p2)

    def test_allows_zero_total_fuzz_and_zero_hard_mount_age(self):
        payload = _example_payload()
        payload["campaign"]["total_fuzz_sec"] = "0"
        payload["campaign"]["hard_mount_age_sec"] = 0
        cfg = wd.parse_orangefs_config_payload(payload)
        self.assertEqual(cfg.campaign.total_fuzz_sec, "0")
        self.assertEqual(cfg.campaign.hard_mount_age_sec, 0.0)
        inv = wd.build_orangefs_recovery_invocation(cfg, script_dir="")
        self.assertEqual(inv.script_path, "orangefs_vm_guest_recover.sh")
        self.assertEqual(inv.args[11], "0")

    def test_rejects_bad_servers_port_and_reset_ucov(self):
        for mutate in (
            lambda c: c.__setitem__("servers", ["127.0.0.2", "127.0.0.2", "127.0.0.4"]),
            lambda c: c.__setitem__("servers", ["127.0.0.2", "bad-ip", "127.0.0.4"]),
            lambda c: c.__setitem__("port", 70000),
            lambda c: c.__setitem__("fs_name", "bad/name"),
            lambda c: c.__setitem__("fs_name", "-orangefs"),
            lambda c: c.__setitem__("fs_name", "."),
            lambda c: c.__setitem__("fs_name", ".."),
            lambda c: c.__setitem__("top_marker", "a/b"),
            lambda c: c.__setitem__("top_marker", "-bad"),
            lambda c: c.__setitem__("top_marker", "bad marker"),
            lambda c: c.__setitem__("segment_sec", "-10m"),
            lambda c: c.__setitem__("segment_sec", " 10m"),
            lambda c: c.__setitem__("total_fuzz_sec", "-0s"),
            lambda c: c.__setitem__("total_fuzz_sec", "   "),
            lambda c: c.__setitem__("recover_reset_ucov", "sometimes"),
            lambda c: c.__setitem__("recover_reset_ucov", "never"),
            lambda c: c.__setitem__("hard_mount_age_sec", 100),
            lambda c: c.__setitem__("hard_mount_age_sec", 600),
        ):
            payload = _example_payload()
            mutate(payload["campaign"])
            with self.assertRaises(core.ConfigError):
                wd.parse_orangefs_config_payload(payload)

    def test_rejects_path_overlaps_and_placeholders(self):
        for mutate in (
            lambda c: c.__setitem__("mounts", ["/mnt/ofsA", "/mnt/ofsA/sub", "/mnt/ofsC"]),
            lambda c: c.__setitem__("mounts", ["/mnt/ofs A", "/mnt/ofsB", "/mnt/ofsC"]),
            lambda c: c.__setitem__("mounts", ["/root/areas", "/mnt/ofsB", "/mnt/ofsC"]),
            lambda c: c.__setitem__("server_root", "/mnt/ofsA/srv"),
            lambda c: c.__setitem__("server_root", "/root/areas-collect/srv"),
            lambda c: c.__setitem__("fifos", ["/var/lib/horcrux-orangefs/f0", "/root/b", "/root/c"]),
            lambda c: c.__setitem__("fifos", ["/root/f", "/root/f/sub", "/root/c"]),
            lambda c: c.__setitem__("fifos", ["/root/areas", "/root/b", "/root/c"]),
            lambda c: c.__setitem__("run_dir", "/var/lib/horcrux-orangefs/run"),
            lambda c: c.__setitem__("run_dir", "/root/areas/run"),
            lambda c: c.__setitem__("feedback_dir", "/mnt/ofsC/fb"),
            lambda c: c.__setitem__("feedback_dir", "/root/horcrux-ucov-pool.json"),
            lambda c: c.__setitem__("fuzzer_config", "/mnt/ofsA/cfg.json"),
            lambda c: c.__setitem__("fuzzer_config", "/var/lib/horcrux-orangefs/cfg.json"),
            lambda c: c.__setitem__("fuzzer_config", "/root/areas/cfg.json"),
            lambda c: c.__setitem__("server_bin", "/opt/<FILL_BIN>"),
        ):
            payload = copy.deepcopy(_example_payload())
            mutate(payload["campaign"])
            with self.assertRaises(core.ConfigError):
                wd.parse_orangefs_config_payload(payload)

    def test_number_arg_preserves_exact_boundary_float(self):
        val = 600.0000000000001
        self.assertEqual(wd._number_arg(val), repr(val))
        self.assertEqual(wd._number_arg(600.0), "600")
        self.assertEqual(wd._number_arg(True), "1")

    def test_duration_import_error_wrapped_as_config_error(self):
        from unittest import mock
        import builtins

        real_import = builtins.__import__

        def fail_config(name, *args, **kwargs):
            if name == "config":
                raise ImportError("missing config")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fail_config):
            with self.assertRaises(core.ConfigError):
                wd._validate_duration_token("10m", "campaign.segment_sec")


if __name__ == "__main__":
    unittest.main()
