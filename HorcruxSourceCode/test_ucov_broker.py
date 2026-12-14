import json
import os
import tempfile
import unittest

from native.ucov import broker


class UcovBrokerTest(unittest.TestCase):
    def _pool(self, server):
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", delete=False)
        try:
            json.dump({"server": server, "client": list(range(16))}, handle)
        finally:
            handle.close()
        self.addCleanup(lambda: os.unlink(handle.name)
                        if os.path.exists(handle.name) else None)
        return handle.name

    def test_load_server_ids_accepts_210_unique(self):
        path = self._pool(list(range(1, 211)))
        self.assertEqual(broker.load_server_ids(path), list(range(1, 211)))

    def test_load_server_ids_rejects_short_list(self):
        path = self._pool([1, 2, 3])
        with self.assertRaises(ValueError):
            broker.load_server_ids(path)

    def test_load_server_ids_rejects_duplicates(self):
        path = self._pool([1] * 210)
        with self.assertRaises(ValueError):
            broker.load_server_ids(path)

    def test_write_all_writes_full_payload(self):
        payload = b"x" * 640
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "payload")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                broker.write_all(fd, payload)
            finally:
                os.close(fd)
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), payload)

    def test_pidfile_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "broker.pid")
            broker.write_pidfile(path)
            with open(path, "r", encoding="ascii") as handle:
                self.assertEqual(int(handle.read().strip()), os.getpid())
            broker.remove_pidfile(path)
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
