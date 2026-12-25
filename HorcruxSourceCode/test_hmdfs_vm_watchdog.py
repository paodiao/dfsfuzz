import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

import hmdfs_vm_watchdog as hmdfs
import vm_watchdog_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE_PATH = os.path.join(HERE, "hmdfs_vm_watchdog.example.json")


def _example_payload():
    with open(EXAMPLE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _example_config():
    return hmdfs.parse_hmdfs_config_payload(_example_payload())


class HmdfsConfigTests(unittest.TestCase):
    def test_example_config_parses(self):
        config = _example_config()
        self.assertIsInstance(config, core.VmWatchdogConfig)
        self.assertEqual(config.name, "hmdfs-vm1")
        self.assertEqual(config.qemu.lock_file, "/run/horcrux-hmdfs-vm1.lock")
        self.assertEqual(config.ssh.password, "<VM_ROOT_PASSWORD>")
        self.assertEqual(config.ssh.options, ())
        self.assertEqual(config.probe.interval_sec, 60.0)
        self.assertEqual(config.probe.failure_threshold, 3)
        self.assertEqual(config.recovery.max_attempts, 3)
        self.assertEqual(config.recovery.command_timeout_sec, 900.0)
        self.assertEqual(config.campaign.mounts, (
            "/mnt/hmdfs/100/non_account",
            "/mnt/hmdfs/101/non_account",
            "/mnt/hmdfs/102/non_account",
        ))
        self.assertEqual(config.campaign.agent_bin,
                         "/home/HorcruxSourceCode/hmdfs_agent_local3")
        self.assertEqual(config.campaign.agent_pattern, "hmdfs_agent_local3")
        self.assertEqual(config.campaign.init_ip, "127.0.0.1")
        self.assertEqual(config.campaign.base_port, 12345)
        self.assertEqual(config.campaign.top_marker, "merge_view")
        self.assertEqual(config.campaign.stall_timeout_sec, 480.0)

    def test_requires_campaign_section_and_rejects_extra(self):
        payload = _example_payload()
        del payload["campaign"]
        with self.assertRaises(core.ConfigError):
            hmdfs.parse_hmdfs_config_payload(payload)

        payload = _example_payload()
        payload["extra"] = 1
        with self.assertRaises(core.ConfigError):
            hmdfs.parse_hmdfs_config_payload(payload)

        payload = _example_payload()
        payload["campaign"]["extra"] = 1
        with self.assertRaises(core.ConfigError):
            hmdfs.parse_hmdfs_config_payload(payload)

        payload = _example_payload()
        del payload["campaign"]["cids"]
        with self.assertRaises(core.ConfigError):
            hmdfs.parse_hmdfs_config_payload(payload)

        payload = _example_payload()
        payload["campaign"] = []
        with self.assertRaises(core.ConfigError):
            hmdfs.parse_hmdfs_config_payload(payload)

    def test_rejects_bad_campaign_fields(self):
        fields = [
            ("mounts", ["/a", "/a", "/c"]),
            ("mounts", ["/mnt/hmdfs/100/non_account/",
                        "/mnt/hmdfs/101/non_account",
                        "/mnt/hmdfs/102/non_account"]),
            ("sources", ["relative", "/s1", "/s2"]),
            ("sources", ["/", "/s1", "/s2"]),
            ("baselines", ["/data/service/el2/100/non_account/sub",
                           "/home/baseline/hmdfs/101",
                           "/home/baseline/hmdfs/102"]),
            ("caches", ["/home/baseline/hmdfs/100/cache",
                        "/var/cache/hmdfs/101",
                        "/var/cache/hmdfs/102"]),
            ("agent_logs", ["/mnt/hmdfs/100/non_account/agent0.log",
                            "/var/log/hmdfs/agent1.log",
                            "/var/log/hmdfs/agent2.log"]),
            ("agent_logs", ["/var/cache/hmdfs/100/agent0.log",
                            "/var/log/hmdfs/agent1.log",
                            "/var/log/hmdfs/agent2.log"]),
            ("run_dir", "/mnt/hmdfs/100/non_account/runs"),
            ("run_dir", "/var/cache/hmdfs/100/runs"),
            ("feedback_dir", "/home/baseline/hmdfs/100/fb"),
            ("feedback_dir", "/var/cache/hmdfs/100/fb"),
            ("agent_bin", "/home/HorcruxSourceCode/hmdfs_agent"),
            ("agent_bin", "/home/<FILL_BIN>/hmdfs_agent_local3"),
            ("agent_pattern", "hmdfs_agent"),
            ("agent_pattern", "hmdfs_agent_local3 extra"),
            ("cids", ["cid0", "cid0", "cid2"]),
            ("cids", ["cid0;bad", "cid1", "cid2"]),
            ("cids", ["cid0", "<FILL_CID1>", "cid2"]),
            ("cids", ["cid0", "cid1/sub", "cid2"]),
            ("cids", ["a" * 65, "cid1", "cid2"]),
            ("cids", ["cid0", "cid1"]),
            ("init_ip", "not-an-ip"),
            ("init_ip", "::1"),
            ("base_port", 0),
            ("base_port", 65534),
            ("base_port", True),
            ("top_marker", "a/b"),
            ("top_marker", ".."),
            ("segment_sec", ""),
            ("segment_sec", "10x"),
            ("segment_sec", "0"),
            ("segment_sec", "12m"),
            ("total_fuzz_sec", "-1h"),
            ("total_fuzz_sec", "72x"),
            ("segment_sec", "1e400h"),
            ("total_fuzz_sec", "infh"),
            ("run_dir", "/mnt/../run"),
            ("run_dir", "/mnt/run/"),
            ("fuzzer_config", "relative/fuzzer.json"),
        ]
        for key, value in fields:
            with self.subTest(key=key, value=value):
                payload = _example_payload()
                payload["campaign"][key] = value
                with self.assertRaises(core.ConfigError):
                    hmdfs.parse_hmdfs_config_payload(payload)

    def test_rejects_bad_campaign_numbers(self):
        cases = [
            ("hard_mount_age_sec", -1),
            ("stall_timeout_sec", True),
            ("fuzz_checkpoint_interval_sec", float("inf")),
            ("hard_mount_age_sec", "720"),
            ("hard_mount_age_sec", 10 ** 400),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                payload = _example_payload()
                payload["campaign"][key] = value
                with self.assertRaises(core.ConfigError):
                    hmdfs.parse_hmdfs_config_payload(payload)

    def test_accepts_zero_unlimited_total_and_zero_hard_age(self):
        payload = _example_payload()
        payload["campaign"]["total_fuzz_sec"] = "0"
        payload["campaign"]["hard_mount_age_sec"] = 0
        config = hmdfs.parse_hmdfs_config_payload(payload)
        self.assertEqual(config.campaign.total_fuzz_sec, "0")
        self.assertEqual(config.campaign.hard_mount_age_sec, 0.0)

    def test_duration_import_failure_is_config_error(self):
        with mock.patch("builtins.__import__",
                        side_effect=ImportError("missing config")):
            with self.assertRaises(core.ConfigError) as caught:
                hmdfs._duration_field("10m", "campaign.segment_sec")
        self.assertIn("config.py", str(caught.exception))

    def test_load_hmdfs_config_file_and_bad_json(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(_example_payload(), handle)
            self.assertEqual(hmdfs.load_hmdfs_config(path).name, "hmdfs-vm1")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(core.ConfigError):
                hmdfs.load_hmdfs_config(path)
            with self.assertRaises(core.ConfigError):
                hmdfs.load_hmdfs_config(os.path.join(temp, "missing.json"))


class HmdfsRecoveryInvocationTests(unittest.TestCase):
    def test_recovery_script_args_order_and_values(self):
        config = _example_config()
        args = hmdfs.hmdfs_recovery_script_args(config)
        self.assertEqual(len(args), 29)
        self.assertEqual(args[:9], [
            "/mnt/tbdisk/horcrux-runs/hmdfs_campaign1",
            "/mnt/tbdisk/horcrux-runs/hmdfs_campaign1",
            "/root/hmdfs_campaign1.fuzzer.json",
            "merge_view",
            "/home/HorcruxSourceCode/hmdfs_agent_local3",
            "hmdfs_agent_local3",
            ";".join(config.campaign.cids),
            "127.0.0.1",
            "12345",
        ])
        self.assertEqual(args[9:14], ["10m", "72h", "720", "480", "10"])
        self.assertEqual(args[14:17], list(config.campaign.mounts))
        self.assertEqual(args[17:20], list(config.campaign.sources))
        self.assertEqual(args[20:23], list(config.campaign.caches))
        self.assertEqual(args[23:26], list(config.campaign.baselines))
        self.assertEqual(args[26:29], list(config.campaign.agent_logs))

    def test_build_hmdfs_recovery_invocation_uses_hmdfs_guest_script(self):
        config = _example_config()
        invocation = hmdfs.build_hmdfs_recovery_invocation(config)
        self.assertEqual(invocation.script_path,
                         os.path.join(HERE, "hmdfs_vm_guest_recover.sh"))
        self.assertEqual(list(invocation.args),
                         hmdfs.hmdfs_recovery_script_args(config))

        custom = hmdfs.build_hmdfs_recovery_invocation(
            config, script_dir="/custom/dir")
        self.assertEqual(custom.script_path,
                         os.path.join("/custom/dir",
                                      "hmdfs_vm_guest_recover.sh"))


class HmdfsCliTests(unittest.TestCase):
    def test_main_missing_config_returns_config_error(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = hmdfs.main(["--config", "/no/such/config.json"])
        self.assertEqual(code, core.EXIT_CONFIG)
        self.assertIn("config error", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
