import sys
import unittest
from unittest import mock

from restore import setup_glusterfs as setup


class SetupGlusterfsHelpersTest(unittest.TestCase):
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
                "options": "rw,attribute-timeout=0,entry-timeout=0",
            }
            for path in ("/mnt/gfsA", "/mnt/gfsB", "/mnt/gfsC")
        }
        with mock.patch.object(
                setup, "findmnt_info", side_effect=lambda path: infos[path]), \
                mock.patch.object(setup, "log"):
            setup.verify_mounts(list(infos), "horcrux-test-volume")

    def test_verify_mounts_rejects_missing_zero_timeouts(self):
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
            with self.assertRaises(SystemExit):
                setup.verify_mounts(list(infos), "horcrux-test-volume")

    def test_unmount_ignores_parent_mount(self):
        parent = {
            "target": "/mnt",
            "fstype": "ext4",
            "source": "/dev/sda",
            "options": "rw",
        }
        with mock.patch.object(setup, "findmnt_info", return_value=parent), \
                mock.patch.object(setup, "run") as run:
            setup.unmount_glusterfs("/mnt/gfsA")
        run.assert_not_called()

    def test_brick_pids_parses_volume_status(self):
        status = "\n".join([
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs1 49152 0 Y 6532",
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs2 49153 0 Y 6548",
            "Brick 192.168.0.59:/root/horcrux-bricks/gfs3 49154 0 Y 6563",
        ])
        with mock.patch.object(setup, "capture", return_value=status):
            self.assertEqual(setup.brick_pids("horcrux-test-volume"),
                             [6532, 6548, 6563])

    def test_parse_args_normalizes_mount_paths(self):
        args = setup.parse_args([
            "--dry-run",
            "--mounts", "/mnt/gfsA/", "/mnt/gfsB", "/mnt/gfsC",
            "--fifos", "/root/shmID-tid-A", "/root/shmID-tid-B",
            "/root/shmID-tid-C",
        ])
        self.assertEqual(args.mounts[0], "/mnt/gfsA")
        self.assertTrue(args.dry_run)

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
                mock.patch.object(setup, "log"):
            setup.check_fuse_fifos(mounts, fifos)

        with mock.patch.object(
                setup, "fuse_processes_by_fifo", return_value=mapping), \
                mock.patch.object(setup, "proc_environ",
                                  return_value=[b"UCOV_ROLE=client"]), \
                mock.patch.object(setup, "proc_maps",
                                  return_value="SYSV\n"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_fuse_fifos(mounts, fifos)

        with mock.patch.object(
                setup, "fuse_processes_by_fifo",
                return_value={fifos[0]: [100]}), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.check_fuse_fifos(mounts, fifos)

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


if __name__ == "__main__":
    unittest.main()
