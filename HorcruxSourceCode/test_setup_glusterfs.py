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


if __name__ == "__main__":
    unittest.main()
