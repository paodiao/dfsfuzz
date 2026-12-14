import json
import os
import posixpath
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from restore import setup_glusterfs as setup


class SetupGlusterfsHelpersTest(unittest.TestCase):
    def test_mountinfo_exact_prefers_topmost(self):
        lines = [
            "10 1 0:40 / /mnt/gfsA rw,relatime shared:1 - "
            "fuse.glusterfs 192.168.0.59:/vol1 rw\n",
            "11 1 0:41 / /mnt/gfsA rw,relatime shared:2 - "
            "fuse.glusterfs 192.168.0.59:/vol2 rw\n",
        ]
        handle = mock.mock_open()
        handle.return_value.readlines.return_value = lines
        with mock.patch("builtins.open", handle):
            info = setup.mountinfo_exact("/mnt/gfsA")
        self.assertEqual(info["target"], "/mnt/gfsA")
        self.assertEqual(info["fstype"], "fuse.glusterfs")
        self.assertEqual(info["source"], "192.168.0.59:/vol2")
        with mock.patch("builtins.open", side_effect=OSError("no proc")):
            self.assertIsNone(setup.mountinfo_exact("/mnt/gfsA"))

    def test_remount_stops_fuse_clients_before_validation(self):
        args = SimpleNamespace(
            server="192.168.0.59",
            volume="horcrux-test-volume",
            mounts=["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
            fifos=["/root/a", "/root/b", "/root/c"],
        )
        with mock.patch.object(setup, "fuzzer_running", return_value=False), \
                mock.patch.object(setup, "require_command"), \
                mock.patch.object(setup, "check_ucov_binaries"), \
                mock.patch.object(
                    setup, "force_stop_fuse_clients",
                    return_value=True) as force_stop, \
                mock.patch.object(
                    setup, "is_service_active",
                    side_effect=RuntimeError("stop-after-force-stop")):
            with self.assertRaises(RuntimeError):
                setup.remount_clients(args)
        force_stop.assert_called_once_with(args.fifos)

    def test_source_volume_strips_leading_slash(self):
        self.assertEqual(
            setup.source_volume("192.168.0.59:/horcrux-test-volume"),
            "horcrux-test-volume")
        self.assertEqual(
            setup.source_volume("127.0.0.1:/horcrux-test-volume"),
            "horcrux-test-volume")

    def test_verify_mounts_accepts_same_volume(self):
        infos = {
            path: {
                "target": path,
                "fstype": "fuse.glusterfs",
                "source": "192.168.0.59:/horcrux-test-volume",
                "options": ("rw,relatime,user_id=0,group_id=0,"
                            "default_permissions,allow_other,max_read=131072"),
            }
            for path in ("/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC")
        }
        with mock.patch.object(
                setup, "findmnt_info", side_effect=lambda path: infos[path]), \
                mock.patch.object(setup, "log"):
            setup.verify_mounts(list(infos), "horcrux-test-volume")

    def test_verify_mounts_accepts_userspace_timeout_options(self):
        infos = {
            path: {
                "target": path,
                "fstype": "fuse.glusterfs",
                "source": "192.168.0.59:/horcrux-test-volume",
                "options": "rw",
            }
            for path in ("/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC")
        }
        with mock.patch.object(
                setup, "findmnt_info", side_effect=lambda path: infos[path]), \
                mock.patch.object(setup, "log"):
            setup.verify_mounts(list(infos), "horcrux-test-volume")

    def test_verify_mounts_rejects_wrong_volume(self):
        infos = {
            path: {
                "target": path,
                "fstype": "fuse.glusterfs",
                "source": "192.168.0.59:/other-volume",
                "options": "rw",
            }
            for path in ("/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC")
        }
        with mock.patch.object(
                setup, "findmnt_info", side_effect=lambda path: infos[path]), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.verify_mounts(list(infos), "horcrux-test-volume")

    def test_unmount_ignores_parent_mount(self):
        parent = {
            "target": "/mnt",
            "fstype": "ext4",
            "source": "/dev/sda",
            "options": "rw",
        }
        with mock.patch.object(setup, "findmnt_exact", return_value=parent), \
                mock.patch.object(setup, "run") as run:
            setup.unmount_glusterfs("/mnt/gfsA")
        run.assert_not_called()

    def test_remount_does_not_touch_server_side(self):
        args = SimpleNamespace(
            server="192.168.0.59",
            volume="horcrux-test-volume",
            mounts=["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
            fifos=["/root/shmID-tid-A", "/root/shmID-tid-B",
                   "/root/shmID-tid-C"],
        )
        pool = {"client": list(range(1, 17))}
        with ExitStack() as stack:
            patches = {
                "fuzzer_running": False,
                "is_service_active": True,
                "validate_volume": None,
                "volume_started": True,
                "wait_for_bricks": True,
                "check_pool": pool,
                "broker_pid": 123,
                "check_ucov_binaries": None,
                "check_server_ucov": None,
                "check_server_areas": None,
                "client_shms": "1,2,3",
                "validate_mountpoints": None,
                "force_stop_fuse_clients": True,
                "wait_no_fuse_clients": None,
                "verify_mounts": None,
                "check_fuse_fifos": None,
                "log": None,
            }
            mocks = {name: stack.enter_context(mock.patch.object(
                setup, name, return_value=value))
                for name, value in patches.items()}
            unmount = stack.enter_context(mock.patch.object(
                setup, "unmount_glusterfs"))
            mount_one = stack.enter_context(mock.patch.object(
                setup, "mount_one"))
            for name in ("require_command",):
                stack.enter_context(mock.patch.object(setup, name))
            setup.remount_clients(args)
        self.assertEqual(unmount.call_count, 3)
        self.assertEqual(mount_one.call_count, 3)
        self.assertEqual(mocks["check_fuse_fifos"].call_count, 1)
        self.assertEqual(
            mocks["check_fuse_fifos"].call_args.kwargs["expected_shms"],
            "1,2,3")
        self.assertEqual(mocks["check_ucov_binaries"].call_count, 1)
        self.assertEqual(mocks["check_server_ucov"].call_count, 1)
        self.assertEqual(mocks["check_server_areas"].call_count, 1)

    def test_remount_rejects_fuzzer_running(self):
        args = SimpleNamespace(
            server="192.168.0.59", volume="horcrux-test-volume",
            mounts=["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"],
            fifos=["/a", "/b", "/c"])
        with mock.patch.object(setup, "fuzzer_running", return_value=True), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.remount_clients(args)

    def test_parse_rejects_remount_with_rebootstrap(self):
        with self.assertRaises(SystemExit):
            setup.parse_args(["--remount", "--rebootstrap",
                              "--server", "192.168.0.59"])

    def test_parse_remount_requires_server(self):
        with self.assertRaises(SystemExit):
            setup.parse_args(["--remount"])

    def test_unmount_dead_mount_with_volume_marker(self):
        info = {
            "target": "/mnt/gfsA",
            "fstype": "unknown",
            "source": "192.168.0.59:/horcrux-test-volume",
            "options": "rw",
        }
        with mock.patch.object(setup, "findmnt_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted",
                                  side_effect=[False, False, False]), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.unmount_glusterfs(
                "/mnt/gfsA", volume="horcrux-test-volume",
                allow_dead=True)
        run.assert_called_once()

    def test_unmount_rejects_wrong_gluster_volume(self):
        info = {
            "target": "/mnt/gfsA",
            "fstype": "fuse.glusterfs",
            "source": "192.168.0.59:/other-volume",
            "options": "rw",
        }
        with mock.patch.object(setup, "findmnt_exact", return_value=info), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.unmount_glusterfs(
                    "/mnt/gfsA", volume="horcrux-test-volume",
                    allow_dead=True)
        run.assert_not_called()

    def test_unmount_timeout_tries_force(self):
        info = {
            "target": "/mnt/gfsA",
            "fstype": "fuse.glusterfs",
            "source": "192.168.0.59:/horcrux-test-volume",
            "options": "rw",
        }
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command == ["umount", "/mnt/gfsA"]:
                raise subprocess.TimeoutExpired(command, 30)
            return SimpleNamespace(returncode=0)

        with mock.patch.object(setup, "findmnt_exact", return_value=info), \
                mock.patch.object(setup, "run", side_effect=fake_run), \
                mock.patch.object(setup, "is_mounted",
                                  side_effect=[True, False, False]), \
                mock.patch.object(setup, "log"):
            setup.unmount_glusterfs(
                "/mnt/gfsA", volume="horcrux-test-volume",
                allow_dead=True)
        self.assertEqual(calls, [
            ["umount", "/mnt/gfsA"],
            ["umount", "-f", "/mnt/gfsA"],
        ])

    def test_capture_timeout_returns_empty(self):
        with mock.patch.object(
                setup.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(["findmnt"], 30)):
            self.assertEqual(setup.capture(["findmnt"]), "")

    def test_fuzzer_running_timeout_assumes_running(self):
        with mock.patch.object(
                setup.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(["pgrep"], 10)), \
                mock.patch.object(setup, "log"):
            self.assertTrue(setup.fuzzer_running())

    def test_is_service_active_timeout_is_false(self):
        with mock.patch.object(
                setup.subprocess, "run",
                side_effect=subprocess.TimeoutExpired(["systemctl"], 30)):
            self.assertFalse(setup.is_service_active("glusterd"))

    def test_brick_pids_parses_volume_status(self):
        status = "\n".join([
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs1 49152 0 Y 6532",
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs2 49153 0 Y 6548",
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs3 49154 0 Y 6563",
        ])
        with mock.patch.object(setup, "capture", return_value=status):
            self.assertEqual(setup.brick_pids("horcrux-test-volume"),
                             [6532, 6548, 6563])

    def _check_server_ucov(self, shd_pid=None, shd_environ=None,
                           shd_maps="libucov"):
        envs = {
            100: [b"UCOV_ROLE=server"],
            200: [b"UCOV_ROLE=server"],
            201: [b"UCOV_ROLE=server"],
            202: [b"UCOV_ROLE=server"],
        }
        maps = {
            100: "libucov",
            200: "libucov",
            201: "libucov",
            202: "libucov",
        }
        if shd_pid is not None:
            envs[shd_pid] = (shd_environ
                             if shd_environ is not None
                             else [b"UCOV_ROLE=server"])
            maps[shd_pid] = shd_maps

        def fake_capture(command):
            if command == ["pgrep", "-x", "glusterd"]:
                return "100"
            if command == ["pgrep", "-x", "glustershd"]:
                return str(shd_pid) if shd_pid is not None else ""
            return ""

        with mock.patch.object(setup, "capture",
                               side_effect=fake_capture), \
                mock.patch.object(setup, "brick_pids",
                                  return_value=[200, 201, 202]), \
                mock.patch.object(setup, "proc_environ",
                                  side_effect=lambda pid: envs[pid]), \
                mock.patch.object(setup, "proc_maps",
                                  side_effect=lambda pid: maps[pid]), \
                mock.patch.object(setup, "log") as log:
            setup.check_server_ucov("horcrux-test-volume")
        return log

    def test_check_server_ucov_accepts_glustershd_server(self):
        self._check_server_ucov(shd_pid=101)

    def test_check_server_ucov_rejects_shd_without_server_role(self):
        with self.assertRaises(SystemExit):
            self._check_server_ucov(
                shd_pid=101, shd_environ=[b"UCOV_ROLE=client"])

    def test_check_server_ucov_warns_when_shd_absent(self):
        log = self._check_server_ucov(shd_pid=None)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(
            any("glustershd not running" in message for message in messages))

    def test_check_server_ucov_warns_when_shd_has_no_libucov(self):
        log = self._check_server_ucov(shd_pid=101, shd_maps="")
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(
            any("glustershd 101" in message and "libucov" in message
                for message in messages))

    def test_check_server_areas_accepts_one_brick_with_sysv(self):
        maps = {200: "SYSV\n", 201: "libucov\n", 202: "libucov\n"}
        with mock.patch.object(setup, "brick_pids",
                               return_value=[200, 201, 202]), \
                mock.patch.object(setup, "proc_maps",
                                  side_effect=lambda pid: maps[pid]), \
                mock.patch.object(setup, "log") as log:
            setup.check_server_areas("horcrux-test-volume", timeout=0.0)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(any("partial" in message for message in messages))

    def test_check_server_areas_accepts_all_bricks_with_sysv(self):
        maps = {200: "SYSV\n", 201: "SYSV\n", 202: "SYSV\n"}
        with mock.patch.object(setup, "brick_pids",
                               return_value=[200, 201, 202]), \
                mock.patch.object(setup, "proc_maps",
                                  side_effect=lambda pid: maps[pid]), \
                mock.patch.object(setup, "log") as log:
            setup.check_server_areas("horcrux-test-volume", timeout=0.0)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertTrue(any("server ucov ok" in message for message in messages))

    def test_check_server_areas_rejects_all_zero(self):
        with mock.patch.object(setup, "brick_pids",
                               return_value=[200, 201, 202]), \
                mock.patch.object(setup, "proc_maps",
                                  return_value="libucov\n"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_server_areas("horcrux-test-volume", timeout=0.0)

    def test_client_shms_joins_pool_client_ids(self):
        pool = {"client": list(range(10, 26))}
        self.assertEqual(setup.client_shms(pool),
                         ",".join(str(value) for value in range(10, 26)))

    def test_broker_pid_rejects_stale_pidfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "broker.pid")
            with open(pidfile, "w", encoding="ascii") as handle:
                handle.write("123\n")
            with mock.patch.object(setup, "proc_cmdline",
                                   return_value=b"python3\0other.py"), \
                    mock.patch.object(setup, "broker_pids",
                                       return_value=[]), \
                    mock.patch.object(setup.os, "kill"):
                self.assertIsNone(setup.broker_pid(pidfile))

    def test_broker_pid_accepts_live_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "broker.pid")
            with open(pidfile, "w", encoding="ascii") as handle:
                handle.write("123\n")
            with mock.patch.object(
                    setup, "proc_cmdline",
                    return_value=(b"python3\0broker.py\0--pid-file\0"
                                  b"/run/horcrux-ucov-broker.pid")), \
                    mock.patch.object(setup.os, "kill"):
                self.assertEqual(setup.broker_pid(pidfile), 123)

    def test_broker_pids_scans_proc_for_helper(self):
        cmdlines = {
            100: b"python3\0/home/x/native/ucov/broker.py\0--pid-file\0/x",
            101: b"python3\0other.py",
        }
        with mock.patch.object(setup.os, "listdir",
                               return_value=["100", "101", "self"]), \
                mock.patch.object(setup, "proc_cmdline",
                                  side_effect=lambda pid: cmdlines[pid]), \
                mock.patch.object(setup.os, "kill"):
            self.assertEqual(setup.broker_pids(), [100])

    def test_start_broker_rejects_multiple_brokers(self):
        with mock.patch.object(setup, "broker_pids",
                               return_value=[100, 101]), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.start_broker()

    def test_load_pool_rejects_short_server_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "server": [1, 2, 3],
                    "client": list(range(16)),
                    "spec_fifos": list(setup.DEFAULT_FIFOS),
                }, handle)
            with mock.patch.object(setup, "POOL_FILE", path), \
                    mock.patch.object(setup, "log"):
                with self.assertRaises(SystemExit):
                    setup.load_pool()

    def test_parse_args_normalizes_mount_paths(self):
        args = setup.parse_args([
            "--dry-run",
            "--mounts", "/mnt/gfsA/", "/mnt/gfsB", "/mnt/gfsC",
            "--fifos", "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ])
        self.assertEqual(args.mounts[0], "/mnt/gfsA")
        self.assertTrue(args.dry_run)

    def test_fuzzer_mounts_appends_top_name(self):
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        self.assertEqual(
            setup.fuzzer_mounts(mounts, "test_dfs_fuzzer"),
            [posixpath.join(mount, "test_dfs_fuzzer") for mount in mounts])

    def test_mount_one_passes_spec_shms(self):
        with mock.patch.object(setup, "prepare_mountpoint"), \
                mock.patch.object(setup, "run") as run:
            setup.mount_one("192.168.0.59", "vol", "/mnt/gfsA",
                            "/root/shmID-tid-A", "10,11,12")
        command = run.call_args.args[0]
        self.assertIn("UCOV_SPEC_SHMS=10,11,12", command)
        self.assertIn("UCOV_SPEC_FIFO=/root/shmID-tid-A", command)
        self.assertNotIn("UCOV_ROLE=server", command)

    def test_dry_run_prints_fuzzer_top_mounts(self):
        args = mock.Mock()
        args.server = "192.168.0.59"
        args.volume = "horcrux-test-volume"
        args.mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        args.fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        args.baseline = "/home/baseline/glusterfs"
        args.top_name = "test_dfs_fuzzer"
        args.rebootstrap = True
        args.reset_ucov = False
        args.seed_source = ""
        with mock.patch.object(setup, "log") as log:
            setup.dry_run_plan(args)
        messages = [call.args[0] for call in log.call_args_list]
        expected = "dry-run: fuzzer --mounts=%s" % " ".join(
            setup.fuzzer_mounts(args.mounts, args.top_name))
        self.assertIn(expected, messages)

    def test_fuse_processes_use_fifo_identity_not_mountinfo(self):
        comms = {
            100: "glusterfs",
            101: "glusterfs",
            102: "glusterfs",
            103: "glusterfsd",
        }
        envs = {
            100: [b"UCOV_SPEC_FIFO=/root/shmID-tid-A"],
            101: [b"UCOV_SPEC_FIFO=/root/shmID-tid-B"],
            102: [b"UCOV_SPEC_FIFO=/root/shmID-tid-C"],
            103: [b"UCOV_SPEC_FIFO=/root/shmID-tid-A"],
        }
        with mock.patch.object(
                setup.os, "listdir",
                return_value=["100", "101", "102", "103", "self"]), \
                mock.patch.object(setup, "proc_comm",
                                  side_effect=lambda pid: comms[pid]), \
                mock.patch.object(setup, "proc_environ",
                                  side_effect=lambda pid: envs[pid]):
            mapping = setup.fuse_processes_by_fifo()
        self.assertEqual(mapping["/root/shmID-tid-A"], [100])
        self.assertEqual(mapping["/root/shmID-tid-B"], [101])
        self.assertEqual(mapping["/root/shmID-tid-C"], [102])
        self.assertNotIn(103, mapping["/root/shmID-tid-A"])

    def test_check_fuse_fifos_requires_matching_pid_and_16_areas(self):
        fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        mapping = {fifo: [idx + 100] for idx, fifo in enumerate(fifos)}
        maps = "\n".join("SYSV%02d" % i for i in range(16)) + "\n"
        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps", return_value=maps), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos, timeout=0.0)

        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps",
                                  return_value="SYSV\n"), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_fuse_fifos(mounts, fifos, timeout=0.0)

        with mock.patch.object(
                setup, "fuse_processes_by_fifo",
                return_value={fifos[0]: [100]}), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_fuse_fifos(mounts, fifos, timeout=0.0)

    def test_check_fuse_fifos_warms_up_each_mount(self):
        fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        mapping = {fifo: [idx + 100] for idx, fifo in enumerate(fifos)}
        maps = "\n".join("SYSV%02d" % i for i in range(16)) + "\n"
        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps", return_value=maps), \
                mock.patch.object(setup, "trigger_fuse_request") as trigger, \
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos, timeout=0.0)
        self.assertEqual([mock.call(mount) for mount in mounts],
                         trigger.call_args_list)

    def test_trigger_fuse_request_calls_statvfs_and_stat(self):
        with mock.patch.object(setup.os, "statvfs", create=True) as statvfs, \
                mock.patch.object(setup.os, "stat") as stat, \
                mock.patch.object(setup, "log"):
            setup.trigger_fuse_request("/mnt/gfsA")
        statvfs.assert_called_once_with("/mnt/gfsA")
        stat.assert_called_once_with("/mnt/gfsA")

    def test_check_fuse_fifos_retries_until_sixteen_areas(self):
        fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        mapping = {fifo: [idx + 100] for idx, fifo in enumerate(fifos)}
        maps = "\n".join("SYSV%02d" % i for i in range(16)) + "\n"
        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps",
                                  side_effect=["", maps, maps, maps]), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup.time, "sleep"), \
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos, timeout=1.0)

    def test_check_fuse_fifos_accepts_daemon_with_helper_zero(self):
        fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        mapping = {fifo: [100, 101] for fifo in fifos}
        maps = "\n".join("SYSV%02d" % i for i in range(16)) + "\n"

        def maps_for(pid):
            return maps if pid == 101 else "SYSV\n"

        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps",
                                  side_effect=maps_for), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos, timeout=0.0)

    def test_check_fuse_fifos_checks_expected_shms(self):
        fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        mapping = {fifo: [idx + 100] for idx, fifo in enumerate(fifos)}
        maps = "\n".join("SYSV%02d" % i for i in range(16)) + "\n"
        env = [b"UCOV_ROLE=client", b"UCOV_SPEC_SHMS=10,11"]
        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ", return_value=env), \
                mock.patch.object(setup, "proc_maps", return_value=maps), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos, timeout=0.0,
                                   expected_shms="10,11")

        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ", return_value=env), \
                mock.patch.object(setup, "proc_maps", return_value=maps), \
                mock.patch.object(setup, "trigger_fuse_request"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_fuse_fifos(mounts, fifos, timeout=0.0,
                                       expected_shms="10,12")

    def test_validate_volume_requires_replica_3(self):
        good = "\n".join([
            "Volume Name: horcrux-test-volume",
            "Type: Replicate",
            "Status: Started",
            "Number of Bricks: 1 x 3 = 3",
        ])
        with mock.patch.object(setup, "volume_info", return_value=good), \
                mock.patch.object(setup, "log"):
            setup.validate_volume("horcrux-test-volume")
        for bad in (
                good.replace("Type: Replicate", "Type: Distribute"),
                good.replace("Number of Bricks: 1 x 3 = 3",
                             "Number of Bricks: 1 x 2 = 2")):
            with mock.patch.object(setup, "volume_info", return_value=bad), \
                    mock.patch.object(setup, "log"):
                with self.assertRaises(SystemExit):
                    setup.validate_volume("horcrux-test-volume")

    def test_stop_volume_skips_inactive_glusterd(self):
        with mock.patch.object(setup, "is_service_active",
                               return_value=False), \
                mock.patch.object(setup.subprocess, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.stop_volume("horcrux-test-volume")
        run.assert_not_called()

    def test_stop_volume_accepts_already_stopped(self):
        result = mock.Mock(
            returncode=1,
            stdout="volume horcrux-test-volume is not started")
        logs = []
        with mock.patch.object(setup, "is_service_active",
                               return_value=True), \
                mock.patch.object(setup.subprocess, "run",
                                  return_value=result), \
                mock.patch.object(setup, "log", side_effect=logs.append):
            setup.stop_volume("horcrux-test-volume")
        self.assertTrue(any("already stopped" in line for line in logs))

    def test_stop_volume_runs_non_interactive(self):
        result = mock.Mock(
            returncode=0,
            stdout="volume stop: horcrux-test-volume: success")
        with mock.patch.object(setup, "is_service_active",
                               return_value=True), \
                mock.patch.object(setup.subprocess, "run",
                                  return_value=result) as run, \
                mock.patch.object(setup, "log"):
            setup.stop_volume("horcrux-test-volume")
        command = run.call_args.args[0]
        self.assertIn("--mode=script", command)
        self.assertEqual(run.call_args.kwargs["stdin"],
                         setup.subprocess.DEVNULL)

    def test_stop_volume_logs_timeout_output(self):
        exc = subprocess.TimeoutExpired(
            ["gluster", "volume", "stop"], 60,
            output="Stopping volume will make its data inaccessible (y/n) ")
        logs = []
        with mock.patch.object(setup, "is_service_active",
                               return_value=True), \
                mock.patch.object(setup.subprocess, "run",
                                  side_effect=exc), \
                mock.patch.object(setup, "log", side_effect=logs.append):
            setup.stop_volume("horcrux-test-volume")
        self.assertTrue(any("timed out after 60s" in line and "(y/n)" in line
                            for line in logs))

    def test_stop_leftover_glusterfsd_terms_then_returns(self):
        with mock.patch.object(
                setup, "wait_for_no_glusterfsd",
                side_effect=[False, True]), \
                mock.patch.object(setup.subprocess, "run"), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.stop_leftover_glusterfsd()
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(["pkill", "-TERM", "-x", "glustershd"], calls)
        self.assertIn(["pkill", "-TERM", "-x", "glusterfsd"], calls)
        self.assertFalse(any("-KILL" in call for call in calls))

    def test_stop_leftover_glusterfsd_kills_after_term(self):
        with mock.patch.object(
                setup, "wait_for_no_glusterfsd",
                side_effect=[False, False, True]), \
                mock.patch.object(setup.subprocess, "run"), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.stop_leftover_glusterfsd()
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(["pkill", "-KILL", "-x", "glustershd"], calls)
        self.assertIn(["pkill", "-KILL", "-x", "glusterfsd"], calls)

    def test_stop_leftover_glusterfsd_dies_if_still_running(self):
        with mock.patch.object(
                setup, "wait_for_no_glusterfsd",
                side_effect=[False, False, False]), \
                mock.patch.object(setup.subprocess, "run"), \
                mock.patch.object(setup, "run"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.stop_leftover_glusterfsd()

    def test_ensure_volume_started_noop_when_started_with_three_bricks(self):
        info = "\n".join([
            "Volume Name: horcrux-test-volume",
            "Status: Started",
        ])
        with mock.patch.object(setup, "volume_info", return_value=info), \
                mock.patch.object(setup, "wait_for_bricks",
                                  return_value=True), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.ensure_volume_started("horcrux-test-volume")
        run.assert_not_called()

    def test_ensure_volume_started_restarts_when_bricks_missing(self):
        info = "\n".join([
            "Volume Name: horcrux-test-volume",
            "Status: Started",
        ])
        with mock.patch.object(setup, "volume_info", return_value=info), \
                mock.patch.object(setup, "wait_for_bricks",
                                  return_value=False), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.ensure_volume_started("horcrux-test-volume")
        calls = [call.args[0] for call in run.call_args_list]
        self.assertIn(["gluster", "volume", "stop",
                       "horcrux-test-volume", "force", "--mode=script"],
                      calls)
        self.assertIn(["gluster", "volume", "start",
                       "horcrux-test-volume", "force"], calls)
        stop_calls = [call for call in run.call_args_list
                      if call.args[0][2] == "stop"]
        self.assertEqual(stop_calls[0].kwargs["stdin"],
                         setup.subprocess.DEVNULL)

    def test_ensure_volume_started_starts_when_stopped(self):
        info = "\n".join([
            "Volume Name: horcrux-test-volume",
            "Status: Stopped",
        ])
        with mock.patch.object(setup, "volume_info", return_value=info), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            setup.ensure_volume_started("horcrux-test-volume")
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(calls, [["gluster", "volume", "start",
                                  "horcrux-test-volume", "force"]])

    def test_command_path_does_not_search_fallback_dirs(self):
        fake_foo = os.path.join("/tmp/fake", "foo")
        fallback_bar = os.path.join("/usr/local/sbin", "bar")
        with mock.patch.dict(
                setup.os.environ, {"PATH": "/tmp/fake"}, clear=False), \
                mock.patch.object(
                    setup.os.path, "isfile",
                    side_effect=lambda path: path in (
                        fake_foo, fallback_bar)), \
                mock.patch.object(setup.os, "access", return_value=True):
            self.assertEqual(setup.command_path("foo"), fake_foo)
            self.assertIsNone(setup.command_path("bar"))

    def test_ldd_libucov_path_parses_resolved_and_missing(self):
        output = "\n".join([
            "linux-vdso.so.1 (0x00007fff)",
            "\tlibucov.so => /root/dfs-fuzzing/libucov.so (0x00007f00)",
        ])
        self.assertEqual(setup.ldd_libucov_path(output),
                         "/root/dfs-fuzzing/libucov.so")
        self.assertEqual(setup.ldd_libucov_path("libucov.so => not found\n"),
                         "not found")
        self.assertIsNone(
            setup.ldd_libucov_path("libc.so.6 => /lib/libc.so.6\n"))

    def test_libucov_missing_markers_requires_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "libucov.so")
            with open(path, "wb") as handle:
                handle.write(b"UCOV_ROLE")
            self.assertEqual(setup.libucov_missing_markers(path),
                             ["UCOV_SPEC_FIFO", "UCOV_SPEC_SHMS"])
            with open(path, "ab") as handle:
                handle.write(b"\0UCOV_SPEC_FIFO")
            self.assertEqual(setup.libucov_missing_markers(path),
                             ["UCOV_SPEC_SHMS"])
            with open(path, "ab") as handle:
                handle.write(b"\0UCOV_SPEC_SHMS")
            self.assertEqual(setup.libucov_missing_markers(path), [])

    def test_check_ucov_binaries_accepts_horcrux_runtime(self):
        ldd = "libucov.so => /root/dfs-fuzzing/libucov.so (0x00007f)\n"
        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: "/usr/local/sbin/" + name), \
                mock.patch.object(setup, "capture_merged", return_value=ldd), \
                mock.patch.object(setup.os.path, "isfile", return_value=True), \
                mock.patch.object(setup.os.path, "realpath",
                                  side_effect=lambda path: path), \
                mock.patch.object(setup, "libucov_missing_markers",
                                  return_value=[]), \
                mock.patch.object(setup, "log"):
            setup.check_ucov_binaries()

    def test_check_ucov_binaries_rejects_stock_binary(self):
        ldd = "libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6\n"
        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: "/usr/local/sbin/" + name), \
                mock.patch.object(setup, "capture_merged", return_value=ldd), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_ucov_binaries()

    def test_check_ucov_binaries_rejects_unresolved_libucov(self):
        ldd = "libucov.so => not found\n"
        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: "/usr/local/sbin/" + name), \
                mock.patch.object(setup, "capture_merged", return_value=ldd), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_ucov_binaries()

    def test_check_ucov_binaries_rejects_eifuzz_libucov(self):
        ldd = "libucov.so => /root/dfs-fuzzing/libucov.so (0x00007f)\n"
        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: "/usr/local/sbin/" + name), \
                mock.patch.object(setup, "capture_merged", return_value=ldd), \
                mock.patch.object(setup.os.path, "isfile", return_value=True), \
                mock.patch.object(setup.os.path, "realpath",
                                  side_effect=lambda path: path), \
                mock.patch.object(
                    setup, "libucov_missing_markers",
                    return_value=["UCOV_ROLE", "UCOV_SPEC_FIFO"]), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_ucov_binaries()

    def test_check_ucov_binaries_rejects_mixed_libraries(self):
        def ldd_for(command):
            name = os.path.basename(command[-1])
            return "libucov.so => /%s/libucov.so (0x00007f)\n" % name

        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: "/usr/local/sbin/" + name), \
                mock.patch.object(setup, "capture_merged",
                                  side_effect=ldd_for), \
                mock.patch.object(setup.os.path, "isfile", return_value=True), \
                mock.patch.object(setup.os.path, "realpath",
                                  side_effect=lambda path: path), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_ucov_binaries()

    def test_check_ucov_binaries_rejects_missing_glusterfsd(self):
        with mock.patch.object(setup, "require_command"), \
                mock.patch.object(
                    setup, "command_path",
                    side_effect=lambda name: (
                        "/usr/local/sbin/glusterfs"
                        if name == "glusterfs" else None)), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_ucov_binaries()

    def test_rebootstrap_preflights_ucov_before_unmount(self):
        args = mock.Mock()
        args.dry_run = False
        args.server = "192.168.0.59"
        args.volume = "horcrux-test-volume"
        args.mounts = ["/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC"]
        args.fifos = [
            "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ]
        args.baseline = "/home/baseline/glusterfs"
        args.top_name = "test_dfs_fuzzer"
        args.rebootstrap = True
        args.reset_ucov = False
        args.seed_source = None
        order = []
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(setup, "parse_args", return_value=args))
            stack.enter_context(
                mock.patch.object(setup.os, "geteuid", return_value=0,
                                  create=True))
            stack.enter_context(mock.patch.object(setup.os, "chdir"))
            stack.enter_context(mock.patch.object(setup, "require_command"))
            stack.enter_context(
                mock.patch.object(setup.os.path, "isfile", return_value=True))
            stack.enter_context(
                mock.patch.object(setup, "fuzzer_running", return_value=False))
            stack.enter_context(
                mock.patch.object(
                    setup, "force_stop_fuse_clients",
                    side_effect=lambda fifos: order.append("force_stop") or True))
            stack.enter_context(
                mock.patch.object(
                    setup, "check_ucov_binaries",
                    side_effect=lambda: order.append("preflight")))
            stack.enter_context(
                mock.patch.object(
                    setup, "is_service_active", return_value=False))
            stack.enter_context(
                mock.patch.object(
                    setup, "service_environment",
                    return_value="Environment=UCOV_ROLE=server"))
            stack.enter_context(
                mock.patch.object(setup, "validate_mountpoints"))
            stack.enter_context(
                mock.patch.object(
                    setup, "unmount_glusterfs",
                    side_effect=lambda mount, **kwargs: order.append("unmount")))
            stack.enter_context(
                mock.patch.object(setup, "wait_no_fuse_clients"))
            stack.enter_context(mock.patch.object(setup, "run"))
            stack.enter_context(mock.patch.object(setup, "wait_service"))
            stack.enter_context(
                mock.patch.object(setup, "stop_leftover_glusterfsd"))
            stack.enter_context(
                mock.patch.object(setup, "validate_volume"))
            stack.enter_context(
                mock.patch.object(setup, "ensure_volume_started"))
            pool = {
                "client": list(range(16)),
                "server": list(range(210)),
                "spec_fifos": list(args.fifos),
            }
            stack.enter_context(
                mock.patch.object(setup, "check_pool", return_value=pool))
            stack.enter_context(
                mock.patch.object(setup, "check_server_ucov"))
            stack.enter_context(
                mock.patch.object(setup, "stop_broker"))
            stack.enter_context(
                mock.patch.object(setup, "start_broker", return_value=123))
            stack.enter_context(
                mock.patch.object(setup, "check_server_areas"))
            stack.enter_context(
                mock.patch.object(setup, "mount_one"))
            stack.enter_context(mock.patch.object(setup, "verify_mounts"))
            stack.enter_context(
                mock.patch.object(setup, "check_fuse_fifos"))
            stack.enter_context(mock.patch.object(setup, "log"))
            self.assertEqual(setup.main([]), 0)
        self.assertIn("force_stop", order)
        self.assertIn("preflight", order)
        self.assertIn("unmount", order)
        self.assertLess(order.index("preflight"), order.index("force_stop"))
        self.assertLess(order.index("force_stop"), order.index("unmount"))


if __name__ == "__main__":
    unittest.main()
