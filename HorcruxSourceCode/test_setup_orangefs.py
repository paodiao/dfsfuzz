#!/usr/bin/env python3
"""Unit tests for restore/setup_orangefs.py."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from restore import setup_orangefs as ofs


class OrangefsSetupValidationTests(unittest.TestCase):
    def test_validate_servers_accepts_three_distinct_ipv4(self):
        got = ofs.validate_servers(["127.0.0.2", "127.0.0.3", "127.0.0.4"])
        self.assertEqual(got, ["127.0.0.2", "127.0.0.3", "127.0.0.4"])

    def test_validate_servers_rejects_duplicate_and_invalid(self):
        with self.assertRaises(SystemExit):
            ofs.validate_servers(["127.0.0.2", "127.0.0.2", "127.0.0.4"])
        with self.assertRaises(SystemExit):
            ofs.validate_servers(["127.0.0.2", "not-an-ip", "127.0.0.4"])
        with self.assertRaises(SystemExit):
            ofs.validate_servers(["127.0.0.2", "127.0.0.3"])

    def test_validate_port_bounds(self):
        self.assertEqual(ofs.validate_port(3334), 3334)
        for bad in (0, -1, 65536, True):
            with self.assertRaises(SystemExit):
                ofs.validate_port(bad)

    def test_validate_fs_and_top_names(self):
        self.assertEqual(ofs.validate_fs_name("orangefs"), "orangefs")
        self.assertEqual(ofs.validate_top_name("test_dfs_fuzzer"), "test_dfs_fuzzer")
        for bad in ("", "bad/name", "bad name", " orangefs", "-orangefs", ".", "..", "<FILL_FS>"):
            with self.assertRaises(SystemExit):
                ofs.validate_fs_name(bad)
        for bad in ("", "a/b", "..", ".", "-top", "bad top", " top", "<FILL_TOP>"):
            with self.assertRaises(SystemExit):
                ofs.validate_top_name(bad)

    def test_validate_layout_rejects_overlaps_and_placeholders(self):
        mounts = ["/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC"]
        fifos = ["/root/shm-A", "/root/shm-B", "/root/shm-C"]
        ofs.validate_layout(mounts, fifos, "/var/lib/horcrux-orangefs",
                            seed_source="/home/baseline/orangefs")

        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                ["/mnt/ofsA", "/mnt/ofsA/sub", "/mnt/ofsC"],
                fifos, "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, fifos, "/mnt/ofsB/srv")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, ["/var/lib/horcrux-orangefs/fifoA", "/root/shm-B", "/root/shm-C"],
                "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, fifos, "/var/lib/horcrux-orangefs",
                seed_source="/mnt/ofsC/seed")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                ["<FILL_M0>", "/mnt/ofsB", "/mnt/ofsC"],
                fifos, "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, ["/root/f", "/root/f/sub", "/root/shm-C"],
                "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, [ofs.AREAS_FIFO, "/root/shm-B", "/root/shm-C"],
                "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, fifos, "/var/lib/horcrux-orangefs",
                seed_source="/root/shm-A/seed")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                ["/mnt/ofs A", "/mnt/ofsB", "/mnt/ofsC"],
                fifos, "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                [ofs.AREAS_FIFO, "/mnt/ofsB", "/mnt/ofsC"],
                fifos, "/var/lib/horcrux-orangefs")
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, fifos, ofs.COLLECT_FIFO)
        with self.assertRaises(SystemExit):
            ofs.validate_layout(
                mounts, fifos, "/var/lib/horcrux-orangefs",
                seed_source=ofs.POOL_FILE)

    def test_render_server_conf_has_three_servers_and_disjoint_storage(self):
        conf = ofs.render_server_conf(
            ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
            3334,
            "orangefs",
            "/var/lib/horcrux-orangefs",
        )
        self.assertIn("Alias 127.0.0.2 tcp://127.0.0.2:3334", conf)
        self.assertIn("Alias 127.0.0.3 tcp://127.0.0.3:3334", conf)
        self.assertIn("Alias 127.0.0.4 tcp://127.0.0.4:3334", conf)
        self.assertIn("DataStorageSpace /var/lib/horcrux-orangefs/s0/data", conf)
        self.assertIn("DataStorageSpace /var/lib/horcrux-orangefs/s1/data", conf)
        self.assertIn("DataStorageSpace /var/lib/horcrux-orangefs/s2/data", conf)
        self.assertIn("TCPBindSpecific yes", conf)
        self.assertIn("DistrDirServersInitial 3", conf)
        self.assertIn("DistrDirServersMax 3", conf)
        self.assertIn("Range 127.0.0.2 3-1537228672809129300", conf)
        self.assertIn("Range 127.0.0.4 7686143364045646505-9223372036854775806", conf)

    def test_mount_info_matching(self):
        good = {
            "target": "/mnt/ofsA",
            "fstype": "fuse",
            "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs",
        }
        self.assertTrue(ofs.is_orangefs_mount_info(good, "orangefs"))
        self.assertEqual(
            ofs.source_fs_name("pvfs2fuse#tcp://127.0.0.2:3334/orangefs/"),
            "orangefs")
        self.assertFalse(ofs.is_orangefs_mount_info(good, "otherfs"))
        self.assertFalse(ofs.is_orangefs_mount_info(
            {"target": "/mnt/ofsA", "fstype": "fuse", "source": "fuse.other"},
            "orangefs"))
        self.assertFalse(ofs.is_orangefs_mount_info(
            {"target": "/mnt/ofsA", "fstype": "ext4",
             "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs"},
            "orangefs"))

    def test_check_ucov_binaries_requires_horcrux_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = os.path.join(tmp, "bin")
            stock_so = os.path.join(tmp, "stock_libucov.so")
            horcrux_so = os.path.join(tmp, "horcrux_libucov.so")
            with open(fake_bin, "wb") as handle:
                handle.write(b"\x7fELF")
            with open(stock_so, "wb") as handle:
                handle.write(b"stock ucov without markers")
            with open(horcrux_so, "wb") as handle:
                handle.write(b"UCOV_ROLE\0UCOV_SPEC_FIFO\0UCOV_SPEC_SHMS\0")

            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(
                     ofs, "capture",
                     return_value="\tlibucov.so => %s (0x0)\n" % stock_so,
                 ):
                with self.assertRaises(SystemExit):
                    ofs.check_ucov_binaries(fake_bin, fake_bin)

            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(
                     ofs, "capture",
                     return_value="\tlibucov.so => not found\n",
                 ):
                with self.assertRaises(SystemExit):
                    ofs.check_ucov_binaries(fake_bin, fake_bin)

            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(
                     ofs, "capture",
                     return_value="\tlibucov.so => %s (0x0)\n" % horcrux_so,
                 ):
                resolved = ofs.check_ucov_binaries(fake_bin, fake_bin)
                self.assertEqual(resolved, os.path.realpath(horcrux_so))

    def test_mount_clients_refuses_non_empty_unmounted_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            m0 = os.path.join(tmp, "m0")
            m1 = os.path.join(tmp, "m1")
            m2 = os.path.join(tmp, "m2")
            os.makedirs(m0)
            with open(os.path.join(m0, "leftover"), "w", encoding="utf-8") as h:
                h.write("x")
            with mock.patch.object(ofs, "is_mounted", return_value=False):
                with self.assertRaises(SystemExit):
                    ofs.mount_clients(
                        [m0, m1, m2],
                        ["/root/a", "/root/b", "/root/c"],
                        ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                        3334,
                        "orangefs",
                        "/opt/orangefs/bin/pvfs2fuse",
                        {"client": list(range(16))},
                        asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                    )

    def test_mount_clients_refuses_overmount_and_passes_zero_timeouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            m0 = os.path.join(tmp, "m0")
            m1 = os.path.join(tmp, "m1")
            m2 = os.path.join(tmp, "m2")
            with mock.patch.object(ofs, "is_mounted", return_value=True):
                with self.assertRaises(SystemExit):
                    ofs.mount_clients(
                        [m0, m1, m2],
                        ["/root/a", "/root/b", "/root/c"],
                        ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                        3334,
                        "orangefs",
                        "/opt/orangefs/bin/pvfs2fuse",
                        {"client": list(range(16))},
                        asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                    )

            seen_calls = []
            with mock.patch.object(ofs, "is_mounted", return_value=False), \
                 mock.patch.object(
                     ofs, "run",
                     side_effect=lambda cmd, **kw: seen_calls.append(
                         (cmd, kw["env"]))), \
                 mock.patch.object(
                     ofs, "mountinfo_exact",
                     side_effect=lambda m: {
                         "target": m,
                         "fstype": "fuse",
                         "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs",
                     }):
                ofs.mount_clients(
                    [m0, m1, m2],
                    ["/root/a", "/root/b", "/root/c"],
                    ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                    3334,
                    "orangefs",
                    "/opt/orangefs/bin/pvfs2fuse",
                    {"client": list(range(16))},
                    asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                    server_root=tmp,
                )
            self.assertEqual(len(seen_calls), 3)
            for idx, (mount, (cmd, env)) in enumerate(
                    zip([m0, m1, m2], seen_calls)):
                self.assertNotIn("fs_spec=", cmd[-1])
                self.assertIn("entry_timeout=0", cmd[-1])
                self.assertIn("negative_timeout=0", cmd[-1])
                self.assertIn("attr_timeout=0", cmd[-1])
                tab_path = env.get("PVFS2TAB_FILE")
                self.assertEqual(tab_path, ofs.client_tab_path(tmp, idx))
                with open(tab_path, "r", encoding="utf-8") as handle:
                    self.assertEqual(
                        handle.read(),
                        "tcp://127.0.0.2:3334/orangefs %s pvfs2 "
                        "defaults,noauto 0 0\n" % mount,
                    )

    def test_render_pvfs2tab_rejects_whitespace(self):
        with self.assertRaises(SystemExit):
            ofs.render_pvfs2tab("127.0.0.2", 3334, "orangefs", "/mnt/bad dir")

    def test_unmount_client_falls_back_to_umount_without_fusermount(self):
        seen_cmds = []
        mounted = [True]

        def fake_run(cmd, **kw):
            seen_cmds.append(cmd)
            if cmd[0] == "umount":
                mounted[0] = False
            return mock.Mock(returncode=0)

        with mock.patch.object(
            ofs, "mountinfo_exact",
            return_value={"target": "/mnt/ofsA", "fstype": "fuse",
                          "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs"},
        ), mock.patch.object(
            ofs, "command_path",
            side_effect=lambda name: None if name == "fusermount" else "/bin/" + name,
        ), mock.patch.object(
            ofs, "is_mounted", side_effect=lambda _m: mounted[0],
        ), mock.patch.object(ofs, "run", side_effect=fake_run):
            ofs.unmount_client("/mnt/ofsA")

        self.assertEqual(seen_cmds, [["umount", "/mnt/ofsA"]])

    def test_unmount_client_refuses_non_orangefs_mount(self):
        with mock.patch.object(
            ofs, "mountinfo_exact",
            return_value={"target": "/mnt/ofsA", "fstype": "ext4",
                          "source": "/dev/sda1"},
        ):
            with self.assertRaises(SystemExit):
                ofs.unmount_client("/mnt/ofsA")

    def test_format_pass_unsets_ucov_role_daemon_pass_sets_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []
            with mock.patch.object(
                ofs, "run",
                side_effect=lambda cmd, **kw: seen.append((cmd, kw["env"])),
            ), mock.patch.object(ofs, "_wait_tcp_port", return_value=True):
                ofs.format_and_start_servers(
                    ["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                    3334,
                    "orangefs",
                    tmp,
                    "/opt/orangefs/sbin/pvfs2-server",
                    asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                )
            self.assertEqual(len(seen), 6)
            for cmd, env in seen[:3]:
                self.assertIn("-f", cmd)
                self.assertNotIn("UCOV_ROLE", env)
            for cmd, env in seen[3:]:
                self.assertNotIn("-f", cmd)
                self.assertEqual(env.get("UCOV_ROLE"), "server")

    def test_verify_cluster_rejects_fs_spec_missing_pvfs2tab_and_bad_opts(self):
        mounts = ["/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC"]
        fifos = ["/root/shm-A", "/root/shm-B", "/root/shm-C"]
        servers = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]

        def run_verify(fuse_argv, fuse_env):
            with mock.patch.object(ofs, "load_pool", return_value={"server": list(range(16)), "client": list(range(16, 32))}), \
                 mock.patch.object(ofs, "broker_pid_alive", return_value=True), \
                 mock.patch.object(ofs, "mountinfo_exact", side_effect=lambda m: {
                     "target": m, "fstype": "fuse",
                     "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs"}), \
                 mock.patch.object(ofs.os, "stat"), \
                 mock.patch.object(ofs.os, "listdir", return_value=[]), \
                 mock.patch.object(ofs.os.path, "isdir", return_value=True), \
                 mock.patch.object(ofs, "server_processes_by_alias",
                                   return_value={ip: [100 + i] for i, ip in enumerate(servers)}), \
                 mock.patch.object(ofs, "_wait_tcp_port", return_value=True), \
                 mock.patch.object(ofs, "_proc_has_libucov", return_value=True), \
                 mock.patch.object(ofs, "_proc_sysv_count", return_value=16), \
                 mock.patch.object(ofs, "fuse_processes_by_fifo",
                                   return_value={f: [200 + i] for i, f in enumerate(fifos)}), \
                 mock.patch.object(ofs, "_proc_cmdline", side_effect=lambda pid: fuse_argv(pid)), \
                 mock.patch.object(ofs, "_proc_environ", side_effect=lambda pid: (
                     {"UCOV_ROLE": "server"} if pid < 200 else fuse_env(pid))):
                ofs.verify_cluster(mounts, fifos, servers, 3334, "orangefs",
                                   "/var/lib/horcrux-orangefs", "test_dfs_fuzzer")

        good_shms = ",".join(str(x) for x in range(16, 32))
        good_argv = lambda pid: [
            "/opt/orangefs/bin/pvfs2fuse", mounts[pid - 200], "-o",
            "entry_timeout=0,negative_timeout=0,attr_timeout=0"]
        good_env = lambda pid: {
            "UCOV_SPEC_SHMS": good_shms,
            "PVFS2TAB_FILE": "/var/lib/horcrux-orangefs/pvfs2tab-c%d" % (pid - 200),
        }
        run_verify(good_argv, good_env)

        # Missing PVFS2TAB_FILE fails.
        with self.assertRaises(SystemExit):
            run_verify(good_argv, lambda _pid: {"UCOV_SPEC_SHMS": good_shms})
        # Legacy -o fs_spec= fails.
        with self.assertRaises(SystemExit):
            run_verify(
                lambda pid: [
                    "/opt/orangefs/bin/pvfs2fuse", mounts[pid - 200], "-o",
                    "fs_spec=tcp://127.0.0.2:3334/orangefs,entry_timeout=0,negative_timeout=0,attr_timeout=0"],
                good_env)
        # Missing entry_timeout=0 fails.
        with self.assertRaises(SystemExit):
            run_verify(
                lambda pid: ["/opt/orangefs/bin/pvfs2fuse", mounts[pid - 200], "-o", "attr_timeout=0"],
                good_env)
        # Mismatched mount in cmdline fails.
        with self.assertRaises(SystemExit):
            run_verify(
                lambda _pid: ["/opt/orangefs/bin/pvfs2fuse", "/mnt/other", "-o",
                              "entry_timeout=0,negative_timeout=0,attr_timeout=0"],
                good_env)

    def test_cli_dry_run_and_flag_gates(self):
        rc = ofs.main(["--dry-run"])
        self.assertEqual(rc, 0)
        with self.assertRaises(SystemExit):
            ofs.main(["--reset-ucov"])
        with self.assertRaises(SystemExit):
            ofs.main(["--seed-source", "/home/baseline/orangefs"])


if __name__ == "__main__":
    unittest.main()
