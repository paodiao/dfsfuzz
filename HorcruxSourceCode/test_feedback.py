import csv
import contextlib
import ctypes
import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from feedback.callrecorder import CallRecorder
from feedback.fs_md import project_fs_md, testdir_ino
from feedback.kcov import (KCOV_DISABLE, KCOV_ENABLE, KCOV_ENTRIES,
                           KCOV_TRACE_PC, KcovSampler, suspend_active_kcov)
from feedback.servercov import ServerCovDaemon
from feedback.report import COVERAGE_HEADER, DAG_HEADER, append_csv
from feedback.session import FeedbackSession, check_feedback_root
from feedback.state import (StateError, append_record, ensure_meta,
                            load_state, repair_trailing_partial, state_path)
from feedback.tracer import TraceDaemon
from feedback.ucov import (AREA_BYTES, CLIENT_AREAS, MAX_PCS, SERVER_AREAS,
                           UcovClient, UcovServer, load_pool)
from config import parse_args
from commands import Ano
from dfsFuzzer import (Execute_Program, _client_index_from_tid,
                       _load_consistency_signatures, _open_run_csv,
                       _resume_progress, _run_processes)
from oracle_generic import FileMeta, snapshot
from unittest import mock


class _FailingHandle:
    def write(self, *args, **kwargs):
        raise RuntimeError("simulated recorder write failure")

    def flush(self):
        pass

    def close(self):
        pass


class FsMdProjectionTest(unittest.TestCase):
    def test_hmdfs_keeps_conflict_and_skips_root(self):
        snaps = [{
            ".": SimpleNamespace(ino=6, mode=stat.S_IFDIR, size=0),
            "a/b": SimpleNamespace(ino=11, mode=stat.S_IFREG, size=7),
            "x_conflict_dev1": SimpleNamespace(ino=12, mode=stat.S_IFREG, size=8),
        }]
        fs = project_fs_md(snaps, "hmdfs")
        self.assertNotIn(".", fs["0"])
        self.assertEqual(fs["0"]["a/b"].ino, 11)
        self.assertIn("x_conflict_dev1", fs["0"])

    def test_nfs_filters_silly_names(self):
        snaps = [{
            ".": SimpleNamespace(ino=20, mode=stat.S_IFDIR, size=0),
            "a": SimpleNamespace(ino=21, mode=stat.S_IFREG, size=1),
            ".nfs0123456789abcdef01234567": SimpleNamespace(
                ino=22, mode=stat.S_IFREG, size=2),
        }]
        fs = project_fs_md(snaps, "nfs")
        self.assertIn("a", fs["0"])
        self.assertNotIn(".nfs0123456789abcdef01234567", fs["0"])

    def test_testdir_prefers_snapshot_root(self):
        snaps = [{".": SimpleNamespace(ino=42, mode=stat.S_IFDIR, size=0)}]
        ino, diags = testdir_ino(snaps, [])
        self.assertEqual(ino, 42)
        self.assertEqual(diags, [])

    def test_testdir_snapshot0_wins_and_mismatch_is_reported(self):
        snaps = [
            {".": SimpleNamespace(ino=42, mode=stat.S_IFDIR, size=0)},
            {".": SimpleNamespace(ino=99, mode=stat.S_IFDIR, size=0)},
        ]
        ino, diags = testdir_ino(snaps, [])
        self.assertEqual(ino, 42)
        self.assertTrue(any("mismatch" in diag for diag in diags))

    def test_testdir_falls_back_when_snapshot0_has_no_root(self):
        snaps = [
            {"a": SimpleNamespace(ino=1, mode=stat.S_IFREG, size=0)},
            {".": SimpleNamespace(ino=99, mode=stat.S_IFDIR, size=0)},
        ]
        ino, diags = testdir_ino(snaps, [])
        self.assertEqual(ino, 99)
        self.assertTrue(any("snapshot 0" in diag for diag in diags))

    def test_testdir_stats_all_mounts_when_no_snapshot_root(self):
        stats = {
            "/mnt/a": SimpleNamespace(st_ino=7),
            "/mnt/b": SimpleNamespace(st_ino=8),
        }
        with mock.patch("feedback.fs_md.os.stat",
                        side_effect=lambda path: stats[path]):
            ino, diags = testdir_ino([], list(stats))
        self.assertEqual(ino, 7)
        self.assertTrue(any("mismatch" in diag for diag in diags))


class CallRecorderTest(unittest.TestCase):
    def test_records_mount_operations_and_roles(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a.txt")
            renamed = os.path.join(mount, "b.txt")
            with CallRecorder(round_dir=round_dir, round_id=3,
                              client=0, mount=mount, dfs_type="nfs"):
                fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
                os.write(fd, b"abc")
                os.close(fd)
                os.rename(path, renamed)
                os.stat(renamed)
            rows = []
            with open(os.path.join(round_dir, "client0.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            names = [row["call_name"] for row in rows]
            self.assertIn("open", names)
            self.assertIn("write", names)
            self.assertIn("close", names)
            self.assertIn("rename", names)
            self.assertIn("stat", names)
            rename = [row for row in rows if row["call_name"] == "rename"][0]
            self.assertEqual(rename["path"], path)
            self.assertEqual(rename["path2"], renamed)

    def test_symlink_target_roles(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            target = os.path.join(mount, "target")
            link = os.path.join(mount, "link")
            try:
                with CallRecorder(round_dir=round_dir, round_id=4,
                                  client=1, mount=mount, dfs_type="glusterfs"):
                    os.symlink(target, link)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not permitted on this host")
            with open(os.path.join(round_dir, "client1.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            sym = [row for row in rows if row["call_name"] == "symlink"][0]
            self.assertEqual(sym["path"], link)
            self.assertEqual(sym["path2"], target)

    def test_fd_derived_flag_on_write(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            with CallRecorder(round_dir=round_dir, round_id=5,
                              client=2, mount=mount, dfs_type="nfs"):
                fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
                os.write(fd, b"x")
                os.close(fd)
            with open(os.path.join(round_dir, "client2.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            write = [row for row in rows if row["call_name"] == "write"][0]
            opened = [row for row in rows if row["call_name"] == "open"][0]
            self.assertTrue(write["fd_derived"])
            self.assertFalse(opened["fd_derived"])

    def test_rename_outside_mount_not_recorded(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            outside = os.path.join(root, "outside")
            os.makedirs(mount)
            os.makedirs(outside)
            source = os.path.join(mount, "a")
            target = os.path.join(outside, "b")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("x")
            with CallRecorder(round_dir=round_dir, round_id=6,
                              client=0, mount=mount, dfs_type="nfs"):
                os.rename(source, target)
                with self.assertRaises(OSError):
                    os.rename(os.path.join(mount, "missing"),
                              os.path.join(outside, "c"))
            calls_path = os.path.join(round_dir, "client0.calls.jsonl")
            rows = []
            if os.path.exists(calls_path):
                with open(calls_path, encoding="utf-8") as handle:
                    rows = [json.loads(line) for line in handle if line.strip()]
            self.assertNotIn("rename", [row["call_name"] for row in rows])

    def test_hardlink_source_outside_mount_not_recorded(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            outside = os.path.join(root, "outside")
            os.makedirs(mount)
            os.makedirs(outside)
            source = os.path.join(outside, "a")
            target = os.path.join(mount, "b")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("x")
            with CallRecorder(round_dir=round_dir, round_id=7,
                              client=0, mount=mount, dfs_type="nfs"):
                os.link(source, target)
            calls_path = os.path.join(round_dir, "client0.calls.jsonl")
            rows = []
            if os.path.exists(calls_path):
                with open(calls_path, encoding="utf-8") as handle:
                    rows = [json.loads(line) for line in handle if line.strip()]
            self.assertNotIn("link", [row["call_name"] for row in rows])

    def test_record_failure_does_not_change_syscall(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            with CallRecorder(round_dir=round_dir, round_id=8,
                              client=0, mount=mount, dfs_type="nfs") as recorder:
                original = recorder._handle
                recorder._handle = _FailingHandle()
                original.close()
                value = os.stat(path)
                self.assertTrue(recorder.failed)
                self.assertEqual(value.st_size, 1)

    def test_enter_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            with mock.patch("feedback.callrecorder.os.makedirs",
                            side_effect=OSError("simulated mkdir failure")):
                with CallRecorder(round_dir=round_dir, round_id=9,
                                  client=0, mount=mount,
                                  dfs_type="nfs") as recorder:
                    self.assertTrue(recorder.failed)
                    self.assertFalse(recorder.enabled)
            self.assertTrue(recorder.diag)

    def test_failed_fd_write_keeps_path(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            with CallRecorder(round_dir=round_dir, round_id=10,
                              client=0, mount=mount, dfs_type="nfs") as recorder:
                recorder.fd_path[999999] = path
                with self.assertRaises(OSError):
                    os.write(999999, b"x")
            with open(os.path.join(round_dir, "client0.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            write = [row for row in rows if row["call_name"] == "write"][0]
            self.assertEqual(write["path"], path)
            self.assertTrue(write["fd_derived"])
            self.assertLess(write["ret"], 0)


    def test_pathlike_path_is_recorded(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            with CallRecorder(round_dir=round_dir, round_id=11,
                              client=0, mount=mount, dfs_type="nfs"):
                os.stat(Path(path))
            with open(os.path.join(round_dir, "client0.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            stat = [row for row in rows if row["call_name"] == "stat"][0]
            self.assertEqual(stat["path"], path)

    def test_bytes_path_normalization(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            recorder = CallRecorder(round_dir=os.path.join(root, "round"),
                                    client=0, mount=mount)
            self.assertTrue(recorder._under_mount(os.fsencode(path)))
            self.assertEqual(recorder._path_text(os.fsencode(path)), path)

    def test_read_ret_is_length(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            path = os.path.join(mount, "a")
            with CallRecorder(round_dir=round_dir, round_id=12,
                              client=0, mount=mount, dfs_type="nfs"):
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
                os.write(fd, b"abcd")
                os.lseek(fd, 0, os.SEEK_SET)
                self.assertEqual(os.read(fd, 2), b"ab")
                os.close(fd)
            with open(os.path.join(round_dir, "client0.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            read = [row for row in rows if row["call_name"] == "read"][0]
            self.assertEqual(read["ret"], 2)

    def test_listdir_getdents_ret_is_count(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            mount = os.path.join(root, "mnt")
            os.makedirs(mount)
            for name in ("a", "b"):
                with open(os.path.join(mount, name), "w",
                          encoding="utf-8") as handle:
                    handle.write("x")
            with CallRecorder(round_dir=round_dir, round_id=13,
                              client=0, mount=mount, dfs_type="nfs"):
                entries = os.listdir(mount)
            with open(os.path.join(round_dir, "client0.calls.jsonl"),
                      encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            getdents = [row for row in rows
                        if row["call_name"] == "getdents64"][0]
            self.assertEqual(getdents["ret"], len(entries))


class KcovReadTest(unittest.TestCase):
    def test_kcov_entries_are_256k(self):
        self.assertEqual(KCOV_ENTRIES, 256 * 1024)

    def test_full_buffer_clamps_to_entries_minus_one(self):
        sampler = KcovSampler()
        sampler.mapping = bytearray(8 + KCOV_ENTRIES * 8)
        struct.pack_into("Q", sampler.mapping, 0, KCOV_ENTRIES)
        pcs, truncated = sampler.read()
        self.assertTrue(truncated)
        self.assertEqual(len(pcs), KCOV_ENTRIES - 1)

    def test_unavailable_records_diag(self):
        with mock.patch("feedback.kcov.os.open",
                        side_effect=OSError("denied")):
            sampler = KcovSampler()
            with sampler:
                pass
        self.assertFalse(sampler.enabled)
        self.assertTrue(any("KCOV" in d for d in sampler.diag))

    def test_reads_ctypes_mapping(self):
        sampler = KcovSampler()
        words = (ctypes.c_uint64 * 3)()
        words[0] = 2
        words[1] = 0x1111
        words[2] = 0x2222
        sampler._ctypes_area = words
        self.assertTrue(sampler.available)
        pcs, truncated = sampler.read()
        self.assertFalse(truncated)
        self.assertEqual(pcs, [0x1111, 0x2222])

    @unittest.skipUnless(sys.platform.startswith("linux"),
                         "KCOV is Linux-only")
    def test_python_mmap_falls_back_to_ctypes(self):
        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.return_value = 0
        area = (ctypes.c_uint64 * 2)()
        sampler = KcovSampler()

        def fake_ctypes_map(self, length):
            self._ctypes_area = area

        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                mock.patch("feedback.kcov.os.open", return_value=3), \
                mock.patch("feedback.kcov.mmap.mmap",
                           side_effect=ValueError(
                               "mmap length is greater than file size")), \
                mock.patch.object(KcovSampler, "_ctypes_map",
                                  autospec=True,
                                  side_effect=fake_ctypes_map), \
                mock.patch("feedback.kcov.os.close"):
            with sampler:
                self.assertTrue(sampler.enabled)
                self.assertTrue(sampler.available)
        self.assertEqual(sampler.diag, [])
        self.assertTrue(any("ctypes mmap" in n for n in sampler.notes))

    @unittest.skipUnless(sys.platform.startswith("linux"),
                         "KCOV is Linux-only")
    def test_ctypes_failure_is_noop(self):
        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.return_value = 0
        sampler = KcovSampler()
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                mock.patch("feedback.kcov.os.open", return_value=3), \
                mock.patch("feedback.kcov.mmap.mmap",
                           side_effect=ValueError(
                               "mmap length is greater than file size")), \
                mock.patch.object(KcovSampler, "_ctypes_map",
                                  autospec=True,
                                  side_effect=OSError("ctypes mmap failed")), \
                mock.patch("feedback.kcov.os.close"):
            with sampler:
                self.assertFalse(sampler.enabled)
                self.assertFalse(sampler.available)
        self.assertFalse(sampler.enabled)
        self.assertFalse(sampler.available)
        self.assertTrue(any("KCOV enable failed" in d for d in sampler.diag))
        self.assertTrue(any("python mmap failed" in n for n in sampler.notes))

    def test_suspend_resume_is_nested(self):
        from feedback import kcov as kcov_mod
        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.return_value = 0
        sampler = KcovSampler()
        sampler.fd = 10
        sampler.enabled = True
        sampler._paused = False
        sampler._suspend_depth = 0
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                mock.patch.object(kcov_mod, "_ACTIVE_SAMPLER", sampler):
            with suspend_active_kcov():
                with suspend_active_kcov():
                    self.assertTrue(sampler._paused)
                    self.assertEqual(fake_fcntl.ioctl.call_count, 1)
                self.assertTrue(sampler._paused)
                self.assertEqual(fake_fcntl.ioctl.call_count, 1)
            self.assertFalse(sampler._paused)
        self.assertEqual(fake_fcntl.ioctl.call_count, 2)
        first = fake_fcntl.ioctl.call_args_list[0].args
        second = fake_fcntl.ioctl.call_args_list[1].args
        self.assertEqual(first, (10, KCOV_DISABLE, 0))
        self.assertEqual(second, (10, KCOV_ENABLE, KCOV_TRACE_PC))

    def test_suspend_no_active_is_noop(self):
        from feedback import kcov as kcov_mod
        with mock.patch.object(kcov_mod, "_ACTIVE_SAMPLER", None):
            with suspend_active_kcov():
                pass

    def test_suspend_failure_does_not_raise_or_resume(self):
        from feedback import kcov as kcov_mod
        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.side_effect = OSError("denied")
        sampler = KcovSampler()
        sampler.fd = 10
        sampler.enabled = True
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                mock.patch.object(kcov_mod, "_ACTIVE_SAMPLER", sampler):
            with suspend_active_kcov():
                pass
        self.assertFalse(sampler._paused)
        self.assertEqual(fake_fcntl.ioctl.call_count, 1)
        self.assertTrue(any("suspend failed" in d for d in sampler.diag))

    def test_stop_when_paused_does_not_double_disable(self):
        from feedback import kcov as kcov_mod
        fake_fcntl = mock.Mock()
        fake_fcntl.ioctl.return_value = 0
        sampler = KcovSampler()
        sampler.fd = 10
        sampler.enabled = True
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
                mock.patch.object(kcov_mod, "_ACTIVE_SAMPLER", sampler):
            self.assertTrue(sampler.suspend())
            sampler.stop()
        self.assertFalse(sampler.enabled)
        self.assertFalse(sampler._paused)
        self.assertEqual(fake_fcntl.ioctl.call_count, 1)


class CallRecorderKcovTest(unittest.TestCase):
    def _fake_suspend(self, events):
        @contextlib.contextmanager
        def fake():
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")
        return fake

    def test_record_writes_inside_suspend(self):
        with tempfile.TemporaryDirectory() as root:
            mount = os.path.join(root, "mnt")
            round_dir = os.path.join(root, "round")
            os.makedirs(mount)
            os.makedirs(round_dir)
            events = []
            recorder = CallRecorder(
                round_dir=round_dir, client=0, mount=mount)
            recorder._handle = open(
                os.path.join(round_dir, "client0.calls.jsonl"), "w",
                encoding="utf-8")
            with mock.patch("feedback.callrecorder.suspend_active_kcov",
                            self._fake_suspend(events)):
                recorder._record(
                    "os.stat", "stat", os.path.join(mount, "a"))
            recorder._handle.close()
            recorder._handle = None
            self.assertEqual(events, ["enter", "exit"])

    def test_sleep_and_urandom_use_suspend(self):
        import dfsFuzzer
        events = []
        with mock.patch("dfsFuzzer.suspend_active_kcov",
                        self._fake_suspend(events)):
            dfsFuzzer._sleep_without_kcov(0)
            data = dfsFuzzer._urandom_without_kcov(4)
        self.assertEqual(len(data), 4)
        self.assertEqual(events, ["enter", "exit", "enter", "exit"])

    def test_logging_handler_wraps_open_and_emit(self):
        import dfsFuzzer
        import logging
        events = []
        with tempfile.TemporaryDirectory() as root:
            log_path = os.path.join(root, "x.log")
            with mock.patch("dfsFuzzer.suspend_active_kcov",
                            self._fake_suspend(events)):
                handler = dfsFuzzer._KcovAwareFileHandler(log_path)
                logger = logging.Logger("kcov-aware-test")
                logger.setLevel(logging.INFO)
                logger.addHandler(handler)
                logger.info("hello")
                handler.close()
        self.assertGreaterEqual(events.count("enter"), 2)
        self.assertEqual(events.count("enter"), events.count("exit"))


class UcovBoundsTest(unittest.TestCase):
    @staticmethod
    def _full_area():
        area = [0] * (MAX_PCS + 4)
        area[0] = MAX_PCS + 1
        area[1] = 0
        area[2] = 123
        for index in range(MAX_PCS):
            area[index + 3] = index + 1
        return area

    def test_server_clamps_and_flags_truncation(self):
        server = UcovServer()
        server.areas = [self._full_area()]
        with tempfile.TemporaryDirectory() as root:
            server.collect(root, 1)
            with open(os.path.join(root, "server.ucov.jsonl"),
                      encoding="utf-8") as handle:
                sample = json.loads(handle.readline())
        self.assertTrue(sample["truncated"])
        self.assertEqual(len(sample["pcs"]), MAX_PCS)

    def test_client_clamps_and_flags_truncation(self):
        with tempfile.TemporaryDirectory() as root:
            client = UcovClient(0, root)
            client.enabled = True
            client.area = self._full_area()
            self.assertTrue(client.stop())
            with open(os.path.join(root, "client0.ucov.jsonl"),
                      encoding="utf-8") as handle:
                sample = json.loads(handle.readline())
        self.assertTrue(sample["truncated"])
        self.assertEqual(len(sample["pcs"]), MAX_PCS)


class SnapshotInoTest(unittest.TestCase):
    def test_filemeta_has_inode(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "x")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            snaps = snapshot(root, "hmdfs")
            self.assertIn(path.replace(root, "").lstrip(os.sep), snaps)
            meta = snaps["x"]
            self.assertEqual(meta.ino, os.stat(path).st_ino)


class SessionGateTest(unittest.TestCase):
    def test_pass_commits_and_fail_discards(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True)
            snaps = [{".": SimpleNamespace(ino=5, mode=stat.S_IFDIR, size=0),
                      "a": SimpleNamespace(ino=6, mode=stat.S_IFREG, size=3)}]
            session.begin_round(1)
            session.end_exec()
            session.finish_round(True, snaps)
            self.assertTrue(os.path.exists(os.path.join(
                root, "feedback", "round-000001", "input.json")))
            session.begin_round(2)
            session.end_exec()
            session.finish_round(False, snaps, reason="test")
            self.assertFalse(os.path.exists(os.path.join(
                root, "feedback", "round-000002")))
            # A passing round without end_exec must be dropped, not committed
            # with post-oracle coverage.
            session.begin_round(3)
            session.finish_round(True, snaps)
            self.assertFalse(os.path.exists(os.path.join(
                root, "feedback", "round-000003")))
            self.assertIsNone(session.round_dir)
            self.assertTrue(any("end_exec missing" in d
                                for d in session.diags))
            session.close()


class UcovPoolTest(unittest.TestCase):
    def _write_pool(self, path, server_count=SERVER_AREAS,
                    client_count=CLIENT_AREAS):
        payload = {
            "version": 1,
            "area_bytes": AREA_BYTES,
            "server": list(range(server_count)),
            "client": list(range(1000, 1000 + client_count)),
            "spec_fifos": ["/tmp/spec-a", "/tmp/spec-b", "/tmp/spec-c"],
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return payload

    def test_load_pool_accepts_expected_shape(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "pool.json")
            self._write_pool(path)
            pool = load_pool(path)
            self.assertEqual(len(pool["server"]), SERVER_AREAS)
            self.assertEqual(len(pool["client"]), CLIENT_AREAS)
            self.assertEqual(pool["area_bytes"], AREA_BYTES)

    def test_load_pool_rejects_wrong_counts(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "pool.json")
            self._write_pool(path, server_count=2)
            with self.assertRaises(ValueError):
                load_pool(path)

    def test_load_pool_rejects_non_integer_ids(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "pool.json")
            payload = self._write_pool(path)
            payload["server"] = [{}] * SERVER_AREAS
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with self.assertRaises(ValueError):
                load_pool(path)

    def test_load_pool_rejects_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "pool.json")
            payload = self._write_pool(path)
            payload["client"] = [1000] * CLIENT_AREAS
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with self.assertRaises(ValueError):
                load_pool(path)

    def test_load_pool_rejects_overlapping_pools(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "pool.json")
            payload = self._write_pool(path)
            payload["client"] = list(range(CLIENT_AREAS))
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with self.assertRaises(ValueError):
                load_pool(path)


class _FakeDaemon:
    def __init__(self):
        self.binary = ""
        self.diag = []
        self.proc = None
        self.ready_detail = {}
        self.starts = 0
        self.stops = 0
        self.ends = 0
        self.closes = 0
        self.rounds = []

    def start(self, round_dir):
        self.starts += 1
        return True

    def end_round(self, round_dir, round_id=0, collect=True):
        self.ends += 1
        self.rounds.append((round_id, collect))
        return True

    def check_alive(self):
        return None

    def close(self, timeout=5.0):
        self.closes += 1

    def stop(self, timeout=5.0):
        self.stops += 1


class _RaisingDaemon(_FakeDaemon):
    def stop(self, timeout=5.0):
        self.stops += 1
        raise subprocess.TimeoutExpired("fake-daemon", timeout)


class _NotReadyDaemon(_FakeDaemon):
    def start(self, round_dir):
        self.starts += 1
        return False


class _FailEndDaemon(_FakeDaemon):
    def end_round(self, round_dir, round_id=0, collect=True):
        self.ends += 1
        self.rounds.append((round_id, collect))
        return False


class _DeadDaemon(_FakeDaemon):
    def check_alive(self):
        return "fake daemon exited during workload (rc=1)"


class TraceDaemonArgsTest(unittest.TestCase):
    def test_default_ready_timeout(self):
        daemon = TraceDaemon("", "nfs")
        self.assertEqual(daemon.ready_timeout, 10.0)

    def _args(self, bpf_path):
        captured = {}

        class FakePopen:
            def __init__(self, args, **kwargs):
                captured["args"] = args
                if "--ready" in args:
                    with open(args[args.index("--ready") + 1], "w",
                              encoding="utf-8") as handle:
                        handle.write(
                            '{"ready":true,"attached":4,"failed":0}\n')

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as round_dir:
            with mock.patch("feedback.tracer.subprocess.Popen", FakePopen):
                daemon = TraceDaemon(
                    "/usr/bin/horcrux-trace-gfs", "glusterfs",
                    bpf_path=bpf_path, trace_root="test_dfs_fuzzer")
                daemon.start(round_dir)
        return captured["args"]

    def test_gfs_omits_empty_bpf(self):
        args = self._args("")
        self.assertNotIn("--bpf", args)
        self.assertIn("--fuse-so", args)
        self.assertIn("--out", args)
        self.assertIn("--trace-root", args)

    def test_gfs_passes_explicit_bpf(self):
        args = self._args("/tmp/glusterfs_trace.bpf.o")
        self.assertIn("--bpf", args)
        index = args.index("--bpf")
        self.assertEqual(args[index + 1], "/tmp/glusterfs_trace.bpf.o")


class TraceDaemonReadyTest(unittest.TestCase):
    def _run(self, detail, timeout=5.0):
        with tempfile.TemporaryDirectory() as round_dir:
            class FakePopen:
                def __init__(self, args, **kwargs):
                    self.returncode = None
                    if detail is not None and "--ready" in args:
                        with open(args[args.index("--ready") + 1], "w",
                                  encoding="utf-8") as handle:
                            json.dump(detail, handle)

                def poll(self):
                    return None

                def terminate(self):
                    pass

                def kill(self):
                    pass

                def wait(self, timeout=None):
                    return 0

            with mock.patch("feedback.tracer.subprocess.Popen", FakePopen):
                daemon = TraceDaemon("fake-trace", "nfs")
                daemon.ready_timeout = timeout
                ok = daemon.start(round_dir)
            return ok, daemon.diag

    def test_ready_status_success(self):
        ok, diag = self._run(
            {"ready": True, "attached": 2, "failed": 0})
        self.assertTrue(ok)
        self.assertEqual(diag, [])

    def test_attach_failure_is_unavailable(self):
        ok, diag = self._run(
            {"ready": True, "attached": 2, "failed": 1})
        self.assertFalse(ok)
        self.assertTrue(any("not ready" in d for d in diag))

    def test_ready_timeout_is_unavailable(self):
        ok, diag = self._run(None, timeout=0.02)
        self.assertFalse(ok)
        self.assertTrue(any("timeout" in d for d in diag))


class _FakeSocket:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []
        self.closed = False
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, data):
        self.sent.append(bytes(data))

    def recv(self, size):
        if not self.responses:
            return b""
        item = self.responses.pop(0)
        if isinstance(item, str):
            item = item.encode("utf-8")
        return bytes(item)

    def close(self):
        self.closed = True


class ServerCovReadyTest(unittest.TestCase):
    def test_default_ready_timeout(self):
        daemon = ServerCovDaemon("")
        self.assertEqual(daemon.ready_timeout, 10.0)

    def _shared(self, responses, round_dir):
        sock = _FakeSocket(responses)
        with mock.patch("feedback.servercov._connect_unix",
                        return_value=sock):
            daemon = ServerCovDaemon(
                "", "/tmp/test-server-cov.sock", owned=False)
            ok = daemon.start(round_dir)
        return ok, daemon, sock

    def test_shared_reset_writes_round_ready_file(self):
        response = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 1,
            "enabled_handles": 100}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            ok, daemon, sock = self._shared([response], round_dir)
            self.assertTrue(ok)
            self.assertEqual(daemon.diag, [])
            self.assertEqual(sock.sent, [b"RESET\n"])
            with open(os.path.join(round_dir, "server_cov.ready"),
                      encoding="utf-8") as handle:
                detail = json.load(handle)
            self.assertEqual(detail["enabled_handles"], 100)
            self.assertEqual(detail["protocol"], 1)
            daemon.close()
            self.assertEqual(sock.closed, True)
            self.assertFalse(any(b"STOP" in item for item in sock.sent))

    def test_partial_handles_is_unavailable(self):
        response = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 1,
            "enabled_handles": 1}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            ok, daemon, _sock = self._shared([response], round_dir)
            self.assertFalse(ok)
            self.assertTrue(any("partial handles: 1" in d
                                for d in daemon.diag))

    def test_protocol_mismatch_is_unavailable(self):
        response = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 99,
            "enabled_handles": 100}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            ok, daemon, _sock = self._shared([response], round_dir)
            self.assertFalse(ok)
            self.assertTrue(any("protocol mismatch" in d
                                for d in daemon.diag))

    def test_ready_file_validation_requires_all_handles(self):
        from feedback import servercov
        self.assertEqual(
            servercov._valid_ready_detail({
                "ready": True, "enabled_handles": 100, "protocol": 1}),
            (True, 100))
        self.assertEqual(
            servercov._valid_ready_detail({
                "ready": True, "enabled_handles": 1, "protocol": 1}),
            (False, 1))
        self.assertEqual(
            servercov._valid_ready_detail({
                "ready": True, "enabled_handles": 100}),
            (False, 100))

    def test_end_round_collect_accepts_path_with_spaces(self):
        reset = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 1,
            "enabled_handles": 100}) + "\n"
        response = json.dumps({
            "ok": True, "cmd": "collect", "protocol": 1,
            "round_id": 7, "handles": 100}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            spaced = os.path.join(round_dir, "round with space")
            os.makedirs(spaced)
            out_path = os.path.join(spaced, "server.kcov.jsonl")
            with open(out_path, "w", encoding="utf-8") as handle:
                handle.write('{"pcs":[]}\n')
            sock = _FakeSocket([reset, response])
            with mock.patch("feedback.servercov._connect_unix",
                            return_value=sock):
                daemon = ServerCovDaemon(
                    "", "/tmp/test-server-cov.sock", owned=False)
                self.assertTrue(daemon.start(spaced))
                self.assertTrue(daemon.end_round(spaced, 7, collect=True))
            expected = ("COLLECT 7 %s\n" % out_path).encode("utf-8")
            self.assertEqual(sock.sent[1], expected)

    def test_end_round_reset_uses_reset_command(self):
        response = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 1,
            "enabled_handles": 100}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            sock = _FakeSocket([response, response])
            with mock.patch("feedback.servercov._connect_unix",
                            return_value=sock):
                daemon = ServerCovDaemon(
                    "", "/tmp/test-server-cov.sock", owned=False)
                self.assertTrue(daemon.start(round_dir))
                self.assertTrue(
                    daemon.end_round(round_dir, 8, collect=False))
            self.assertEqual(sock.sent[1], b"RESET\n")

    def test_end_round_collect_failure_closes_socket(self):
        start = json.dumps({
            "ok": True, "cmd": "reset", "protocol": 1,
            "enabled_handles": 100}) + "\n"
        fail = json.dumps({
            "ok": False, "cmd": "collect", "protocol": 1,
            "error": "write failed"}) + "\n"
        with tempfile.TemporaryDirectory() as round_dir:
            sock = _FakeSocket([start, fail])
            with mock.patch("feedback.servercov._connect_unix",
                            return_value=sock):
                daemon = ServerCovDaemon(
                    "", "/tmp/test-server-cov.sock", owned=False)
                self.assertTrue(daemon.start(round_dir))
                self.assertFalse(daemon.end_round(round_dir, 1))
            self.assertTrue(sock.closed)
            self.assertTrue(any("write failed" in d for d in daemon.diag))

    def test_ready_file_old_binary_reports_rebuild(self):
        from feedback import servercov

        class FakeProc:
            returncode = 2

            def poll(self):
                return 2

        with tempfile.TemporaryDirectory() as work_dir:
            ready = os.path.join(work_dir, "server_cov.ready")
            ok, _detail, error = servercov._wait_ready_file(
                ready, FakeProc(), 0.05)
            self.assertFalse(ok)
            self.assertIn("rebuild", error)

    def test_ready_file_rejects_partial_handles(self):
        from feedback import servercov

        class FakeProc:
            returncode = None

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as work_dir:
            ready = os.path.join(work_dir, "server_cov.ready")
            with open(ready, "w", encoding="utf-8") as handle:
                json.dump({
                    "ready": True, "enabled_handles": 1,
                    "protocol": 1, "mode": "daemon"}, handle)
            ok, detail, error = servercov._wait_ready_file(
                ready, FakeProc(), 0.5)
            self.assertFalse(ok)
            self.assertEqual(detail["enabled_handles"], 1)
            self.assertIn("not ready", error)

    def test_owned_close_sends_stop(self):
        response = json.dumps({
            "ok": True, "cmd": "stop", "protocol": 1}) + "\n"
        with tempfile.TemporaryDirectory() as work_dir:
            class FakeProc:
                def __init__(self):
                    self.waited = False

                def poll(self):
                    return None

                def wait(self, timeout=None):
                    self.waited = True
                    return 0

                def terminate(self):
                    pass

                def kill(self):
                    pass

            proc = FakeProc()
            sock = _FakeSocket([response])
            daemon = ServerCovDaemon(
                "fake-cov", work_dir=work_dir, owned=True)
            daemon.proc = proc
            daemon._sock = sock
            daemon.close()
            self.assertEqual(sock.sent, [b"STOP\n"])
            self.assertTrue(proc.waited)
            self.assertIsNone(daemon.proc)

    def test_owned_paths_use_private_temp_dir_and_cleanup(self):
        with tempfile.TemporaryDirectory() as base:
            daemon = ServerCovDaemon(
                "fake-cov", work_dir=base, owned=True)
            sock, ready, pid, log = daemon._owned_paths()
            owned_dir = daemon._owned_dir
            self.assertTrue(os.path.isdir(owned_dir))
            self.assertTrue(sock.startswith(owned_dir) or
                            os.path.dirname(sock) == "/run")
            self.assertEqual(os.path.dirname(ready), owned_dir)
            self.assertEqual(os.path.dirname(pid), owned_dir)
            self.assertEqual(os.path.dirname(log), owned_dir)
            daemon._cleanup_owned_files()
            self.assertFalse(os.path.exists(owned_dir))
            self.assertEqual(os.listdir(base), [])

    def test_end_round_without_socket_never_spawns(self):
        daemon = ServerCovDaemon("fake-cov", owned=True)
        with mock.patch.object(
                daemon, "ensure_started",
                side_effect=AssertionError("must not ensure")) as ensure, \
                tempfile.TemporaryDirectory() as round_dir:
            self.assertFalse(daemon.end_round(round_dir, 1, collect=False))
            self.assertFalse(daemon.end_round(round_dir, 1, collect=True))
            ensure.assert_not_called()

    def test_stop_daemon_socket_waits_for_daemon_cleanup(self):
        from feedback import servercov
        response = json.dumps({
            "ok": True, "cmd": "stop", "protocol": 1}) + "\n"
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "server_cov.sock")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("stale")
            sock = _FakeSocket([response])
            with mock.patch.object(
                    servercov, "_connect_unix", return_value=sock):
                self.assertFalse(servercov.stop_daemon_socket(
                    path, timeout=0.05))
            self.assertTrue(os.path.exists(path))
            # When the daemon removes its own socket after disabling KCOV,
            # the waiter succeeds without unlinking it itself.
            sock = _FakeSocket([response])
            remover = threading.Thread(
                target=lambda: (time.sleep(0.05), os.unlink(path)))
            remover.start()
            try:
                with mock.patch.object(
                        servercov, "_connect_unix", return_value=sock):
                    self.assertTrue(servercov.stop_daemon_socket(
                        path, timeout=1.0))
            finally:
                remover.join()
            self.assertFalse(os.path.exists(path))

    def test_stop_daemon_socket_removes_only_stale_socket(self):
        from feedback import servercov
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "server_cov.sock")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("stale")
            with mock.patch.object(
                    servercov, "_connect_unix",
                    side_effect=ConnectionRefusedError()):
                self.assertTrue(servercov.stop_daemon_socket(
                    path, timeout=0.05))
            self.assertFalse(os.path.exists(path))

    def test_owned_cleanup_failure_paths_remove_temp_dir(self):
        with tempfile.TemporaryDirectory() as base:
            daemon = ServerCovDaemon(
                "missing-binary", work_dir=base, owned=True)
            with mock.patch(
                    "feedback.servercov.subprocess.Popen",
                    side_effect=OSError("no such binary")):
                self.assertFalse(daemon._spawn_owned())
            self.assertEqual(os.listdir(base), [])
            self.assertEqual(daemon._owned_dir, "")

    def test_session_does_not_create_feedback_tmp_server_cov(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch(
                    "feedback.session.ServerCovDaemon.ensure_started",
                    return_value=True):
                session = FeedbackSession(
                    root, "nfs", [root], enabled=True,
                    server_cov_bin="fake-cov", trace_drain_ms=0)
            self.assertFalse(os.path.exists(os.path.join(
                root, "feedback_tmp", "server_cov")))
            self.assertEqual(session.server_cov.work_dir, "")
            session.close()


class TraceStatsTest(unittest.TestCase):
    def test_nfs_drop_count_becomes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({"nfs_drop_count": 7}, handle)
            daemon = TraceDaemon("fake-trace", "nfs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertEqual(daemon.stats["nfs_drop_count"], 7)
            self.assertTrue(any("dropped 7" in d for d in daemon.diag))

    def test_zero_drop_count_is_quiet(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({"nfs_drop_count": 0, "available": True}, handle)
            daemon = TraceDaemon("fake-trace", "nfs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertEqual(daemon.diag, [])

    def test_unavailable_drop_stats_becomes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({
                    "nfs_drop_count": 0,
                    "available": False,
                    "error": "nfs drop map read failed",
                }, handle)
            daemon = TraceDaemon("fake-trace", "nfs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertFalse(daemon.stats["available"])
            self.assertTrue(
                any("unavailable" in d for d in daemon.diag))
            self.assertTrue(
                any("nfs drop map read failed" in d for d in daemon.diag))
            self.assertFalse(
                any("dropped 0" in d for d in daemon.diag))

    def test_missing_stats_file_when_ready_becomes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            daemon = TraceDaemon("fake-trace", "nfs")
            daemon.stats_path = stats_path
            daemon.ready = True
            daemon._read_stats()
            self.assertTrue(
                any("stats missing" in d for d in daemon.diag))

    def test_missing_stats_file_when_not_ready_is_quiet(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            daemon = TraceDaemon("fake-trace", "nfs")
            daemon.stats_path = stats_path
            daemon.ready = False
            daemon._read_stats()
            self.assertEqual(daemon.diag, [])

    def test_gfs_stats_loss_becomes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({
                    "available": True,
                    "merged": 10,
                    "final_events": 8,
                    "dropped": 1,
                    "missing_d": 0,
                    "missing_r": 1,
                    "missing_s": 0,
                    "drop_xattr": 0,
                    "drop_lookup": 0,
                    "out_of_root": 0,
                    "path2_out_of_root": 0,
                    "unmapped_opcode": 0,
                }, handle)
            daemon = TraceDaemon("fake-trace", "glusterfs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertEqual(daemon.stats["merged"], 10)
            self.assertTrue(any(
                "glusterfs trace loss" in d and "dropped=1" in d
                for d in daemon.diag))

    def test_gfs_zero_stats_is_quiet(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({
                    "available": True,
                    "merged": 0,
                    "final_events": 0,
                    "dropped": 0,
                    "missing_d": 0,
                    "missing_r": 0,
                    "missing_s": 0,
                    "drop_xattr": 0,
                    "drop_lookup": 0,
                    "out_of_root": 0,
                    "path2_out_of_root": 0,
                    "unmapped_opcode": 0,
                }, handle)
            daemon = TraceDaemon("fake-trace", "glusterfs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertEqual(daemon.diag, [])

    def test_gfs_missing_stats_file_when_ready_is_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            daemon = TraceDaemon("fake-trace", "glusterfs")
            daemon.stats_path = stats_path
            daemon.ready = True
            daemon._read_stats()
            self.assertTrue(any(
                "glusterfs trace stats missing" in d for d in daemon.diag))

    def test_ofs_stats_loss_and_missing_pid_become_diag(self):
        with tempfile.TemporaryDirectory() as root:
            stats_path = os.path.join(root, "trace.stats.json")
            with open(stats_path, "w", encoding="utf-8") as handle:
                json.dump({
                    "available": True,
                    "dropped": 0,
                    "bpf_drop_count": 0,
                    "missing_pid": 5,
                }, handle)
            daemon = TraceDaemon("fake-trace", "orangefs")
            daemon.stats_path = stats_path
            daemon._read_stats()
            self.assertTrue(any(
                "orangefs trace loss" in d and "missing_pid=5" in d
                for d in daemon.diag))


class TraceDaemonStopTest(unittest.TestCase):
    def test_double_timeout_does_not_raise(self):
        class FakeProc:
            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("trace", timeout)

        daemon = TraceDaemon("fake-trace", "nfs")
        daemon.proc = FakeProc()
        daemon.stop()
        self.assertIsNone(daemon.proc)
        self.assertTrue(daemon.diag)


class FeedbackRoundLifecycleTest(unittest.TestCase):
    def test_end_exec_stops_collection_once(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            trace = _FakeDaemon()
            server = _FakeDaemon()
            session.trace = trace
            session.server_cov = server
            snaps = [{".": SimpleNamespace(ino=5, mode=stat.S_IFDIR, size=0),
                      "a": SimpleNamespace(ino=6, mode=stat.S_IFREG, size=3)}]
            session.begin_round(1)
            session.end_exec()
            self.assertEqual(trace.starts, 1)
            self.assertEqual(server.starts, 1)
            self.assertEqual(trace.stops, 1)
            self.assertEqual(server.stops, 0)
            self.assertEqual(server.ends, 1)
            self.assertEqual(server.rounds, [(1, True)])
            self.assertTrue(session.exec_ended)
            session.finish_round(True, snaps)
            self.assertEqual(trace.stops, 1)
            self.assertEqual(server.stops, 0)
            session.close()
            self.assertEqual(server.closes, 1)
            self.assertEqual(server.stops, 0)

    def test_close_removes_residual_temp_round(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            round_dir = session.begin_round(1)
            self.assertIsNotNone(round_dir)
            self.assertTrue(os.path.isdir(round_dir))
            session.close()
            self.assertFalse(os.path.exists(round_dir))
            self.assertIsNone(session.round_dir)

    def test_finish_round_move_failure_writes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            temp_round = session.begin_round(1)
            session.end_exec()
            with mock.patch("feedback.session.os.replace",
                            side_effect=OSError("simulated replace failure")), \
                    mock.patch("feedback.session.shutil.copytree",
                               side_effect=OSError("simulated copy failure")):
                session.finish_round(True, [])
            final_dir = os.path.join(root, "feedback", "round-000001")
            with open(os.path.join(final_dir, "dag.json"),
                      encoding="utf-8") as handle:
                dag = json.load(handle)
            self.assertTrue(any("finish_round move" in d
                                and temp_round in d
                                for d in dag["diag"]["collector"]))
            self.assertTrue(os.path.isdir(temp_round))
            session.close()

    def test_finish_round_discards_when_collector_not_ready(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.trace = _NotReadyDaemon()
            session.server_cov = _NotReadyDaemon()
            session.begin_round(1)
            session.end_exec()
            session.finish_round(True, [])
            self.assertFalse(os.path.exists(
                os.path.join(root, "feedback", "round-000001")))
            self.assertTrue(any("collector not ready" in d
                                for d in session.diags))
            self.assertEqual(session.summary()["trace_ready_failures"], 1)
            self.assertEqual(
                session.summary()["server_cov_ready_failures"], 1)
            with open(os.path.join(root, "collector_failures.jsonl"),
                      encoding="utf-8") as handle:
                failures = [json.loads(line) for line in handle if line.strip()]
            self.assertFalse(failures[0]["trace_ready"])
            self.assertFalse(failures[0]["server_cov_ready"])
            self.assertTrue(failures[0]["diags"])
            session.close()

    def test_end_exec_collect_failure_marks_not_ready_once(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.trace = _FakeDaemon()
            server = _FailEndDaemon()
            session.server_cov = server
            session.begin_round(1)
            session.end_exec()
            self.assertFalse(session.server_cov_ready)
            self.assertEqual(
                session.summary()["server_cov_ready_failures"], 1)
            self.assertTrue(any(
                "server coverage collection failed" in d
                for d in session.diags))
            session.finish_round(True, [])
            self.assertFalse(os.path.exists(
                os.path.join(root, "feedback", "round-000001")))
            self.assertEqual(
                session.summary()["server_cov_ready_failures"], 1)
            session.close()
            self.assertEqual(server.closes, 1)

    def test_discard_round_keeps_server_daemon_alive(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.trace = _FakeDaemon()
            server = _FakeDaemon()
            session.server_cov = server
            session.begin_round(1)
            session.end_exec(collect=False)
            session.discard_round("aborted")
            self.assertEqual(server.starts, 1)
            self.assertEqual(server.ends, 1)
            self.assertEqual(server.rounds, [(1, False)])
            self.assertEqual(server.closes, 0)
            self.assertEqual(server.stops, 0)
            self.assertIsNotNone(session.begin_round(2))
            session.discard_round("second")
            self.assertEqual(server.starts, 2)
            self.assertEqual(server.closes, 0)
            session.close()
            self.assertEqual(server.closes, 1)

    def test_end_exec_marks_daemon_dead_during_workload(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.trace = _DeadDaemon()
            session.server_cov = _FakeDaemon()
            session.begin_round(1)
            session.end_exec()
            self.assertFalse(session.trace_ready)
            self.assertTrue(any("fake daemon exited" in d
                                for d in session.diags))
            session.finish_round(True, [])
            self.assertFalse(os.path.exists(
                os.path.join(root, "feedback", "round-000001")))
            self.assertTrue(os.path.exists(
                os.path.join(root, "collector_failures.jsonl")))
            session.close()

    def test_end_exec_survives_stop_errors(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.trace = _RaisingDaemon()
            session.server_cov = _RaisingDaemon()
            session.begin_round(1)
            session.end_exec()
            self.assertTrue(session.exec_ended)
            self.assertTrue(any("trace stop" in d for d in session.diags))
            session.close()

    def test_execute_program_glusterfs_skips_kcov(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            os.makedirs(round_dir)
            uc_calls = []

            class FakeUcov:
                def __init__(self, client, rdir, round_id=0):
                    self.client = client
                    self.round_dir = rdir
                    self.round_id = round_id
                    self.diag = []

                def start(self):
                    uc_calls.append(("start", self.client))
                    return True

                def stop(self):
                    uc_calls.append(("stop", self.client))
                    with open(os.path.join(
                            self.round_dir,
                            "client%d.ucov.jsonl" % self.client),
                            "w", encoding="utf-8") as handle:
                        handle.write(json.dumps({
                            "source": "ucov-client", "pcs": [7]}) + "\n")
                    return True

            class FakeRecorder:
                failed = False
                diag = []

                def __init__(self, **kwargs):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class FakeFuzzer:
                invok = SimpleNamespace(tid="client0", top_dirs=[root])

                def runTest(self, command, params, ano):
                    pass

            env = {
                "HORCRUX_FEEDBACK_ROUND_DIR": round_dir,
                "HORCRUX_FEEDBACK_ROUND_ID": "9",
                "HORCRUX_FEEDBACK_DFS": "glusterfs",
            }
            with mock.patch.dict(os.environ, env), \
                    mock.patch("dfsFuzzer.CallRecorder", FakeRecorder), \
                    mock.patch("dfsFuzzer.UcovClient", FakeUcov), \
                    mock.patch("dfsFuzzer.KcovSampler",
                               side_effect=AssertionError("KCOV used")):
                Execute_Program(
                    FakeFuzzer(), "create", ["a"], Ano.NORMAL).run()
            self.assertEqual(uc_calls, [("start", 0), ("stop", 0)])
            self.assertTrue(os.path.exists(
                os.path.join(round_dir, "client0.ucov.jsonl")))
            self.assertFalse(os.path.exists(
                os.path.join(round_dir, "client0.kcov.jsonl")))

    def test_execute_program_orangefs_skips_kcov_uses_ucov(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            os.makedirs(round_dir)
            uc_calls = []

            class FakeUcov:
                def __init__(self, client, rdir, round_id=0):
                    self.client = client
                    self.round_dir = rdir
                    self.round_id = round_id
                    self.diag = []

                def start(self):
                    uc_calls.append(("start", self.client))
                    return True

                def stop(self):
                    uc_calls.append(("stop", self.client))
                    with open(os.path.join(
                            self.round_dir,
                            "client%d.ucov.jsonl" % self.client),
                            "w", encoding="utf-8") as handle:
                        handle.write(json.dumps({
                            "source": "ucov-client", "pcs": [19]}) + "\n")
                    return True

            class FakeRecorder:
                failed = False
                diag = []

                def __init__(self, **kwargs):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class FakeFuzzer:
                invok = SimpleNamespace(tid="client0", top_dirs=[root])

                def runTest(self, command, params, ano):
                    pass

            env = {
                "HORCRUX_FEEDBACK_ROUND_DIR": round_dir,
                "HORCRUX_FEEDBACK_ROUND_ID": "11",
                "HORCRUX_FEEDBACK_DFS": "orangefs",
            }
            with mock.patch.dict(os.environ, env), \
                    mock.patch("dfsFuzzer.CallRecorder", FakeRecorder), \
                    mock.patch("dfsFuzzer.UcovClient", FakeUcov), \
                    mock.patch("dfsFuzzer.KcovSampler",
                               side_effect=AssertionError("KCOV used")):
                Execute_Program(
                    FakeFuzzer(), "create", ["a"], Ano.NORMAL).run()
            self.assertEqual(uc_calls, [("start", 0), ("stop", 0)])
            self.assertTrue(os.path.exists(
                os.path.join(round_dir, "client0.ucov.jsonl")))
            self.assertFalse(os.path.exists(
                os.path.join(round_dir, "client0.kcov.jsonl")))

    def test_execute_program_nfs_keeps_kcov(self):
        with tempfile.TemporaryDirectory() as root:
            round_dir = os.path.join(root, "round")
            os.makedirs(round_dir)
            calls = []

            class FakeKcov:
                def __init__(self):
                    self.diag = []
                    self.notes = []
                    self.available = False
                    self.fd = None

                def __enter__(self):
                    calls.append("enter")
                    return self

                def stop(self):
                    calls.append("stop")

                def read(self):
                    calls.append("read")
                    return [11], False

                def __exit__(self, *args):
                    calls.append("exit")

            class FakeRecorder:
                failed = False
                diag = []

                def __init__(self, **kwargs):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class FakeFuzzer:
                invok = SimpleNamespace(tid="client1", top_dirs=[root])

                def runTest(self, command, params, ano):
                    pass

            env = {
                "HORCRUX_FEEDBACK_ROUND_DIR": round_dir,
                "HORCRUX_FEEDBACK_ROUND_ID": "10",
                "HORCRUX_FEEDBACK_DFS": "nfs",
            }
            with mock.patch.dict(os.environ, env), \
                    mock.patch("dfsFuzzer.CallRecorder", FakeRecorder), \
                    mock.patch("dfsFuzzer.KcovSampler", FakeKcov), \
                    mock.patch("dfsFuzzer._set_workload_comm"):
                Execute_Program(
                    FakeFuzzer(), "create", ["a"], Ano.NORMAL).run()
            self.assertIn("enter", calls)
            self.assertIn("read", calls)
            with open(os.path.join(round_dir, "client1.kcov.jsonl"),
                      encoding="utf-8") as handle:
                row = json.loads(handle.readline())
            self.assertEqual(row["pcs"], [11])
            self.assertEqual(row["source"], "kcov")

    def test_begin_round_mkdir_failure_is_nonfatal(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            with mock.patch("feedback.session.os.makedirs",
                            side_effect=OSError("simulated mkdir failure")):
                self.assertIsNone(session.begin_round(2))
            self.assertIsNone(session.round_dir)
            self.assertTrue(session.diags)
            self.assertNotIn("HORCRUX_FEEDBACK_ROUND_DIR", os.environ)
            session.close()

    def test_begin_round_environment_failure_cleans_up(self):
        class FailingEnv(dict):
            def __setitem__(self, key, value):
                if key == "HORCRUX_FEEDBACK_ENABLED":
                    raise RuntimeError("simulated environment failure")
                super().__setitem__(key, value)

        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            round_dir = os.path.join(session.tmp_root, "round-000001")
            with mock.patch("feedback.session.os.environ",
                            FailingEnv(os.environ)):
                self.assertIsNone(session.begin_round(1))
            self.assertFalse(os.path.exists(round_dir))
            self.assertIsNone(session.round_dir)
            self.assertTrue(any("begin_round environment" in d
                                for d in session.diags))
            session.close()

    def test_finish_raw_tolerates_malformed_jsonl(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.calls.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write("{bad json}\n")
            with open(os.path.join(final_dir, "events.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write("[]\n")
            self.assertFalse(session._finish_raw(final_dir, []))
            self.assertTrue(any("malformed JSONL" in d
                                for d in session.diags))
            session.close()

    def test_finish_coverage_tolerates_invalid_pcs(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": ["bad"]}) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["cli_pcs"], "0")
            self.assertTrue(any("invalid pcs" in d for d in session.diags))
            session.close()

    def test_finish_coverage_glusterfs_ignores_kcov(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "glusterfs", [root],
                                      enabled=False, trace_drain_ms=0)
            session.round_id = 1
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "kcov", "pcs": [1, 2, 3]}) + "\n")
            with open(os.path.join(final_dir, "server.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "kcov-server", "pcs": [9]}) + "\n")
            with open(os.path.join(final_dir, "client0.ucov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "ucov-client", "pcs": [4]}) + "\n")
            with open(os.path.join(final_dir, "server.ucov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "ucov-server", "pcs": [5, 6]}) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            self.assertEqual(session.coverage_seen, {4})
            self.assertEqual(session.server_seen, {5, 6})
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["cli_pcs"], "1")
            self.assertEqual(rows[0]["cli_total"], "1")
            self.assertEqual(rows[0]["srv_pcs"], "2")
            self.assertEqual(rows[0]["srv_total"], "2")
            session.close()

    def test_finish_coverage_unavailable_sample_is_diag(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "kcov",
                    "pcs": [],
                    "available": False,
                    "error": "KCOV enable failed",
                }) + "\n")
            with open(os.path.join(final_dir, "client1.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "kcov",
                    "pcs": [1, 2],
                }) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["cli_pcs"], "2")
            self.assertTrue(any(
                "coverage unavailable" in d and "KCOV enable failed" in d
                for d in session.diags))
            session.close()

    def test_finish_coverage_truncated_sample_is_diag(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "kcov",
                    "pcs": [1],
                    "truncated": True,
                }) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            self.assertTrue(any("coverage truncated" in d
                                for d in session.diags))
            session.close()

    def test_finish_coverage_keeps_valid_samples_with_invalid_peer(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            with open(os.path.join(final_dir, "client1.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": ["bad"]}) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["cli_pcs"], "2")
            session.close()

    def test_finish_dag_tolerates_non_object(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      dag_bin="fake-dag",
                                      trace_drain_ms=0)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump([], handle)

            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run):
                self.assertFalse(session._finish_dag(final_dir))
            with open(os.path.join(final_dir, "dag.json"),
                      encoding="utf-8") as handle:
                dag = json.load(handle)
            self.assertTrue(any("non-object" in d
                                for d in dag["diag"]["collector"]))
            session.close()


class DagMetricsTest(unittest.TestCase):
    def _session(self, root):
        return FeedbackSession(root, "nfs", [root], enabled=True,
                               dag_bin="fake-dag", trace_drain_ms=0)

    def _run_dag(self, session, final_dir, payload):
        def fake_run(args, **kwargs):
            with open(args[2], "w", encoding="utf-8") as handle:
                json.dump(payload, handle)

        with mock.patch("feedback.session.subprocess.run",
                        side_effect=fake_run):
            return session._finish_dag(final_dir)

    def _rows(self, root):
        path = os.path.join(root, "dag.csv")
        with open(path, encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_sched_new_counts_first_appearance_only(self):
        with tempfile.TemporaryDirectory() as root:
            session = self._session(root)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            payload = {"pair_hashes": [1, 2], "sched_bit": 123,
                       "events": 1, "vertices": 1, "hb_pairs": 1,
                       "cc_pairs": 0}
            self.assertTrue(self._run_dag(session, final_dir, payload))
            self.assertTrue(self._run_dag(session, final_dir, payload))
            rows = self._rows(root)
            self.assertEqual([row["sched_new"] for row in rows], ["1", "0"])
            self.assertEqual([row["sched_total"] for row in rows], ["1", "1"])
            summary = session.summary()
            self.assertEqual(summary["dag_sched_total"], 1)
            self.assertEqual(summary["dag_semantics"], "monarch-back")
            self.assertEqual(summary["dag_vertices_total"], 2)
            self.assertEqual(summary["dag_hb_total"], 2)
            self.assertEqual(summary["dag_cc_total"], 0)
            session.close()

    def test_empty_dag_keeps_monarch_back_sched_bit(self):
        with tempfile.TemporaryDirectory() as root:
            session = self._session(root)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            payload = {"pair_hashes": [], "sched_bit": 123}
            self.assertTrue(self._run_dag(session, final_dir, payload))
            self.assertTrue(self._run_dag(session, final_dir, payload))
            rows = self._rows(root)
            self.assertEqual([row["sched_new"] for row in rows], ["1", "0"])
            self.assertEqual([row["sched_total"] for row in rows], ["1", "1"])
            session.close()


class CoverageTotalsTest(unittest.TestCase):
    def test_totals_are_cumulative(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            for round_id, pcs in ((1, [1, 2]), (2, [2, 3])):
                final_dir = os.path.join(root, "final%d" % round_id)
                os.makedirs(final_dir)
                with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                          "w", encoding="utf-8") as handle:
                    handle.write(json.dumps({"source": "kcov",
                                             "pcs": pcs}) + "\n")
                session.round_id = round_id
                self.assertTrue(session._finish_coverage(final_dir))
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(
                [(row["cli_new"], row["cli_total"]) for row in rows],
                [("2", "2"), ("1", "3")])
            self.assertEqual(session.summary()["coverage_cli_total"], 3)
            session.close()


class ManagerLogTest(unittest.TestCase):
    def test_periodic_and_final_lines(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                feedback_stats_interval_sec=0.1, trace_drain_ms=0)
            session.set_progress(3, 1)
            session.coverage_seen.update({1, 2})
            session.server_seen.update({9})
            session.pair_seen.update({7, 8})
            session.sched_seen.add(5)
            session.dag_vertices_total = 11
            session.dag_hb_total = 12
            session.dag_cc_total = 13
            path = os.path.join(root, "manager.log")
            deadline = time.time() + 2.0
            lines = []
            while time.time() < deadline:
                if os.path.exists(path):
                    with open(path, encoding="utf-8") as handle:
                        lines = handle.read().splitlines()
                if len(lines) >= 2:
                    break
                time.sleep(0.02)
            session.close()
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
            self.assertGreaterEqual(len(lines), 2)
            last = lines[-1]
            for token in ("executed 3", "cliCover 2", "srvCover 1",
                          "dagPairs 2", "dagSched 1", "dagVertices 11",
                          "dagHB 12", "dagCC 13", "bugs 1"):
                self.assertIn(token, last)

    def test_interval_zero_disables_manager_log(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                feedback_stats_interval_sec=0, trace_drain_ms=0)
            session.set_progress(1, 0)
            session.close()
            self.assertFalse(os.path.exists(
                os.path.join(root, "manager.log")))

    def test_invalid_interval_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            for value in (float("nan"), float("inf"), -1, 0.05, 1e-6):
                with self.assertRaises(ValueError):
                    FeedbackSession(
                        root, "nfs", [root], enabled=True,
                        feedback_stats_interval_sec=value)

    def test_write_failure_flushes_diag(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "manager.log"))
            messages = []
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                feedback_stats_interval_sec=10, trace_drain_ms=0,
                warn=messages.append)
            deadline = time.time() + 2.0
            while not messages and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(any("manager.log write failed" in message
                                for message in messages))
            session.close()
            path = os.path.join(root, "feedback_diags.jsonl")
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            self.assertTrue(any("manager.log write failed" in row["diag"]
                                and row["source"] == "manager.log"
                                for row in rows))


class SummaryKeepTest(unittest.TestCase):
    def _snaps(self):
        return [{".": SimpleNamespace(ino=5, mode=stat.S_IFDIR, size=0),
                 "a": SimpleNamespace(ino=6, mode=stat.S_IFREG, size=3)}]

    def test_success_deletes_raw_round(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, feedback_keep="summary",
                dag_bin="fake-dag", trace_drain_ms=0)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump({"pair_hashes": [1, 2], "sched_bit": 123,
                               "vertices": 2, "hb_pairs": 1,
                               "cc_pairs": 1}, handle)

            session.begin_round(1)
            session.end_exec()
            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run):
                session.finish_round(True, self._snaps())
            final_dir = os.path.join(root, "feedback", "round-000001")
            self.assertFalse(os.path.exists(final_dir))
            self.assertTrue(os.path.exists(
                os.path.join(root, "coverage.csv")))
            self.assertTrue(os.path.exists(os.path.join(root, "dag.csv")))
            self.assertEqual(session.summary()["dag_pair_hashes_total"], 2)
            session.close()

    def test_dag_failure_keeps_raw_round(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, feedback_keep="summary",
                dag_bin="fake-dag", trace_drain_ms=0)
            session.begin_round(1)
            session.end_exec()
            with mock.patch("feedback.session.subprocess.run",
                            side_effect=RuntimeError("simulated dag failure")):
                session.finish_round(True, self._snaps())
            final_dir = os.path.join(root, "feedback", "round-000001")
            self.assertTrue(os.path.isdir(final_dir))
            with open(os.path.join(final_dir, "dag.json"),
                      encoding="utf-8") as handle:
                dag = json.load(handle)
            self.assertTrue(any("dag helper failed" in d
                                for d in dag["diag"]["collector"]))
            self.assertTrue(any("raw round retained" in d
                                for d in session.diags))
            session.close()

    def test_coverage_failure_keeps_raw_round(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, feedback_keep="summary",
                dag_bin="fake-dag", trace_drain_ms=0)
            session.begin_round(1)
            session.end_exec()
            with mock.patch.object(session, "_finish_coverage",
                                   return_value=False), \
                    mock.patch.object(session, "_finish_dag",
                                      return_value=True):
                session.finish_round(True, self._snaps())
            final_dir = os.path.join(root, "feedback", "round-000001")
            self.assertTrue(os.path.isdir(final_dir))
            self.assertTrue(any("coverage=False" in d
                                for d in session.diags))
            session.close()

    def test_missing_dag_bin_keeps_raw_round(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, feedback_keep="summary",
                trace_drain_ms=0)
            session.begin_round(1)
            session.end_exec()
            session.finish_round(True, self._snaps())
            final_dir = os.path.join(root, "feedback", "round-000001")
            self.assertTrue(os.path.isdir(final_dir))
            with open(os.path.join(final_dir, "dag.json"),
                      encoding="utf-8") as handle:
                dag = json.load(handle)
            self.assertTrue(any("--dag-bin not configured" in d
                                for d in dag["diag"]["collector"]))
            session.close()


class FeedbackRootGuardTest(unittest.TestCase):
    def test_existing_coverage_without_state_fails(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "coverage.csv"), "w",
                      encoding="utf-8") as handle:
                handle.write("iteration\n")
            with self.assertRaises(RuntimeError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                trace_drain_ms=0)

    def test_existing_raw_round_without_state_fails(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "feedback", "round-000001"))
            with self.assertRaises(RuntimeError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                trace_drain_ms=0)

    def test_empty_feedback_dirs_are_allowed(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "feedback"))
            os.makedirs(os.path.join(root, "feedback_tmp"))
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.close()

    def test_check_feedback_root_lists_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("coverage.csv", "dag.csv"):
                with open(os.path.join(root, name), "w",
                          encoding="utf-8") as handle:
                    handle.write("")
            with self.assertRaises(RuntimeError) as raised:
                check_feedback_root(root)
            message = str(raised.exception)
            self.assertIn("coverage.csv", message)
            self.assertIn("dag.csv", message)

    def test_empty_state_suggests_new_directory(self):
        with tempfile.TemporaryDirectory() as root:
            open(state_path(root), "wb").close()
            with self.assertRaises(RuntimeError) as raised:
                FeedbackSession(root, "nfs", [root], enabled=True,
                                trace_drain_ms=0)
            self.assertIn("empty feedback state", str(raised.exception))


class FeedbackResumeTest(unittest.TestCase):
    def _write_state(self, root, dfs_type="nfs"):
        path = state_path(root)
        ensure_meta(path, dfs_type, [root])
        for record in (
                {"type": "round", "round": 7},
                {"type": "progress", "round": 7,
                 "executed": 6, "bugs": 2},
                {"type": "coverage", "round": 7,
                 "cli": [1, 2], "srv": [3]},
                {"type": "dag", "round": 7,
                 "pair_hashes": [10, 11], "row_pair_hashes": [10, 11],
                 "sched_bit": 5,
                 "vertices": 4, "hb": 2, "cc": 1,
                 "semantics": "monarch-back"}):
            append_record(path, record)
        return path

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_state(root)
            state = load_state(state_path(root), dfs_type="nfs",
                               mounts=[root])
            self.assertEqual(state.next_round, 8)
            self.assertEqual(state.executed, 6)
            self.assertEqual(state.bugs, 2)
            self.assertEqual(state.coverage_cli, {1, 2})
            self.assertEqual(state.coverage_srv, {3})
            self.assertEqual(state.pair_hashes, {10, 11})
            self.assertEqual(state.sched_bits, {5})
            self.assertEqual(state.dag_vertices_total, 4)
            self.assertEqual(state.dag_hb_total, 2)
            self.assertEqual(state.dag_cc_total, 1)

    def test_state_ignores_trailing_partial_line(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write_state(root)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write('{"type":"coverage","round":8,"cli":[')
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.next_round, 8)
            self.assertEqual(state.coverage_cli, {1, 2})

    def test_state_accepts_64bit_coverage_pc(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 1,
                                 "cli": [1 << 40], "srv": [1 << 48]})
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.coverage_cli, {1 << 40})
            self.assertEqual(state.coverage_srv, {1 << 48})

    def test_state_repair_allows_new_appends(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write_state(root)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write('{"type":"coverage","round":8,"cli":[')
            repair_trailing_partial(path)
            append_record(path, {"type": "coverage", "round": 8,
                                 "cli": [20], "srv": []})
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.coverage_cli, {1, 2, 20})

    def test_state_repair_removes_malformed_complete_tail(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write_state(root)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("not-json\n")
            repair_trailing_partial(path)
            append_record(path, {"type": "coverage", "round": 8,
                                 "cli": [20], "srv": []})
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.coverage_cli, {1, 2, 20})

    def test_state_rejects_mismatched_dfs(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write_state(root, dfs_type="nfs")
            with self.assertRaises(StateError):
                load_state(path, dfs_type="glusterfs", mounts=[root])

    def test_resume_loads_counters(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_state(root)
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            self.assertEqual(session.next_round, 8)
            self.assertEqual(session.resume_executed, 6)
            self.assertEqual(session.resume_bugs, 2)
            summary = session.summary()
            self.assertEqual(summary["coverage_cli_total"], 2)
            self.assertEqual(summary["coverage_srv_total"], 1)
            self.assertEqual(summary["dag_pair_hashes_total"], 2)
            self.assertEqual(summary["dag_sched_total"], 1)
            self.assertEqual(summary["dag_vertices_total"], 4)
            self.assertEqual(session.stats_snapshot()["executed"], 6)
            self.assertEqual(session.stats_snapshot()["bugs"], 2)
            session.close()

    def test_resume_missing_state_fails(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(StateError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                resume_feedback=True, trace_drain_ms=0)

    def test_existing_state_without_resume_fails(self):
        with tempfile.TemporaryDirectory() as root:
            self._write_state(root)
            with self.assertRaises(RuntimeError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                trace_drain_ms=0)

    def test_finish_coverage_writes_resume_state(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 3
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            self.assertTrue(session._finish_coverage(final_dir))
            state = load_state(state_path(root), dfs_type="nfs",
                               mounts=[root])
            self.assertEqual(state.coverage_cli, {1, 2})
            session.close()

    def test_finish_dag_writes_resume_state(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, dag_bin="fake-dag",
                trace_drain_ms=0)
            session.round_id = 3
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump({
                        "pair_hashes": [10, 11],
                        "sched_bit": 5,
                        "events": 1,
                        "vertices": 2,
                        "hb": 1,
                        "cc": 0,
                        "dag_semantics": "monarch-back",
                    }, handle)

            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run):
                self.assertTrue(session._finish_dag(final_dir))
            state = load_state(state_path(root), dfs_type="nfs",
                               mounts=[root])
            self.assertEqual(state.pair_hashes, {10, 11})
            self.assertEqual(state.sched_bits, {5})
            self.assertEqual(state.dag_vertices_total, 2)
            self.assertEqual(state.dag_rows[0][6], "10,11")
            session.close()

    def test_state_builds_replay_rows(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 2,
                                 "cli": [1, 2], "srv": [5],
                                 "cli_pcs": 4, "srv_pcs": 1})
            append_record(path, {"type": "coverage", "round": 4,
                                 "cli": [2, 3], "srv": [],
                                 "cli_pcs": 2, "srv_pcs": 0})
            append_record(path, {"type": "dag", "round": 5,
                                 "pair_hashes": [10, 11],
                                 "row_pair_hashes": [10, 11],
                                 "sched_bit": 7,
                                 "events": 3, "vertices": 2, "hb": 1,
                                 "cc": 1, "semantics": "monarch-back"})
            append_record(path, {"type": "dag", "round": 6,
                                 "pair_hashes": [11, 12],
                                 "row_pair_hashes": [11, 12],
                                 "sched_bit": 7,
                                 "events": 1, "vertices": 1, "hb": 1,
                                 "cc": 0, "semantics": "monarch-back"})
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.coverage_rows, [
                [2, 2, 2, 1, 1, 4, 1],
                [4, 1, 3, 0, 1, 2, 0],
            ])
            self.assertEqual(state.dag_rows, [
                [5, "monarch-back", 3, 2, 1, 1, "10,11", 2, 2, 1, 1],
                [6, "monarch-back", 1, 1, 1, 0, "11,12", 1, 3, 0, 1],
            ])
            self.assertEqual(state.next_round, 7)
            self.assertEqual(state.dag_vertices_total, 3)

    def test_resume_replays_journal_rows_missing_from_csv(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "round", "round": 3})
            append_record(path, {"type": "coverage", "round": 3,
                                 "cli": [1, 2], "srv": [5],
                                 "cli_pcs": 2, "srv_pcs": 1})
            append_record(path, {"type": "coverage", "round": 4,
                                 "cli": [2, 3], "srv": [],
                                 "cli_pcs": 2, "srv_pcs": 0})
            append_record(path, {"type": "dag", "round": 3,
                                 "pair_hashes": [10, 11],
                                 "row_pair_hashes": [10, 11],
                                 "sched_bit": 7,
                                 "events": 2, "vertices": 2, "hb": 1,
                                 "cc": 1, "semantics": "monarch-back"})
            append_record(path, {"type": "dag", "round": 4,
                                 "pair_hashes": [11, 12],
                                 "row_pair_hashes": [11, 12],
                                 "events": 1,
                                 "vertices": 1, "hb": 1, "cc": 0,
                                 "semantics": "monarch-back"})
            append_csv(os.path.join(root, "coverage.csv"),
                       COVERAGE_HEADER, [3, 2, 2, 1, 1, 2, 1])
            append_csv(os.path.join(root, "dag.csv"), DAG_HEADER,
                       [3, "monarch-back", 2, 2, 1, 1, "10,11",
                        2, 2, 1, 1])
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["iteration"] for row in rows], ["3", "4"])
            self.assertEqual(rows[1]["cli_new"], "1")
            self.assertEqual(rows[1]["cli_total"], "3")
            self.assertEqual(rows[1]["srv_new"], "0")
            self.assertEqual(rows[1]["srv_total"], "1")
            self.assertEqual(rows[1]["cli_pcs"], "2")
            with open(os.path.join(root, "dag.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["iteration"] for row in rows], ["3", "4"])
            self.assertEqual(rows[1]["pair_hashes"], "11,12")
            self.assertEqual(rows[1]["pair_hashes_new"], "1")
            self.assertEqual(rows[1]["pair_hashes_total"], "3")
            self.assertEqual(rows[1]["sched_new"], "0")
            self.assertEqual(rows[1]["sched_total"], "1")
            self.assertEqual(session.summary()["coverage_cli_total"], 3)
            self.assertEqual(session.summary()["dag_pair_hashes_total"], 3)
            session.close()

    def test_resume_rejects_csv_ahead_of_state(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 2,
                                 "cli": [1], "srv": [],
                                 "cli_pcs": 1, "srv_pcs": 0})
            append_csv(os.path.join(root, "coverage.csv"),
                       COVERAGE_HEADER, [3, 1, 1, 0, 0, 1, 0])
            with self.assertRaises(StateError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                resume_feedback=True, trace_drain_ms=0)

    def test_resume_repairs_out_of_order_csv_replay(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            for round_id, cli in ((2, [1]), (3, [2]), (4, [3])):
                append_record(path, {"type": "coverage", "round": round_id,
                                     "cli": cli, "srv": [],
                                     "cli_pcs": 1, "srv_pcs": 0})
            append_csv(os.path.join(root, "coverage.csv"),
                       COVERAGE_HEADER, [2, 1, 1, 0, 0, 1, 0])
            append_csv(os.path.join(root, "coverage.csv"),
                       COVERAGE_HEADER, [4, 1, 3, 0, 0, 1, 0])
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["iteration"] for row in rows],
                             ["2", "3", "4"])
            self.assertEqual([row["cli_total"] for row in rows],
                             ["1", "2", "3"])
            self.assertEqual(session.summary()["coverage_cli_total"], 3)
            session.close()

    def test_resume_repairs_truncated_csv_tail(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 2,
                                 "cli": [1, 2], "srv": [],
                                 "cli_pcs": 2, "srv_pcs": 0})
            with open(os.path.join(root, "coverage.csv"), "w",
                      encoding="utf-8", newline="") as handle:
                handle.write(",".join(COVERAGE_HEADER) + "\n")
                handle.write("2,1")
            session = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["iteration"], "2")
            self.assertEqual(rows[0]["cli_new"], "2")
            self.assertEqual(rows[0]["cli_total"], "2")
            session.close()

    def test_resume_rejects_orphaned_malformed_csv_row(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 2,
                                 "cli": [1], "srv": [],
                                 "cli_pcs": 1, "srv_pcs": 0})
            with open(os.path.join(root, "coverage.csv"), "w",
                      encoding="utf-8", newline="") as handle:
                handle.write(",".join(COVERAGE_HEADER) + "\n")
                handle.write("3,1")
            with self.assertRaises(StateError):
                FeedbackSession(root, "nfs", [root], enabled=True,
                                resume_feedback=True, trace_drain_ms=0)

    def test_state_rejects_malformed_middle_line(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("not-json\n")
                handle.write(json.dumps({
                    "type": "round", "round": 2}) + "\n")
            with self.assertRaises(StateError):
                load_state(path, dfs_type="nfs", mounts=[root])

    def test_state_empty_file_fails(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            open(path, "wb").close()
            with self.assertRaises(StateError) as raised:
                load_state(path, dfs_type="nfs", mounts=[root])
            self.assertIn("empty", str(raised.exception))

    def test_state_only_malformed_line_fails(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("not-json\n")
            with self.assertRaises(StateError) as raised:
                load_state(path, dfs_type="nfs", mounts=[root])
            self.assertIn("no complete records", str(raised.exception))

    def test_state_meta_only(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.next_round, 1)
            self.assertEqual(state.coverage_cli, set())
            self.assertEqual(state.dag_rows, [])

    def test_state_first_record_must_be_meta(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            append_record(path, {"type": "round", "round": 1})
            with self.assertRaises(StateError) as raised:
                load_state(path, dfs_type="nfs", mounts=[root])
            self.assertIn("no meta record", str(raised.exception))

    def test_state_last_non_object_still_fails(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("[]\n")
            with self.assertRaises(StateError):
                load_state(path, dfs_type="nfs", mounts=[root])

    def test_state_last_unknown_type_still_fails(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "bogus"})
            with self.assertRaises(StateError):
                load_state(path, dfs_type="nfs", mounts=[root])

    def test_state_ignores_partial_after_blank_lines(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "coverage", "round": 2,
                                 "cli": [1], "srv": [],
                                 "cli_pcs": 1, "srv_pcs": 0})
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("\n\n")
                handle.write('{"type":"coverage","round":3,"cli":[')
                handle.write("\n\n")
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.next_round, 3)
            self.assertEqual(state.coverage_cli, {1})

    def test_state_malformed_before_valid_line_fails(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("not-json\n")
            append_record(path, {"type": "round", "round": 2})
            with self.assertRaises(StateError):
                load_state(path, dfs_type="nfs", mounts=[root])

    def test_state_accepts_old_dag_record_without_row_hashes(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            append_record(path, {"type": "dag", "round": 3,
                                 "pair_hashes": [10, 11],
                                 "events": 1, "vertices": 1,
                                 "hb": 1, "cc": 0,
                                 "semantics": "monarch-back"})
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.pair_hashes, {10, 11})
            self.assertEqual(state.dag_rows, [])

    def test_state_rejects_duplicate_dag_round(self):
        with tempfile.TemporaryDirectory() as root:
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            record = {"type": "dag", "round": 3, "pair_hashes": [1],
                      "events": 1, "vertices": 1, "hb": 0, "cc": 0}
            append_record(path, record)
            append_record(path, record)
            with self.assertRaises(StateError):
                load_state(path, dfs_type="nfs", mounts=[root])

    def test_state_ignores_truncated_utf8_tail(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write_state(root)
            with open(path, "ab") as handle:
                handle.write(b'{"type":"coverage","round":8,"cli":["\xff')
            state = load_state(path, dfs_type="nfs", mounts=[root])
            self.assertEqual(state.next_round, 8)
            self.assertEqual(state.coverage_cli, {1, 2})

    def test_coverage_state_failure_skips_csv_and_memory(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            with mock.patch("feedback.session.append_record",
                            side_effect=OSError("state down")):
                self.assertFalse(session._finish_coverage(final_dir))
            self.assertFalse(os.path.exists(
                os.path.join(root, "coverage.csv")))
            self.assertEqual(session.coverage_seen, set())
            session.close()

    def test_dag_state_failure_skips_csv_and_memory(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, dag_bin="fake-dag",
                trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump({"pair_hashes": [10, 11], "sched_bit": 7,
                               "events": 1, "vertices": 2, "hb_pairs": 1,
                               "cc_pairs": 1}, handle)

            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run), \
                    mock.patch("feedback.session.append_record",
                               side_effect=OSError("state down")):
                self.assertFalse(session._finish_dag(final_dir))
            self.assertFalse(os.path.exists(os.path.join(root, "dag.csv")))
            self.assertEqual(session.pair_seen, set())
            self.assertEqual(session.dag_vertices_total, 0)
            session.close()

    def test_coverage_csv_failure_is_replayed_on_resume(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            with mock.patch("feedback.session.append_csv",
                            side_effect=OSError("csv down")):
                self.assertFalse(session._finish_coverage(final_dir))
            self.assertEqual(session.coverage_seen, {1, 2})
            self.assertFalse(os.path.exists(
                os.path.join(root, "coverage.csv")))
            session.close()
            resumed = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["iteration"], "2")
            self.assertEqual(rows[0]["cli_new"], "2")
            resumed.close()

    def test_dag_csv_failure_is_replayed_on_resume(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, dag_bin="fake-dag",
                trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump({"pair_hashes": [10, 11], "sched_bit": 7,
                               "events": 1, "vertices": 2, "hb_pairs": 1,
                               "cc_pairs": 1}, handle)

            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run), \
                    mock.patch("feedback.session.append_csv",
                               side_effect=OSError("csv down")):
                self.assertFalse(session._finish_dag(final_dir))
            self.assertEqual(session.pair_seen, {10, 11})
            self.assertFalse(os.path.exists(os.path.join(root, "dag.csv")))
            session.close()
            resumed = FeedbackSession(
                root, "nfs", [root], enabled=True,
                resume_feedback=True, trace_drain_ms=0)
            with open(os.path.join(root, "dag.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["iteration"], "2")
            self.assertEqual(rows[0]["pair_hashes"], "10,11")
            self.assertEqual(rows[0]["pair_hashes_new"], "2")
            self.assertEqual(rows[0]["pair_hashes_total"], "2")
            self.assertEqual(rows[0]["sched_new"], "1")
            self.assertEqual(rows[0]["sched_total"], "1")
            resumed.close()

    def test_close_reconciles_coverage_csv(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            with mock.patch("feedback.session.append_csv",
                            side_effect=OSError("csv down")):
                self.assertFalse(session._finish_coverage(final_dir))
            self.assertFalse(os.path.exists(
                os.path.join(root, "coverage.csv")))
            session.close()
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["iteration"], "2")
            self.assertEqual(rows[0]["cli_new"], "2")
            with open(os.path.join(root, "feedback_diags.jsonl"),
                      encoding="utf-8") as handle:
                diags = [json.loads(line) for line in handle]
            self.assertTrue(any(
                "close CSV reconcile" in item["diag"] for item in diags))

    def test_close_reconciles_dag_csv(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(
                root, "nfs", [root], enabled=True, dag_bin="fake-dag",
                trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)

            def fake_run(args, **kwargs):
                with open(args[2], "w", encoding="utf-8") as handle:
                    json.dump({"pair_hashes": [10, 11], "sched_bit": 7,
                               "events": 1, "vertices": 2, "hb_pairs": 1,
                               "cc_pairs": 1}, handle)

            with mock.patch("feedback.session.subprocess.run",
                            side_effect=fake_run), \
                    mock.patch("feedback.session.append_csv",
                               side_effect=OSError("csv down")):
                self.assertFalse(session._finish_dag(final_dir))
            self.assertFalse(os.path.exists(os.path.join(root, "dag.csv")))
            session.close()
            with open(os.path.join(root, "dag.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["iteration"], "2")
            self.assertEqual(rows[0]["pair_hashes"], "10,11")

    def test_close_reconcile_survives_corrupt_state(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 2
            path = state_path(root)
            ensure_meta(path, "nfs", [root])
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("not-json\n")
            append_record(path, {"type": "round", "round": 1})
            with contextlib.redirect_stderr(io.StringIO()):
                session.close()
            with open(os.path.join(root, "feedback_diags.jsonl"),
                      encoding="utf-8") as handle:
                diags = [json.loads(line) for line in handle]
            self.assertTrue(any(
                "close state reload" in item["diag"] for item in diags))

    def test_close_reconcile_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "nfs", [root], enabled=True,
                                      trace_drain_ms=0)
            session.round_id = 2
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.kcov.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"source": "kcov",
                                         "pcs": [1, 2]}) + "\n")
            with mock.patch("feedback.session.append_csv",
                            side_effect=OSError("csv down")):
                self.assertFalse(session._finish_coverage(final_dir))
            session.close()
            session.close()
            with open(os.path.join(root, "coverage.csv"),
                      encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)

    def test_resume_requires_collect_feedback(self):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            parse_args(["--mounts", "/tmp", "--resume-feedback",
                        "--dry-run"])

    def test_resume_requires_output_directory(self):
        with self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            parse_args(["--mounts", "/tmp", "--resume-feedback",
                        "--collect-feedback", "--dry-run"])


class FuzzerResumeHelpersTest(unittest.TestCase):
    def test_resume_progress_uses_session_counters(self):
        feedback_session = SimpleNamespace(
            next_round=8, resume_executed=6, resume_bugs=2)
        self.assertEqual(_resume_progress(feedback_session), (7, 6, 2))

    def test_open_run_csv_appends_only_when_resuming(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "consistency.csv")
            header = "iteration,message\n"
            with _open_run_csv(path, header, False) as handle:
                handle.write("1,first\n")
            with _open_run_csv(path, header, True) as handle:
                handle.write("2,second\n")
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(
                    handle.read(), header + "1,first\n2,second\n")
            with _open_run_csv(path, header, False) as handle:
                handle.write("3,third\n")
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), header + "3,third\n")

    def test_load_consistency_signatures(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "consistency.csv")
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write("iteration,result,bug_id,signature\n")
                handle.write("1,bug,0,abc\n")
                handle.write("2,ok,,\n")
            self.assertEqual(_load_consistency_signatures(path), {"abc"})
            self.assertEqual(
                _load_consistency_signatures(os.path.join(root, "missing")),
                set())
            with open(path, "wb") as handle:
                handle.write(b"iteration,result,bug_id,signature\n")
                handle.write(b"1,bug,0,abc\n2,\xff,,\n")
            self.assertEqual(_load_consistency_signatures(path), {"abc"})


class AttributionTest(unittest.TestCase):
    def test_ambiguous_pid_is_not_attributed(self):
        with tempfile.TemporaryDirectory() as root:
            session = FeedbackSession(root, "hmdfs", [root, root],
                                      enabled=False)
            final_dir = os.path.join(root, "final")
            os.makedirs(final_dir)
            with open(os.path.join(final_dir, "client0.calls.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"pid": 123, "client": 0}) + "\n")
                handle.write(json.dumps({"pid": 123, "client": 1}) + "\n")
            with open(os.path.join(final_dir, "events.jsonl"),
                      "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"pid": 123}) + "\n")
            self.assertTrue(session._finish_raw(final_dir, []))
            with open(os.path.join(final_dir, "input.json"),
                      encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["events"][0]["prog_idx"], -1)
            self.assertTrue(any("multiple clients" in diag
                                for diag in session.diags))
            session.close()


class ClientTidTest(unittest.TestCase):
    def test_valid_tid(self):
        self.assertEqual(_client_index_from_tid("client0"), 0)
        self.assertEqual(_client_index_from_tid("client12"), 12)

    def test_invalid_tid(self):
        for value in ("", "client", "5", "client-1", "xclient1", None, 5):
            with self.assertRaises(ValueError):
                _client_index_from_tid(value)


class _FakeProcess:
    def __init__(self, exitcode):
        self.exitcode = exitcode
        self.started = False
        self.alive = False

    def start(self):
        self.started = True

    def join(self, timeout=None):
        self.alive = False

    def is_alive(self):
        return self.alive


class RunProcessesExitCodeTest(unittest.TestCase):
    def _config(self, serial):
        return SimpleNamespace(
            serial=serial,
            operation_timeout_sec=1.0,
            start_delay_sec=0.0,
        )

    def test_serial_nonzero_exit_aborts(self):
        procs = [_FakeProcess(0), _FakeProcess(1)]
        self.assertTrue(_run_processes(procs, self._config(True)))
        self.assertTrue(procs[0].started)
        self.assertTrue(procs[1].started)

    def test_serial_zero_exit_ok(self):
        procs = [_FakeProcess(0)]
        self.assertFalse(_run_processes(procs, self._config(True)))

    def test_parallel_nonzero_exit_aborts(self):
        procs = [_FakeProcess(0), _FakeProcess(1)]
        self.assertTrue(_run_processes(procs, self._config(False)))

    def test_parallel_zero_exit_ok(self):
        procs = [_FakeProcess(0), _FakeProcess(0)]
        self.assertFalse(_run_processes(procs, self._config(False)))


if __name__ == "__main__":
    unittest.main()
