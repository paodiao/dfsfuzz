import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from restore import setup_nfs as setup


class SetupNfsTest(unittest.TestCase):
    def test_parse_dry_run_defaults(self):
        args = setup.parse_args([
            "--export-top", "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer",
            "--baseline", "/mnt/tbdisk/horcrux-nfs-baseline",
            "--dry-run",
        ])
        self.assertEqual(args.mounts, ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"])
        self.assertEqual(args.server_ips,
                         ["127.0.0.2", "127.0.0.3", "127.0.0.4"])
        self.assertEqual(args.hostnames, ["nfsA", "nfsB", "nfsC"])
        self.assertEqual(args.mount_opts, "vers=4.2,timeo=1,retrans=1,soft")
        self.assertEqual(args.mount_timeout_sec, 30.0)
        self.assertEqual(args.umount_timeout_sec, 30.0)
        self.assertEqual(args.verify_timeout_sec, 15.0)

    def test_parse_rejects_bad_marker_or_duplicates(self):
        with self.assertRaises(SystemExit):
            setup.parse_args([
                "--export-top", "/mnt/nfs/wrong_name",
                "--baseline", "/mnt/nfs-baseline",
                "--dry-run",
            ])
        with self.assertRaises(SystemExit):
            setup.parse_args([
                "--mounts", "/a", "/a", "/c",
                "--export-top", "/mnt/nfs/test_dfs_fuzzer",
                "--baseline", "/mnt/nfs-baseline",
                "--dry-run",
            ])

    def test_health_checks_mount_and_optional_clients(self):
        mounts = ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"]
        ips = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]

        def entry(path):
            ip = ips[mounts.index(path)]
            return {"target": path, "fstype": "nfs4",
                    "source": "%s:/" % ip,
                    "options": "addr=%s,vers=4.2" % ip}

        with mock.patch.object(setup, "nfsd_threads", return_value=8), \
                mock.patch.object(
                    setup, "mountinfo_exact", side_effect=entry):
            healthy, errors = setup.health(mounts, ips)
        self.assertTrue(healthy, errors)

        with mock.patch.object(setup, "nfsd_threads", return_value=8), \
                mock.patch.object(
                    setup, "mountinfo_exact",
                    return_value={"target": "/mnt/nfsA",
                                  "fstype": "ext4",
                                  "source": "/dev/sda", "options": ""}):
            healthy, errors = setup.health(["/mnt/nfsA"], ["127.0.0.2"])
        self.assertFalse(healthy)
        self.assertTrue(errors)

    def test_health_checks_clients_when_requested(self):
        mounts = ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"]
        ips = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
        infos = {
            m: {"target": m, "fstype": "nfs4",
                "source": "%s:/" % ip, "options": "addr=%s" % ip}
            for m, ip in zip(mounts, ips)
        }
        with mock.patch.object(setup, "nfsd_threads", return_value=8), \
                mock.patch.object(
                    setup, "mountinfo_exact",
                    side_effect=lambda path: infos[path]), \
                mock.patch.object(
                    setup, "nfsfs_servers_text",
                    return_value=" ".join(ips)), \
                mock.patch.object(
                    setup, "nfsd_client_names",
                    return_value=["Linux NFSv4.2 nfsA",
                                  "Linux NFSv4.2 nfsB",
                                  "Linux NFSv4.2 nfsC"]), \
                mock.patch.object(setup, "export_visible", return_value=True):
            healthy, errors = setup.health(
                mounts, ips, export_top="/mnt/export/test_dfs_fuzzer",
                check_clients=True, check_export=True,
                hostnames=["nfsA", "nfsB", "nfsC"])
        self.assertTrue(healthy, errors)

    def test_mount_client_uses_uts_and_loopback(self):
        with mock.patch.object(setup, "is_mounted", return_value=False), \
                mock.patch.object(setup.os.path, "isdir", return_value=True), \
                mock.patch.object(setup.os, "listdir", return_value=[]), \
                mock.patch.object(setup, "run") as run:
            setup._mount_client("/mnt/nfsA", "127.0.0.2", "nfsA",
                                "vers=4.2,timeo=1,retrans=1,soft", 120.0)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["unshare", "--uts", "sh"])
        script = command[4]
        self.assertIn("hostname nfsA", script)
        self.assertIn("127.0.0.2:/", script)
        self.assertIn("/mnt/nfsA", script)

    def test_umount_falls_back_to_lazy(self):
        state = [True, False]

        def mounted(_path):
            value = state[0]
            if len(state) > 1:
                state.pop(0)
            return value

        info = {"target": "/mnt/nfsA", "fstype": "nfs4",
                "source": "127.0.0.2:/", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted", side_effect=mounted), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log") as log:
            setup._umount("/mnt/nfsA", 30.0, allow_lazy=True)
        self.assertEqual([c.args[0][:2] for c in run.call_args_list],
                         [["umount", "-f"], ["umount", "-l"]])
        self.assertTrue(any(
            "lazy-unmounted" in call.args[0] and
            "old NFS state may linger" in call.args[0]
            for call in log.call_args_list))

    def test_lazy_umount_requires_opt_in(self):
        info = {"target": "/mnt/nfsA", "fstype": "nfs4",
                "source": "127.0.0.2:/", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted", return_value=True), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup._umount("/mnt/nfsA", 30.0)
        self.assertEqual([c.args[0][:2] for c in run.call_args_list],
                         [["umount", "-f"]])

    def test_umount_refuses_non_nfs_mount(self):
        info = {"target": "/mnt/nfsA", "fstype": "ext4",
                "source": "/dev/sda", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup._umount("/mnt/nfsA", 30.0)
        run.assert_not_called()

    def test_umount_timeout_after_mount_disappeared(self):
        info = {"target": "/mnt/nfsA", "fstype": "nfs4",
                "source": "127.0.0.2:/", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted", return_value=False), \
                mock.patch.object(
                    setup, "run",
                    side_effect=RuntimeError("timed out")), \
                mock.patch.object(setup, "log"):
            setup._umount("/mnt/nfsA", 30.0)

    def test_is_mounted_is_exact_and_normalizes_trailing_slash(self):
        lines = [
            "10 1 0:40 / /mnt rw,relatime shared:1 - ext4 /dev/sda rw\n",
            "11 1 0:41 / /mnt/nfsA rw,relatime shared:2 - nfs4 127.0.0.2:/ rw\n",
        ]
        handle = mock.mock_open()
        handle.return_value.readlines.return_value = lines
        with mock.patch("builtins.open", handle):
            self.assertTrue(setup.is_mounted("/mnt/nfsA"))
            self.assertTrue(setup.is_mounted("/mnt/nfsA/"))
            self.assertFalse(setup.is_mounted("/mnt/nfsB"))

    def test_seed_rejects_source_inside_mount(self):
        with tempfile.TemporaryDirectory() as temp:
            source = os.path.join(temp, "mnt", "seed")
            os.makedirs(source)
            export_top = os.path.join(temp, "export", "test_dfs_fuzzer")
            baseline = os.path.join(temp, "baseline")
            with mock.patch.object(setup, "log"):
                with self.assertRaises(SystemExit):
                    setup.seed_tree(
                        export_top, baseline, "test_dfs_fuzzer",
                        source, [os.path.join(temp, "mnt")],
                        ["127.0.0.2"], ["nfsA"])

    def test_nfsd_threads_handles_missing_file(self):
        with mock.patch("builtins.open", side_effect=OSError("missing")):
            self.assertEqual(setup.nfsd_threads(), 0)

    def test_export_visible_accepts_parent_export_root(self):
        with mock.patch.object(
                setup, "capture",
                return_value="/mnt/tbdisk/horcrux-nfs\n"), \
                mock.patch.object(setup.os.path, "realpath",
                                  side_effect=lambda p: p):
            self.assertTrue(setup.export_visible(
                "/mnt/tbdisk/horcrux-nfs/test_dfs_fuzzer"))
            self.assertFalse(setup.export_visible(
                "/mnt/tbdisk/other/test_dfs_fuzzer"))


if __name__ == "__main__":
    unittest.main()
