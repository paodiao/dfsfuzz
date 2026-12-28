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
        with tempfile.TemporaryDirectory() as tmp:
            srv_root = "/var/lib/horcrux-orangefs-test-isolated"
            rc = ofs.main(["--server-root", srv_root, "--dry-run"])
            self.assertEqual(rc, 0)
            rc2 = ofs.main([
                "--restore-storage", "--server-root", srv_root,
                "--baseline", "/home/baseline/orangefs", "--dry-run",
            ])
            self.assertEqual(rc2, 0)
            with self.assertRaises(SystemExit):
                ofs.main(["--reset-ucov"])
            with self.assertRaises(SystemExit):
                ofs.main(["--seed-source", "/home/baseline/orangefs"])
            with self.assertRaises(SystemExit):
                ofs.main(["--restore-storage"])
            with self.assertRaises(SystemExit):
                ofs.main(["--baseline", "/home/baseline/orangefs"])
            for bad_snap in (
                srv_root,
                srv_root + "/s0",
                srv_root + "/logs",
                srv_root + "/seed-mnt",
                srv_root + "/orangefs-server.conf",
                srv_root + "/cluster_meta.json",
                srv_root + "/restore.lock",
                srv_root + "/pvfs2tab-c0",
                "/home/baseline/orangefs",
            ):
                with self.assertRaises(SystemExit, msg=bad_snap):
                    ofs.main([
                        "--restore-storage", "--server-root", srv_root,
                        "--baseline", "/home/baseline/orangefs",
                        "--snapshot-dir", bad_snap, "--dry-run",
                    ])

    def test_cluster_meta_and_snapshot_stamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv_root = os.path.join(tmp, "srv")
            base_dir = os.path.join(tmp, "base")
            os.makedirs(os.path.join(base_dir, "d1"))
            f1 = os.path.join(base_dir, "d1", "a.txt")
            with open(f1, "wb") as handle:
                handle.write(b"hello")

            ofs.write_cluster_meta(
                srv_root,
                mounts=["/mnt/xA", "/mnt/xB", "/mnt/xC"],
                fifos=["/root/fA", "/root/fB", "/root/fC"],
                servers=["127.0.0.12", "127.0.0.13", "127.0.0.14"],
                port=3344,
                fs_name="ofs2",
                server_bin="/opt/orangefs/sbin/pvfs2-server",
                fuse_bin="/opt/orangefs/bin/pvfs2fuse",
                top_name="custom_top",
                asan_options="detect_leaks=0",
            )
            args = ofs._parse_args([
                "--restore-storage", "--server-root", srv_root,
                "--baseline", base_dir,
            ])
            with mock.patch.object(ofs, "path_is_absolute", side_effect=lambda _l, v: v):
                cfg = ofs._resolve_cluster_args(args)
            self.assertEqual(cfg["mounts"], ["/mnt/xA", "/mnt/xB", "/mnt/xC"])
            self.assertEqual(cfg["port"], 3344)
            self.assertEqual(cfg["fs_name"], "ofs2")
            self.assertEqual(cfg["top_name"], "custom_top")

            # Malformed cluster_meta.json types must die cleanly, never coerce bool/null.
            meta_path = ofs.cluster_meta_path(srv_root)
            for bad_meta in (
                '{"port": true}\n',
                '{"fs_name": null}\n',
                '{"mounts": "not-a-list"}\n',
            ):
                with open(meta_path, "w", encoding="utf-8") as handle:
                    handle.write(bad_meta)
                with mock.patch.object(ofs, "path_is_absolute", side_effect=lambda _l, v: v):
                    with self.assertRaises(SystemExit):
                        ofs._resolve_cluster_args(args)

            conf = ofs.render_server_conf(
                ["127.0.0.2", "127.0.0.3", "127.0.0.4"], 3334, "orangefs", "/var/lib/horcrux-orangefs")
            s1 = ofs.compute_snapshot_stamp(conf, "test_dfs_fuzzer", base_dir)
            s2 = ofs.compute_snapshot_stamp(conf, "test_dfs_fuzzer", base_dir)
            self.assertEqual(s1, s2)
            s_top = ofs.compute_snapshot_stamp(conf, "other_top", base_dir)
            self.assertNotEqual(s1, s_top)

            # Directory symlinks must affect the stamp (not silently ignored by os.walk).
            dir_link = os.path.join(base_dir, "link_to_d1")
            try:
                os.symlink(os.path.join(base_dir, "d1"), dir_link, target_is_directory=True)
            except OSError:
                pass
            else:
                s_link = ofs.compute_snapshot_stamp(conf, "test_dfs_fuzzer", base_dir)
                self.assertNotEqual(s1, s_link)
                os.unlink(dir_link)

            with open(f1, "wb") as handle:
                handle.write(b"hello-changed")
            s3 = ofs.compute_snapshot_stamp(conf, "test_dfs_fuzzer", base_dir)
            self.assertNotEqual(s1, s3)

    def test_stop_servers_strict_fails_without_sigkill(self):
        with mock.patch.object(ofs, "server_processes_by_alias",
                               return_value={"127.0.0.2": [101]}), \
             mock.patch.object(ofs, "_stop_pids", return_value=False) as m_stop:
            with self.assertRaises(SystemExit):
                ofs.stop_servers("/tmp/conf", servers=["127.0.0.2"], strict=True)
            self.assertFalse(m_stop.call_args.kwargs["allow_sigkill"])

    def test_build_storage_snapshot_stops_servers_on_seed_error_and_rolls_back_swap(self):
        servers = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
        pool = {"server": list(range(210)), "client": list(range(210, 226))}
        with tempfile.TemporaryDirectory() as tmp:
            srv_root = os.path.join(tmp, "srv")
            base_dir = os.path.join(tmp, "base")
            snap_dir = os.path.join(srv_root, "storage-baseline")
            os.makedirs(srv_root)
            os.makedirs(base_dir)
            with open(os.path.join(base_dir, "f.txt"), "wb") as handle:
                handle.write(b"abc")

            # 1) Seed rsync failure raises SystemExit -> must stop half-seeded servers.
            seen_enable_ucov = []
            stopped_calls = []

            def fake_format(*a, **kw):
                seen_enable_ucov.append(kw.get("enable_ucov"))
                return ofs.server_conf_path(srv_root)

            def fake_run(cmd, **kw):
                if cmd[0] == "rsync":
                    raise SystemExit(1)
                return mock.Mock(returncode=0)

            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(ofs, "format_and_start_servers", side_effect=fake_format), \
                 mock.patch.object(ofs, "is_mounted", return_value=False), \
                 mock.patch.object(ofs, "mountinfo_exact", return_value={
                     "target": os.path.join(srv_root, "seed-mnt"),
                     "fstype": "fuse",
                     "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs"}), \
                 mock.patch.object(ofs, "fuse_processes_by_mount", return_value={}), \
                 mock.patch.object(ofs, "run", side_effect=fake_run), \
                 mock.patch.object(ofs, "stop_servers", side_effect=lambda *a, **k: stopped_calls.append(k)):
                with self.assertRaises(SystemExit):
                    ofs.build_storage_snapshot(
                        servers, 3334, "orangefs", srv_root,
                        "/opt/orangefs/sbin/pvfs2-server",
                        "/opt/orangefs/bin/pvfs2fuse",
                        "test_dfs_fuzzer", base_dir, pool,
                        asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                        snapshot_dir=snap_dir)
            self.assertEqual(seen_enable_ucov, [False])
            self.assertEqual(stopped_calls, [{"servers": servers, "strict": False}])

            # 2) Interruption between moving old snap and moving tmp snap restores old snap.
            os.makedirs(snap_dir, exist_ok=True)
            marker = os.path.join(snap_dir, "keep.txt")
            with open(marker, "w", encoding="utf-8") as handle:
                handle.write("old-valid")
            for idx in range(3):
                os.makedirs(os.path.join(srv_root, "s%d" % idx, "meta"), exist_ok=True)
                os.makedirs(os.path.join(srv_root, "s%d" % idx, "data"), exist_ok=True)

            real_rename = os.rename
            rename_calls = [0]

            def flaky_rename(src, dst):
                rename_calls[0] += 1
                if rename_calls[0] == 2:
                    raise KeyboardInterrupt()
                return real_rename(src, dst)

            cp_cmds = []

            def fake_run_cp(cmd, **kw):
                if cmd[0] == "cp":
                    cp_cmds.append(cmd)
                return mock.Mock(returncode=0)

            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(ofs, "format_and_start_servers",
                                   return_value=ofs.server_conf_path(srv_root)), \
                 mock.patch.object(ofs, "is_mounted", return_value=False), \
                 mock.patch.object(ofs, "mountinfo_exact", return_value={
                     "target": os.path.join(srv_root, "seed-mnt"),
                     "fstype": "fuse",
                     "source": "pvfs2fuse#tcp://127.0.0.2:3334/orangefs"}), \
                 mock.patch.object(ofs, "fuse_processes_by_mount", return_value={}), \
                 mock.patch.object(ofs, "run", side_effect=fake_run_cp), \
                 mock.patch.object(ofs, "stop_servers"), \
                 mock.patch.object(ofs.os, "rename", side_effect=flaky_rename):
                with self.assertRaises(KeyboardInterrupt):
                    ofs.build_storage_snapshot(
                        servers, 3334, "orangefs", srv_root,
                        "/opt/orangefs/sbin/pvfs2-server",
                        "/opt/orangefs/bin/pvfs2fuse",
                        "test_dfs_fuzzer", base_dir, pool,
                        asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                        snapshot_dir=snap_dir)
            self.assertTrue(os.path.isfile(marker))
            self.assertEqual(len(cp_cmds), 3)
            for cmd in cp_cmds:
                self.assertIn("--sparse=always", cmd)

    def test_restore_storage_from_snapshot_uses_sparse_cp(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv_root = os.path.join(tmp, "srv")
            snap_dir = os.path.join(tmp, "snap")
            for idx in range(3):
                os.makedirs(os.path.join(snap_dir, "s%d" % idx, "meta"))
                os.makedirs(os.path.join(snap_dir, "s%d" % idx, "data"))
            seen = []
            with mock.patch.object(ofs, "require_command"), \
                 mock.patch.object(ofs, "run", side_effect=lambda cmd, **kw: seen.append((cmd, kw))):
                ofs.restore_storage_from_snapshot(srv_root, snap_dir, copy_timeout=None)
            cp_only = [(c, k) for c, k in seen if c[0] == "cp"]
            self.assertEqual(len(cp_only), 3)
            for cmd, kw in cp_only:
                self.assertIn("--sparse=always", cmd)
                self.assertIsNone(kw["timeout"])

    def test_restore_storage_cluster_fast_path_rewrites_conf_and_autobuild(self):
        mounts = ["/mnt/ofsA", "/mnt/ofsB", "/mnt/ofsC"]
        fifos = ["/root/shm-A", "/root/shm-B", "/root/shm-C"]
        servers = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
        pool = {"server": list(range(210)), "client": list(range(210, 226))}

        with tempfile.TemporaryDirectory() as tmp:
            srv_root = os.path.join(tmp, "srv")
            base_dir = os.path.join(tmp, "base")
            snap_dir = os.path.join(srv_root, "storage-baseline")
            os.makedirs(srv_root)
            os.makedirs(base_dir)
            with open(os.path.join(base_dir, "f.txt"), "wb") as handle:
                handle.write(b"abc")

            # 1) Missing snapshot -> auto-build path
            events = []
            with mock.patch.object(ofs, "load_pool", return_value=pool), \
                 mock.patch.object(ofs, "broker_pid_alive", return_value=True), \
                 mock.patch.object(ofs, "unmount_clients", side_effect=lambda *a, **k: events.append("unmount")), \
                 mock.patch.object(ofs, "stop_servers", side_effect=lambda *a, **k: events.append("stop")), \
                 mock.patch.object(ofs, "build_storage_snapshot", side_effect=lambda *a, **k: events.append("build")), \
                 mock.patch.object(ofs, "restore_storage_from_snapshot", side_effect=lambda *a, **k: events.append("restore")), \
                 mock.patch.object(ofs, "refill_server_ucov_areas", side_effect=lambda *a, **k: events.append("refill")), \
                 mock.patch.object(ofs, "start_servers", side_effect=lambda *a, **k: events.append("start")), \
                 mock.patch.object(ofs, "mount_clients", side_effect=lambda *a, **k: events.append("mount")), \
                 mock.patch.object(ofs, "verify_cluster", side_effect=lambda *a, **k: events.append("verify")):
                mode = ofs.restore_storage_cluster(
                    mounts, fifos, servers, 3334, "orangefs", srv_root,
                    "/opt/orangefs/sbin/pvfs2-server",
                    "/opt/orangefs/bin/pvfs2fuse",
                    "test_dfs_fuzzer", base_dir,
                    asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                    snapshot_dir=snap_dir)
            self.assertEqual(mode, "built")
            self.assertEqual(
                events,
                ["unmount", "stop", "build", "refill", "start", "mount", "verify"])

            # 2) Valid snapshot + corrupt/stale on-disk conf -> fast path repairs conf
            conf_text = ofs.render_server_conf(servers, 3334, "orangefs", srv_root)
            conf_file = ofs.server_conf_path(srv_root)
            with open(conf_file, "w", encoding="utf-8") as handle:
                handle.write("CORRUPT")
            for idx in range(3):
                os.makedirs(os.path.join(snap_dir, "s%d" % idx, "meta"), exist_ok=True)
                os.makedirs(os.path.join(snap_dir, "s%d" % idx, "data"), exist_ok=True)
            stamp = ofs.compute_snapshot_stamp(conf_text, "test_dfs_fuzzer", base_dir)
            with open(ofs.storage_stamp_path(snap_dir), "w", encoding="utf-8") as handle:
                handle.write(stamp + "\n")

            events2 = []
            with mock.patch.object(ofs, "load_pool", return_value=pool), \
                 mock.patch.object(ofs, "broker_pid_alive", return_value=True), \
                 mock.patch.object(ofs, "unmount_clients", side_effect=lambda *a, **k: events2.append("unmount")), \
                 mock.patch.object(ofs, "stop_servers", side_effect=lambda *a, **k: events2.append("stop")), \
                 mock.patch.object(ofs, "build_storage_snapshot", side_effect=lambda *a, **k: events2.append("build")), \
                 mock.patch.object(ofs, "restore_storage_from_snapshot", side_effect=lambda *a, **k: events2.append("restore")), \
                 mock.patch.object(ofs, "refill_server_ucov_areas", side_effect=lambda *a, **k: events2.append("refill")), \
                 mock.patch.object(ofs, "start_servers", side_effect=lambda *a, **k: events2.append("start")), \
                 mock.patch.object(ofs, "mount_clients", side_effect=lambda *a, **k: events2.append("mount")), \
                 mock.patch.object(ofs, "verify_cluster", side_effect=lambda *a, **k: events2.append("verify")):
                mode2 = ofs.restore_storage_cluster(
                    mounts, fifos, servers, 3334, "orangefs", srv_root,
                    "/opt/orangefs/sbin/pvfs2-server",
                    "/opt/orangefs/bin/pvfs2fuse",
                    "test_dfs_fuzzer", base_dir,
                    asan_options=ofs.DEFAULT_ASAN_OPTIONS,
                    snapshot_dir=snap_dir,
                    rsync_timeout=0)
            self.assertEqual(mode2, "snapshot")
            self.assertEqual(
                events2,
                ["unmount", "stop", "restore", "refill", "start", "mount", "verify"])
            with open(conf_file, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), conf_text)


if __name__ == "__main__":
    unittest.main()
