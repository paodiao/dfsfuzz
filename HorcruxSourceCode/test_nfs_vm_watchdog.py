import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

import nfs_vm_watchdog as nfs
import vm_watchdog_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE_PATH = os.path.join(HERE, "nfs_vm_watchdog.example.json")


def _example_payload():
    with open(EXAMPLE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _example_config():
    return nfs.parse_nfs_config_payload(_example_payload())


class NfsConfigTests(unittest.TestCase):
    def test_example_config_parses(self):
        config = _example_config()
        self.assertIsInstance(config, core.VmWatchdogConfig)
        self.assertEqual(config.name, "nfs-vm2")
        self.assertEqual(config.qemu.lock_file, "/run/horcrux-nfs-vm2.lock")
        self.assertEqual(config.ssh.password, "<VM_ROOT_PASSWORD>")
        self.assertEqual(config.ssh.options, ())
        self.assertEqual(config.probe.interval_sec, 60.0)
        self.assertEqual(config.probe.failure_threshold, 3)
        self.assertEqual(config.recovery.max_attempts, 3)
        self.assertEqual(config.recovery.command_timeout_sec, 900.0)
        self.assertEqual(config.campaign.mounts,
                         ("/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"))
        self.assertEqual(config.campaign.export_top,
                         "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer")

    def test_requires_campaign_section_and_rejects_extra(self):
        payload = _example_payload()
        del payload["campaign"]
        with self.assertRaises(core.ConfigError):
            nfs.parse_nfs_config_payload(payload)

        payload = _example_payload()
        payload["extra"] = 1
        with self.assertRaises(core.ConfigError):
            nfs.parse_nfs_config_payload(payload)

        payload = _example_payload()
        payload["campaign"]["extra"] = 1
        with self.assertRaises(core.ConfigError):
            nfs.parse_nfs_config_payload(payload)

        payload = _example_payload()
        del payload["campaign"]["top_marker"]
        with self.assertRaises(core.ConfigError):
            nfs.parse_nfs_config_payload(payload)

        payload = _example_payload()
        payload["campaign"] = []
        with self.assertRaises(core.ConfigError):
            nfs.parse_nfs_config_payload(payload)

    def test_rejects_bad_campaign_fields(self):
        fields = [
            ("mounts", ["/a", "/a", "/c"]),
            ("server_ips", ["127.0.0.2", "127.0.0.2", "127.0.0.4"]),
            ("hostnames", ["nfsA", "nfsB"]),
            ("export_top", "relative"),
            ("baseline", "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer/sub"),
            ("top_marker", "a/b"),
            ("top_marker", "not_present"),
            ("mount_opts", "a\nb"),
            ("mount_opts", "-o nostrict"),
            ("segment_sec", ""),
            ("segment_sec", "10x"),
            ("segment_sec", "0"),
            ("segment_sec", "12m"),
            ("total_fuzz_sec", "-1h"),
            ("total_fuzz_sec", "72x"),
            ("segment_sec", "1e400h"),
            ("total_fuzz_sec", "infh"),
            ("run_dir", "/mnt/a\nb"),
            ("run_dir", "/mnt/../run"),
            ("run_dir", "/mnt/run/"),
            ("feedback_dir", "relative/path"),
            ("mounts", ["/mnt/nfsA/", "/mnt/nfsB", "/mnt/nfsC"]),
            ("mounts", ["/mnt/nfsA", "/mnt/../nfsA", "/mnt/nfsC"]),
            ("export_top", "/mnt/tbdisk/horcrux-nfs/other"),
            ("export_top", "/mnt/tbdisk/horcrux-nfs/../horcrux-nfs/test_dfs_fuzzer"),
        ]
        for key, value in fields:
            with self.subTest(key=key, value=value):
                payload = _example_payload()
                payload["campaign"][key] = value
                with self.assertRaises(core.ConfigError):
                    nfs.parse_nfs_config_payload(payload)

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
                    nfs.parse_nfs_config_payload(payload)

    def test_accepts_zero_unlimited_total_and_zero_hard_age(self):
        payload = _example_payload()
        payload["campaign"]["total_fuzz_sec"] = "0"
        payload["campaign"]["hard_mount_age_sec"] = 0
        config = nfs.parse_nfs_config_payload(payload)
        self.assertEqual(config.campaign.total_fuzz_sec, "0")
        self.assertEqual(config.campaign.hard_mount_age_sec, 0.0)

    def test_duration_import_failure_is_config_error(self):
        with mock.patch("builtins.__import__",
                        side_effect=ImportError("missing config")):
            with self.assertRaises(core.ConfigError) as caught:
                nfs._duration_field("10m", "campaign.segment_sec")
        self.assertIn("config.py", str(caught.exception))

    def test_load_nfs_config_file_and_bad_json(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(_example_payload(), handle)
            self.assertEqual(nfs.load_nfs_config(path).name, "nfs-vm2")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(core.ConfigError):
                nfs.load_nfs_config(path)
            with self.assertRaises(core.ConfigError):
                nfs.load_nfs_config(os.path.join(temp, "missing.json"))


class NfsRecoveryInvocationTests(unittest.TestCase):
    def test_recovery_script_args_order_and_values(self):
        args = nfs.nfs_recovery_script_args(_example_config())
        self.assertEqual(len(args), 21)
        self.assertEqual(args[:7], [
            "/mnt/tbdisk/horcrux-runs/nfs_campaign1",
            "/mnt/tbdisk/horcrux-runs/nfs_campaign1",
            "/root/nfs_campaign1.fuzzer.json",
            "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer",
            "/home/baseline/nfs",
            "test_dfs_fuzzer",
            "vers=4.2,timeo=1,retrans=1,soft",
        ])
        self.assertEqual(args[7:12], ["10m", "72h", "720", "420", "10"])
        self.assertEqual(args[12:15], ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"])
        self.assertEqual(args[15:18], ["127.0.0.2", "127.0.0.3", "127.0.0.4"])
        self.assertEqual(args[18:21], ["nfsA", "nfsB", "nfsC"])

    def test_build_nfs_recovery_invocation_uses_nfs_guest_script(self):
        config = _example_config()
        invocation = nfs.build_nfs_recovery_invocation(config)
        self.assertEqual(invocation.script_path,
                         os.path.join(HERE, "nfs_vm_guest_recover.sh"))
        self.assertEqual(list(invocation.args),
                         nfs.nfs_recovery_script_args(config))

        custom = nfs.build_nfs_recovery_invocation(
            config, script_dir="/custom/dir")
        self.assertEqual(custom.script_path,
                         os.path.join("/custom/dir",
                                      "nfs_vm_guest_recover.sh"))


class NfsCliTests(unittest.TestCase):
    def test_main_missing_config_returns_config_error(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = nfs.main(["--config", "/no/such/config.json"])
        self.assertEqual(code, core.EXIT_CONFIG)
        self.assertIn("config error", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
