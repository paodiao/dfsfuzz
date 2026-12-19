import dataclasses
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import vm_watchdog_core as w

def _example_payload():
    return {
        "name": "core-vm",
        "host_log_dir": "/home/user/horcrux-vm-watchdog/core-vm",
        "qemu": {
            "workdir": "/home/user/trixie/nfs_image",
            "image": "/home/user/trixie/nfs_image/vm2/stretch_horcrux.qcow2",
            "pid_file": "/run/horcrux-core-vm.pid",
            "lock_file": "/run/horcrux-core-vm.lock",
            "serial_log_dir": "/home/user/trixie/nfs_image/logs/core-vm",
            "launch_argv": [
                "qemu-system-x86_64",
                "-m", "8192",
                "-smp", "8",
                "-chardev", "socket,id=SOCKSYZ,server=on,wait=off,host=localhost,port=26499",
                "-mon", "chardev=SOCKSYZ,mode=control",
                "-display", "none",
                "-serial", "file:{serial_log}",
                "-name", "CORE-VM",
                "-device", "virtio-rng-pci",
                "-enable-kvm",
                "-cpu", "host,migratable=off",
                "-netdev", "bridge,id=hn60",
                "-device", "virtio-net,netdev=hn60,mac=e6:c8:ff:09:76:3c",
                "-hda", "{image}",
                "-kernel", "bzImage",
                "-append", "root=/dev/sda console=ttyS0 net.ifnames=0 ip=192.168.0.60:::::eth0:off nokaslr",
            ],
        },
        "ssh": {
            "host": "192.168.0.60",
            "port": 22,
            "user": "root",
            "password": "secret-password",
            "options": [],
        },
        "probe": {
            "interval_sec": 60,
            "timeout_sec": 8,
            "failure_threshold": 3,
            "boot_timeout_sec": 120,
        },
        "recovery": {
            "command_timeout_sec": 900,
            "max_attempts": 3,
            "retry_delay_sec": 30,
        },
    }


def _example_config():
    return w.parse_common_config(_example_payload())[0]


def _config_with_temp_paths(config, temp, *, name="nfs-vm2"):
    return dataclasses.replace(
        config,
        name=name,
        host_log_dir=os.path.join(temp, "hostlogs"),
        qemu=dataclasses.replace(
            config.qemu,
            workdir=temp,
            image=os.path.join(temp, "disk.qcow2"),
            pid_file=os.path.join(temp, "qemu.pid"),
            lock_file=os.path.join(temp, "qemu.lock"),
            serial_log_dir=os.path.join(temp, "seriallogs"),
        ),
    )


class FakeProcScanner:
    def __init__(self, records):
        self.records = {record.pid: record for record in records}
        self.extra_pids = []

    def list_pids(self):
        return sorted(set(self.records) | set(self.extra_pids))

    def read_record(self, pid):
        return self.records.get(pid)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProc:
    def __init__(self, pid=4242, rc=None):
        self.pid = pid
        self.returncode = rc
        self.killed = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


class ConfigTests(unittest.TestCase):
    def test_ssh_password_and_options_are_optional(self):
        payload = _example_payload()
        del payload["ssh"]["password"]
        del payload["ssh"]["options"]
        config = w.parse_common_config(payload)[0]
        self.assertEqual(config.ssh.password, "")
        self.assertEqual(config.ssh.options, ())
        payload["ssh"]["password"] = None
        self.assertEqual(w.parse_common_config(payload)[0].ssh.password, "")

    def test_rejects_missing_and_unknown_fields(self):
        payload = _example_payload()
        del payload["recovery"]
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["extra"] = 1
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["qemu"]["unknown"] = True
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["ssh"]["user"] = "ubuntu"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

    def test_rejects_bad_launch_argv(self):
        cases = []
        p = _example_payload()
        p["qemu"]["launch_argv"] = [t for t in p["qemu"]["launch_argv"]
                                    if "{image}" not in t]
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"].append("{image}")
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"][p["qemu"]["launch_argv"].index("-serial") + 1] = \
            "stdio"
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"].append("-snapshot")
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"][0] = "sudo"
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"].insert(1, "{serial_log}")
        cases.append(p)
        p = _example_payload()
        p["qemu"]["launch_argv"][0] = ""
        cases.append(p)
        for payload in cases:
            with self.subTest(payload=payload["qemu"]["launch_argv"]):
                with self.assertRaises(w.ConfigError):
                    w.parse_common_config(payload)

    def test_rejects_bad_numbers_and_types(self):
        cases = [
            ("ssh", "port", 0),
            ("ssh", "port", True),
            ("ssh", "port", 70000),
            ("probe", "failure_threshold", 0),
            ("probe", "failure_threshold", True),
            ("probe", "interval_sec", 0),
            ("probe", "timeout_sec", float("nan")),
            ("recovery", "max_attempts", 0),
            ("recovery", "retry_delay_sec", -1),
        ]
        for section, key, value in cases:
            with self.subTest(section=section, key=key, value=value):
                payload = _example_payload()
                payload[section][key] = value
                with self.assertRaises(w.ConfigError):
                    w.parse_common_config(payload)

        payload = _example_payload()
        payload["ssh"]["options"] = [""]
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["name"] = "bad name"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["host_log_dir"] = "/tmp/a\nb"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

    def test_parse_common_config_returns_extra_fields(self):
        payload = _example_payload()
        payload["campaign"] = {"any": "payload"}
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)
        config, extras = w.parse_common_config(
            payload, required_extra_fields=("campaign",))
        self.assertEqual(config.name, "core-vm")
        self.assertEqual(extras, {"campaign": {"any": "payload"}})

        payload["future_section"] = {"x": 1}
        config, extras = w.parse_common_config(
            payload,
            required_extra_fields=("campaign",),
            optional_extra_fields=("future_section",),
        )
        self.assertEqual(extras["future_section"], {"x": 1})

        with self.assertRaises(w.ConfigError):
            w.parse_common_config(
                payload, required_extra_fields=("campaign", "future_section"),
                optional_extra_fields=("future_section",))

    def test_load_config_file_and_bad_json(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(_example_payload(), handle)
            loaded = w.parse_common_config(w.read_config_payload(path))[0]
            self.assertEqual(loaded.name, "core-vm")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(w.ConfigError):
                w.read_config_payload(path)
            with self.assertRaises(w.ConfigError):
                w.read_config_payload(os.path.join(temp, "missing.json"))

    def test_core_source_has_no_nfs_specific_implementation(self):
        with open(w.__file__, "r", encoding="utf-8") as handle:
            source = handle.read()
        for token in (
            "nfs_vm_watchdog",
            "nfs_vm_guest_recover",
            "nfs_recovery_script_args",
            "start_nfs_server.sh",
            "run_nfs_campaign.py",
        ):
            self.assertNotIn(token, source)

    def test_resolve_qemu_executable_and_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            exe = os.path.join(temp, "qemu-system-x86_64")
            with open(exe, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")
            if os.name == "posix":
                os.chmod(exe, 0o755)
            self.assertEqual(w.resolve_qemu_executable(exe), os.path.realpath(exe))
            self.assertEqual(
                w.resolve_qemu_executable("./qemu-system-x86_64",
                                          workdir=temp),
                os.path.realpath(exe))
        with self.assertRaises(w.ConfigError):
            w.resolve_qemu_executable("/no/such/qemu")

    def test_rejects_overflow_and_invalid_config_paths(self):
        payload = _example_payload()
        payload["probe"]["interval_sec"] = 10 ** 400
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["host_log_dir"] = "/tmp/logs/"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["host_log_dir"] = "/tmp/../logs"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["qemu"]["pid_file"] = payload["qemu"]["lock_file"]
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

    def test_rejects_embedded_image_and_extra_serial_modes(self):
        payload = _example_payload()
        argv = payload["qemu"]["launch_argv"]
        index = argv.index("-hda")
        argv[index] = "-drive"
        argv[index + 1] = "file={image},format=qcow2"
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["qemu"]["launch_argv"].extend(["-serial", "mon:stdio"])
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["qemu"]["launch_argv"].extend(["-chardev", "stdio,id=foo"])
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

        payload = _example_payload()
        payload["qemu"]["launch_argv"].extend(["-chardev=stdio,id=foo"])
        with self.assertRaises(w.ConfigError):
            w.parse_common_config(payload)

    def test_validate_recovery_invocation(self):
        with tempfile.TemporaryDirectory() as temp:
            script = os.path.join(temp, "recover.sh")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/bash\n")
            w.validate_recovery_invocation(w.RecoveryInvocation(script, ("a",)))
            empty = os.path.join(temp, "empty.sh")
            open(empty, "w", encoding="utf-8").close()
            with self.assertRaises(w.ConfigError):
                w.validate_recovery_invocation(w.RecoveryInvocation(empty, ()))
            with self.assertRaises(w.ConfigError):
                w.validate_recovery_invocation(w.RecoveryInvocation(
                    "./relative.sh", ()))
            with self.assertRaises(w.ConfigError):
                w.validate_recovery_invocation(w.RecoveryInvocation(
                    os.path.join(temp, "missing.sh"), ()))

    def test_validate_environment_requires_tools_and_root(self):
        config = _example_config()
        with mock.patch.object(w.os, "name", "posix"), \
                mock.patch.object(w.os, "geteuid", return_value=1000,
                                  create=True), \
                mock.patch.object(w, "fcntl", object()):
            with self.assertRaises(w.ConfigError):
                w.validate_environment(config)

        with mock.patch.object(w.os, "name", "posix"), \
                mock.patch.object(w.os, "geteuid", return_value=0,
                                  create=True), \
                mock.patch.object(w, "fcntl", object()), \
                mock.patch.object(w.shutil, "which",
                                  side_effect=lambda name: (
                                      "/usr/bin/ssh" if name == "ssh" else None)):
            with self.assertRaises(w.ConfigError):
                w.validate_environment(config)

        with mock.patch.object(w.os, "name", "posix"), \
                mock.patch.object(w.os, "geteuid", return_value=0,
                                  create=True), \
                mock.patch.object(w, "fcntl", object()), \
                mock.patch.object(w.shutil, "which", return_value=None):
            with self.assertRaises(w.ConfigError):
                w.validate_environment(config)

    def test_file_lock_uses_flock_and_rejects_busy(self):
        class FakeFcntl:
            LOCK_EX = 2
            LOCK_NB = 4
            calls = []

            @classmethod
            def flock(cls, fd, op):
                cls.calls.append((fd, op))

        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "vm.lock")
            with mock.patch.object(w, "fcntl", FakeFcntl):
                lock = w.FileLock(path)
                lock.acquire()
                self.assertTrue(os.path.isfile(path))
                with open(path, "r", encoding="utf-8") as handle:
                    self.assertEqual(handle.read().strip(), str(os.getpid()))
                lock.release()
                self.assertEqual(FakeFcntl.calls[0][1],
                                 FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB)

        class BusyFcntl:
            LOCK_EX = 2
            LOCK_NB = 4

            @staticmethod
            def flock(fd, op):
                raise OSError("busy")

        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(w, "fcntl", BusyFcntl):
                with self.assertRaises(w.WatchdogError):
                    w.FileLock(os.path.join(temp, "vm.lock")).acquire()


class ProcessDiscoveryTests(unittest.TestCase):
    def test_parse_stat_state(self):
        self.assertEqual(w.parse_stat_state("123 (qemu (test)) S 1 2"), "S")
        self.assertEqual(w.parse_stat_state("123 (x) Z"), "Z")
        self.assertEqual(w.parse_stat_state("bad"), "")

    def test_discovers_only_matching_live_qemu(self):
        config = _example_config()
        qemu = "/usr/bin/qemu-system-x86_64"
        image = config.qemu.image
        records = [
            w.ProcRecord(101, (qemu, "-hda", image), qemu, "S"),
            w.ProcRecord(102, ("/usr/bin/other", "-hda", image),
                         "/usr/bin/other", "S"),
            w.ProcRecord(103, (qemu, "-hda", image + "2"), qemu, "S"),
            w.ProcRecord(104, (qemu, "-hda", image), qemu, "Z"),
            w.ProcRecord(105, (qemu, "-hda", image), "", "S"),
            w.ProcRecord(106, (qemu, "-hda", image), "/usr/bin/qemu-system-x86_64", "R"),
        ]
        scanner = FakeProcScanner(records)
        self.assertEqual(w.discover_qemu_pids(config, scanner, qemu), [101, 106])
        self.assertEqual(sorted(w.discover_qemu_pids(config, scanner, qemu)),
                         [101, 106])

    def test_pid_matches_revalidates_state_and_exe(self):
        config = _example_config()
        qemu = "/usr/bin/qemu-system-x86_64"
        wd = w.Watchdog(config, log=lambda _m: None, qemu_exe=qemu)
        good = w.ProcRecord(101, (qemu, "-hda", config.qemu.image), qemu, "S")
        wd.proc_scanner = FakeProcScanner([good])
        self.assertTrue(wd.pid_matches(101))
        wd.proc_scanner = FakeProcScanner([
            w.ProcRecord(101, (qemu, "-hda", config.qemu.image), qemu, "Z")])
        self.assertFalse(wd.pid_matches(101))
        wd.proc_scanner = FakeProcScanner([
            w.ProcRecord(101, (qemu, "-hda", config.qemu.image),
                         "/usr/bin/other", "S")])
        self.assertFalse(wd.pid_matches(101))


class QemuAndStateTests(unittest.TestCase):
    def test_replace_placeholders(self):
        config = _example_config()
        argv = w.replace_launch_placeholders(
            config.qemu.launch_argv, "/disk.qcow2", "/logs/serial-1.log")
        self.assertIn("/disk.qcow2", argv)
        self.assertIn("file:/logs/serial-1.log", argv)
        self.assertNotIn("{image}", " ".join(argv))
        self.assertNotIn("{serial_log}", " ".join(argv))

    def test_allocate_boot_log_paths_collision_suffix(self):
        config = _example_config()
        exists_calls = []

        def fake_exists(path):
            exists_calls.append(path)
            return len(exists_calls) == 1

        with mock.patch.object(w.os.path, "exists", side_effect=fake_exists):
            serial, qemu = w.allocate_boot_log_paths(config, now=1766129400.0)
        self.assertTrue(serial.endswith(".log"))
        self.assertTrue(qemu.endswith(".log"))
        self.assertIn("-1.log", serial)
        self.assertIn("-1.log", qemu)
        self.assertNotEqual(os.path.dirname(serial), os.path.dirname(qemu))

    def test_allocate_boot_log_paths_no_collision(self):
        config = _example_config()
        with mock.patch.object(w.os.path, "exists", return_value=False):
            serial, qemu = w.allocate_boot_log_paths(config, now=1766129400.0)
        self.assertTrue(serial.startswith(
            os.path.join(config.qemu.serial_log_dir, "serial-")))
        self.assertTrue(qemu.startswith(
            os.path.join(config.host_log_dir, "qemu-")))
        self.assertFalse(serial.endswith("-1.log"))

    def test_spawn_qemu_argv_cwd_and_log(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            log = []
            fake_proc = FakeProc(pid=777)
            with mock.patch.object(w.subprocess, "Popen",
                                   return_value=fake_proc) as popen:
                result = w.spawn_qemu(config, log.append)
            self.assertEqual(result.pid, 777)
            self.assertTrue(os.path.isfile(result.qemu_log))
            kwargs = popen.call_args.kwargs
            argv = popen.call_args.args[0]
            self.assertEqual(kwargs["cwd"], config.qemu.workdir)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertTrue(kwargs["start_new_session"])
            self.assertIn(config.qemu.image, argv)
            self.assertIn("file:" + result.serial_log, argv)
            self.assertNotIn("{image}", " ".join(argv))
            self.assertTrue(any("qemu launch:" in line for line in log))

    def test_record_and_read_current_boot(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            result = w.LaunchResult(
                pid=777, proc=FakeProc(777),
                serial_log=os.path.join(temp, "seriallogs", "serial-x.log"),
                qemu_log=os.path.join(temp, "hostlogs", "qemu-x.log"),
                argv=("qemu",), started_at=12.5)
            w.record_current_boot(config, result)
            with open(config.qemu.pid_file, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read().strip(), "777")
            payload = w.read_current_boot(config)
            self.assertEqual(payload["qemu_pid"], 777)
            self.assertEqual(payload["serial_log"], result.serial_log)
            self.assertEqual(payload["qemu_log"], result.qemu_log)

    def test_tail_text_from_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "log")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("0123456789")
            self.assertEqual(w.tail_text_from_file(path, 4), "6789")
            self.assertEqual(w.tail_text_from_file(
                os.path.join(temp, "missing")), "")

    def test_attach_existing_uses_current_boot_only_if_pid_matches(self):
        wd = w.Watchdog(_example_config(), log=lambda _m: None,
                        qemu_exe="/usr/bin/qemu-system-x86_64")
        with mock.patch.object(wd, "discover_qemu_pids", return_value=[55]), \
                mock.patch.object(w, "read_current_boot", return_value={
                    "qemu_pid": 55, "serial_log": "/s.log", "qemu_log": "/q.log"}):
            self.assertEqual(wd.attach_existing(), 55)
        self.assertEqual(wd.current_serial_log, "/s.log")
        self.assertEqual(wd.current_qemu_log, "/q.log")

        wd = w.Watchdog(_example_config(), log=lambda _m: None,
                        qemu_exe="/usr/bin/qemu-system-x86_64")
        with mock.patch.object(wd, "discover_qemu_pids", return_value=[55]), \
                mock.patch.object(w, "read_current_boot", return_value={
                    "qemu_pid": 44, "serial_log": "/s.log", "qemu_log": "/q.log"}):
            wd.attach_existing()
        self.assertEqual(wd.current_serial_log, "unknown")
        self.assertEqual(wd.current_qemu_log, "unknown")

    def test_attach_existing_rejects_zero_or_multiple(self):
        wd = w.Watchdog(_example_config(), log=lambda _m: None,
                        qemu_exe="/usr/bin/qemu-system-x86_64")
        with mock.patch.object(wd, "discover_qemu_pids", return_value=[]):
            with self.assertRaises(w.WatchdogError):
                wd.attach_existing()
        with mock.patch.object(wd, "discover_qemu_pids", return_value=[1, 2]):
            with self.assertRaises(w.FatalIsolationError):
                wd.attach_existing()


class SshClientTests(unittest.TestCase):
    def test_ssh_argv_password_and_key_modes(self):
        base = _example_config()
        client = w.SshClient(base)
        argv = client.base_argv()
        self.assertEqual(argv[:3], ["sshpass", "-e", "ssh"])
        self.assertNotIn(base.ssh.password, argv)
        self.assertNotIn("BatchMode=yes", argv)
        for option in ("StrictHostKeyChecking=no",
                       "UserKnownHostsFile=/dev/null",
                       "ConnectTimeout=5", "ServerAliveInterval=2",
                       "ServerAliveCountMax=2"):
            self.assertIn(option, argv)
        self.assertIn("-p", argv)
        self.assertEqual(argv[-1], "root@192.168.0.60")

        key_payload = _example_payload()
        key_payload["ssh"]["password"] = ""
        key_payload["ssh"]["options"] = ["-i", "/root/.ssh/id_ed25519"]
        key_config = w.parse_common_config(key_payload)[0]
        key_argv = w.SshClient(key_config).base_argv()
        self.assertEqual(key_argv[0], "ssh")
        self.assertIn("BatchMode=yes", key_argv)
        self.assertEqual(key_argv[-3:],
                         ["-i", "/root/.ssh/id_ed25519", "root@192.168.0.60"])

    def test_run_sets_sshpass_env_only_for_child(self):
        config = _example_config()
        fake = FakeProc(pid=10)
        fake.returncode = 0
        fake.communicate = mock.Mock(return_value=(b"ok", b""))
        calls = []

        def fake_popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return fake

        client = w.SshClient(config, popen=fake_popen)
        result = client.run(client.base_argv() + ["true"], 5.0)
        self.assertEqual(result.stdout, "ok")
        argv, kwargs = calls[0]
        self.assertNotIn(config.ssh.password, " ".join(argv))
        self.assertEqual(kwargs["env"]["SSHPASS"], config.ssh.password)

        key_payload = _example_payload()
        key_payload["ssh"]["password"] = ""
        key_config = w.parse_common_config(key_payload)[0]
        with mock.patch.dict(os.environ, {"SSHPASS": "stale"}, clear=False):
            w.SshClient(key_config, popen=fake_popen).run(
                ["ssh", "host", "true"], 5.0)
        self.assertNotIn("SSHPASS", calls[-1][1]["env"])

    def test_probe_parses_uptime_and_reports_failures(self):
        config = _example_config()

        class FakePopenClient(w.SshClient):
            def __init__(self, results):
                super().__init__(config)
                self.results = list(results)
                self.commands = []

            def run(self, argv, timeout, stdin_data=None):
                self.commands.append((argv, timeout, stdin_data))
                item = self.results.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        client = FakePopenClient([
            w.CommandResult(0, "123.45 67.89\n", ""),
            w.CommandResult(0, "not-a-number\n", ""),
            w.CommandResult(255, "", "permission denied\n"),
            w.CommandTimeout("timed out"),
        ])
        ok, detail = client.probe(8.0)
        self.assertTrue(ok)
        self.assertIn("123.45", detail)
        self.assertEqual(client.commands[-1][0][-1], "cat /proc/uptime")
        self.assertEqual(client.commands[-1][1], 8.0)
        self.assertFalse(client.probe(8.0)[0])
        ok, detail = client.probe(8.0)
        self.assertFalse(ok)
        self.assertIn("rc=255", detail)
        ok, detail = client.probe(8.0)
        self.assertFalse(ok)
        self.assertIn("timeout", detail)

    def test_probe_timeout_kills_group(self):
        config = _example_config()
        fake = FakeProc(pid=99)

        def communicate(input=None, timeout=None):
            if timeout == 8.0:
                raise subprocess.TimeoutExpired(["ssh"], timeout)
            return b"", b""

        fake.communicate = communicate
        client = w.SshClient(config, popen=lambda argv, **kw: fake)
        with mock.patch.object(w, "_kill_process_group") as killer:
            ok, detail = client.probe(8.0)
        self.assertFalse(ok)
        self.assertIn("timeout", detail)
        killer.assert_called_once_with(fake)

    def test_timeout_preserves_partial_output(self):
        config = _example_config()
        fake = FakeProc(pid=99)
        calls = []

        def communicate(input=None, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(
                    ["ssh"], 8.0, output=b"partial-out",
                    stderr=b"partial-err")
            return b"", b""

        fake.communicate = communicate
        client = w.SshClient(config, popen=lambda argv, **kw: fake)
        with mock.patch.object(w, "_kill_process_group") as killer:
            with self.assertRaises(w.CommandTimeout) as caught:
                client.run(["ssh", "host", "cmd"], 8.0)
        self.assertEqual(caught.exception.stdout, "partial-out")
        self.assertEqual(caught.exception.stderr, "partial-err")
        killer.assert_called_once_with(fake)

    def test_stop_requested_kills_ssh_group(self):
        config = _example_config()
        fake = FakeProc(pid=77)
        calls = []

        def communicate(input=None, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise w.StopRequested("stop")
            return b"", b""

        fake.communicate = communicate
        client = w.SshClient(config, popen=lambda argv, **kw: fake)
        with mock.patch.object(w, "_kill_process_group") as killer:
            with self.assertRaises(w.StopRequested):
                client.run(["ssh", "host", "cmd"], 8.0)
        killer.assert_called_once_with(fake)

    def test_parse_uptime(self):
        self.assertEqual(w.parse_uptime("1.25 2.0\n"), 1.25)
        self.assertIsNone(w.parse_uptime(""))
        self.assertIsNone(w.parse_uptime("-1 0"))
        self.assertIsNone(w.parse_uptime("nan 0"))
        self.assertIsNone(w.parse_uptime("abc"))

    def test_run_recovery_quotes_args_and_pipes_script(self):
        config = _example_config()

        class FakePopen:
            def __init__(self):
                self.pid = 1
                self.returncode = 0

            def communicate(self, input=None, timeout=None):
                self.input = input
                return b"status=started\n", b""

        fake = FakePopen()
        seen = {}

        def fake_popen(argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            return fake

        client = w.SshClient(config, popen=fake_popen)
        args = ["run dir", "x'y", "/tmp/normal"]
        result = client.run_recovery(args, b"#!/bin/bash\n", 900.0)
        self.assertEqual(result.returncode, 0)
        remote = seen["argv"][-1]
        self.assertTrue(remote.startswith("bash -s -- "))
        self.assertIn("'run dir'", remote)
        self.assertIn("'x'\"'\"'y'", remote)
        self.assertEqual(fake.input, b"#!/bin/bash\n")
        self.assertEqual(seen["kwargs"]["stdin"], subprocess.PIPE)
        self.assertNotIn(config.ssh.password, " ".join(seen["argv"]))


class StopAndBootTests(unittest.TestCase):
    def _watchdog(self):
        config = _example_config()
        return w.Watchdog(config, log=lambda _m: None,
                          qemu_exe="/usr/bin/qemu-system-x86_64")

    def test_stop_missing_pid_and_term_success(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[])
        wd._kill_pid = mock.Mock()
        self.assertTrue(wd.stop_verified_pid(5))
        wd._kill_pid.assert_not_called()

        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[5])
        wd._kill_pid = mock.Mock()
        wd._wait_pid_gone = mock.Mock(return_value=True)
        self.assertTrue(wd.stop_verified_pid(5))
        wd._kill_pid.assert_called_once_with(5, w.SIGTERM)
        wd._wait_pid_gone.assert_called_once_with(5, w.TERM_GRACE_SEC)

    def test_stop_term_timeout_uses_sigkill_after_revalidation(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[5])
        wd._kill_pid = mock.Mock()
        wd._wait_pid_gone = mock.Mock(side_effect=[False, True])
        self.assertTrue(wd.stop_verified_pid(5))
        self.assertEqual([c.args for c in wd._kill_pid.call_args_list],
                         [(5, w.SIGTERM), (5, w.SIGKILL)])
        self.assertGreaterEqual(wd.discover_qemu_pids.call_count, 2)

    def test_stop_skips_sigkill_if_pid_replaced_or_gone(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(side_effect=[[5], []])
        wd._kill_pid = mock.Mock()
        wd._wait_pid_gone = mock.Mock(return_value=False)
        self.assertTrue(wd.stop_verified_pid(5))
        wd._kill_pid.assert_called_once_with(5, w.SIGTERM)

    def test_stop_fails_if_process_never_exits(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[5])
        wd._kill_pid = mock.Mock()
        wd._wait_pid_gone = mock.Mock(return_value=False)
        self.assertFalse(wd.stop_verified_pid(5))
        self.assertEqual([c.args for c in wd._kill_pid.call_args_list],
                         [(5, w.SIGTERM), (5, w.SIGKILL)])

    def test_stop_multiple_pids_fatal_before_signal(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[5, 6])
        wd._kill_pid = mock.Mock()
        with self.assertRaises(w.FatalIsolationError):
            wd.stop_verified_pid(5)
        wd._kill_pid.assert_not_called()

    def test_launch_new_qemu_refuses_existing_or_multiple_pids(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[9])
        with mock.patch.object(w, "spawn_qemu") as spawn:
            self.assertFalse(wd.launch_new_qemu())
        spawn.assert_not_called()

        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[9, 10])
        with mock.patch.object(w, "spawn_qemu") as spawn:
            with self.assertRaises(w.FatalIsolationError):
                wd.launch_new_qemu()
        spawn.assert_not_called()

    def test_wait_pid_gone_polls_with_clock(self):
        wd = self._watchdog()
        fake_clock = FakeClock()
        wd.clock = fake_clock.clock
        wd.sleep = fake_clock.sleep
        wd.pid_matches = mock.Mock(side_effect=[True, True, False])
        self.assertTrue(wd._wait_pid_gone(5, 1.0))
        self.assertEqual(fake_clock.sleeps, [w.STOP_POLL_INTERVAL_SEC,
                                             w.STOP_POLL_INTERVAL_SEC])

    def test_wait_ssh_ready_success_and_early_exit(self):
        wd = self._watchdog()
        fake_clock = FakeClock()
        wd.clock = fake_clock.clock
        wd.sleep = fake_clock.sleep
        wd.discover_qemu_pids = mock.Mock(return_value=[42])
        wd.probe_ssh = mock.Mock(side_effect=[(False, "refused"),
                                              (True, "uptime=1")])
        self.assertTrue(wd.wait_ssh_ready(42, 10.0))
        self.assertEqual(fake_clock.sleeps, [w.BOOT_POLL_INTERVAL_SEC])
        self.assertEqual(wd.probe_ssh.call_count, 2)

        wd = self._watchdog()
        fake_clock = FakeClock()
        wd.clock = fake_clock.clock
        wd.sleep = fake_clock.sleep
        wd.discover_qemu_pids = mock.Mock(side_effect=[[42], []])
        wd.probe_ssh = mock.Mock(return_value=(False, "refused"))
        self.assertFalse(wd.wait_ssh_ready(42, 10.0))
        self.assertEqual(fake_clock.sleeps, [w.BOOT_POLL_INTERVAL_SEC])
        self.assertEqual(wd.probe_ssh.call_count, 1)

    def test_wait_ssh_ready_timeout(self):
        wd = self._watchdog()
        fake_clock = FakeClock()
        wd.clock = fake_clock.clock
        wd.sleep = fake_clock.sleep
        wd.discover_qemu_pids = mock.Mock(return_value=[42])
        wd.probe_ssh = mock.Mock(return_value=(False, "refused"))
        self.assertFalse(wd.wait_ssh_ready(42, 3.0))
        self.assertGreaterEqual(fake_clock.now, 3.0)

    def test_wait_ssh_ready_multiple_pids_fatal(self):
        wd = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[42, 43])
        with self.assertRaises(w.FatalIsolationError):
            wd.wait_ssh_ready(42, 3.0)

    def test_launch_and_wait_stops_new_qemu_on_failure(self):
        wd = self._watchdog()
        wd.launch_new_qemu = mock.Mock(side_effect=lambda: (
            setattr(wd, "current_pid", 777) or True))
        wd.current_qemu_log = "/tmp/qemu.log"
        wd.wait_ssh_ready = mock.Mock(return_value=False)
        wd._log_qemu_tail = mock.Mock()
        wd.stop_verified_pid = mock.Mock(return_value=True)
        self.assertFalse(wd.launch_and_wait_ssh())
        wd.stop_verified_pid.assert_called_once_with(777)


class MonitorLoopTests(unittest.TestCase):
    def _watchdog(self):
        config = _example_config()
        fake_clock = FakeClock()
        logs = []
        wd = w.Watchdog(config, log=logs.append,
                        qemu_exe="/usr/bin/qemu-system-x86_64",
                        sleep=fake_clock.sleep, clock=fake_clock.clock)
        return wd, fake_clock, logs

    def test_ssh_failure_threshold_triggers_dead(self):
        wd, fake_clock, logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101])
        wd.probe_ssh = mock.Mock(return_value=(False, "timeout"))
        self.assertEqual(wd.monitor_until_dead(), "ssh_unreachable")
        self.assertEqual(wd.probe_ssh.call_count, 3)
        self.assertEqual(fake_clock.sleeps, [60.0, 60.0])
        self.assertTrue(any("count=3/3" in line for line in logs))

    def test_probe_failure_resets_after_success(self):
        wd, fake_clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101])
        wd.probe_ssh = mock.Mock(side_effect=[
            (False, "e"), (False, "e"), (True, "ok"),
            (False, "e"), (False, "e"), (False, "e")])
        self.assertEqual(wd.monitor_until_dead(), "ssh_unreachable")
        self.assertEqual(wd.probe_ssh.call_count, 6)
        self.assertEqual(fake_clock.sleeps, [60.0] * 5)

    def test_qemu_disappearing_is_dead_without_ssh_wait(self):
        wd, fake_clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(side_effect=[[101], []])
        wd.probe_ssh = mock.Mock(return_value=(True, "ok"))
        self.assertEqual(wd.monitor_until_dead(), "qemu_missing")
        self.assertEqual(wd.probe_ssh.call_count, 1)
        self.assertEqual(fake_clock.sleeps, [60.0])

    def test_multiple_pids_fatal_without_probe(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101, 102])
        wd.probe_ssh = mock.Mock()
        with self.assertRaises(w.FatalIsolationError):
            wd.monitor_until_dead()
        wd.probe_ssh.assert_not_called()

    def test_pid_change_resets_failures_and_refreshes_log_paths(self):
        wd, fake_clock, logs = self._watchdog()
        wd.current_pid = 101
        wd.current_serial_log = "/old-serial.log"
        wd.current_qemu_log = "/old-qemu.log"
        wd.discover_qemu_pids = mock.Mock(
            side_effect=[[101], [202], [202], [202]])
        wd.probe_ssh = mock.Mock(return_value=(False, "refused"))
        with mock.patch.object(w, "read_current_boot", return_value={
                "qemu_pid": 202,
                "serial_log": "/new-serial.log",
                "qemu_log": "/new-qemu.log"}):
            self.assertEqual(wd.monitor_until_dead(), "ssh_unreachable")
        self.assertEqual(wd.probe_ssh.call_count, 4)
        self.assertEqual(wd.current_pid, 202)
        self.assertEqual(wd.current_serial_log, "/new-serial.log")
        self.assertEqual(wd.current_qemu_log, "/new-qemu.log")
        self.assertTrue(any("serial_log=/new-serial.log" in line for line in logs))


class RecoveryTests(unittest.TestCase):
    def _watchdog(self):
        config = _example_config()
        fake_clock = FakeClock()
        logs = []
        wd = w.Watchdog(config, log=logs.append,
                        qemu_exe="/usr/bin/qemu-system-x86_64",
                        sleep=fake_clock.sleep, clock=fake_clock.clock)
        return wd, fake_clock, logs

    def test_ensure_healthy_does_not_restart(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101])
        wd.probe_ssh = mock.Mock(return_value=(True, "up"))
        wd.stop_verified_pid = mock.Mock()
        wd.launch_and_wait_ssh = mock.Mock()
        self.assertTrue(wd.ensure_vm_ready_for_recovery())
        wd.stop_verified_pid.assert_not_called()
        wd.launch_and_wait_ssh.assert_not_called()

    def test_ensure_unreachable_stops_then_launches(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101])
        wd.probe_ssh = mock.Mock(return_value=(False, "hang"))
        wd.stop_verified_pid = mock.Mock(return_value=True)
        wd.launch_and_wait_ssh = mock.Mock(return_value=True)
        self.assertTrue(wd.ensure_vm_ready_for_recovery())
        wd.stop_verified_pid.assert_called_once_with(101)
        wd.launch_and_wait_ssh.assert_called_once_with()

    def test_ensure_stop_failure_does_not_launch_duplicate(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[101])
        wd.probe_ssh = mock.Mock(return_value=(False, "hang"))
        wd.stop_verified_pid = mock.Mock(return_value=False)
        wd.launch_and_wait_ssh = mock.Mock(return_value=True)
        self.assertFalse(wd.ensure_vm_ready_for_recovery())
        wd.launch_and_wait_ssh.assert_not_called()

    def test_ensure_no_pid_launches(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[])
        wd.launch_and_wait_ssh = mock.Mock(return_value=True)
        self.assertTrue(wd.ensure_vm_ready_for_recovery())
        wd.launch_and_wait_ssh.assert_called_once_with()

    def test_ensure_multiple_pids_fatal(self):
        wd, _clock, _logs = self._watchdog()
        wd.discover_qemu_pids = mock.Mock(return_value=[1, 2])
        with self.assertRaises(w.FatalIsolationError):
            wd.ensure_vm_ready_for_recovery()

    def test_recover_retries_guest_script_without_restarting_vm(self):
        wd, fake_clock, _logs = self._watchdog()
        wd.ensure_vm_ready_for_recovery = mock.Mock(return_value=True)
        wd.run_guest_recovery = mock.Mock(side_effect=[False, True])
        wd.recover_from_dead("ssh_unreachable")
        self.assertEqual(wd.run_guest_recovery.call_count, 2)
        self.assertEqual(fake_clock.sleeps, [30.0])

    def test_recover_retries_boot_failure(self):
        wd, fake_clock, _logs = self._watchdog()
        wd.ensure_vm_ready_for_recovery = mock.Mock(side_effect=[False, True])
        wd.run_guest_recovery = mock.Mock(return_value=True)
        wd.recover_from_dead("qemu_missing")
        self.assertEqual(wd.ensure_vm_ready_for_recovery.call_count, 2)
        self.assertEqual(wd.run_guest_recovery.call_count, 1)
        self.assertEqual(fake_clock.sleeps, [30.0])

    def test_recover_exhausted_stops_after_max_attempts(self):
        wd, fake_clock, logs = self._watchdog()
        wd.ensure_vm_ready_for_recovery = mock.Mock(return_value=True)
        wd.run_guest_recovery = mock.Mock(return_value=False)
        with self.assertRaises(w.RecoveryExhausted):
            wd.recover_from_dead("ssh_unreachable")
        self.assertEqual(wd.run_guest_recovery.call_count, 3)
        self.assertEqual(fake_clock.sleeps, [30.0, 30.0])
        self.assertTrue(any("VM recovery exhausted" in line for line in logs))

    def test_run_guest_recovery_uses_invocation_and_handles_results(self):
        with tempfile.TemporaryDirectory() as temp:
            script = os.path.join(temp, "guest.sh")
            with open(script, "wb") as handle:
                handle.write(b"#!/bin/bash\nexit 0\n")
            wd, _clock, logs = self._watchdog()
            wd.recovery_invocation = w.RecoveryInvocation(
                script_path=script, args=("arg-one", "arg two"))
            wd.ssh = mock.Mock()
            wd.ssh.run_recovery.return_value = w.CommandResult(
                0, "status=started\nrun_pid=123\n", "restore progress\n")
            self.assertTrue(wd.run_guest_recovery())
            call = wd.ssh.run_recovery.call_args
            self.assertEqual(call.args[0], ["arg-one", "arg two"])
            self.assertEqual(call.args[1], b"#!/bin/bash\nexit 0\n")
            self.assertEqual(call.args[2], 900.0)
            self.assertTrue(any("status=started" in line for line in logs))
            self.assertTrue(any("restore progress" in line for line in logs))

            wd.ssh.run_recovery.return_value = w.CommandResult(
                0, "", "")
            self.assertFalse(wd.run_guest_recovery())

            wd.ssh.run_recovery.return_value = w.CommandResult(
                0, "status=surprise\n", "")
            self.assertFalse(wd.run_guest_recovery())

            wd.ssh.run_recovery.return_value = w.CommandResult(
                1, "partial\n", "setup failed\n")
            self.assertFalse(wd.run_guest_recovery())
            self.assertTrue(any("setup failed" in line for line in logs))

            wd.ssh.run_recovery.side_effect = w.CommandTimeout(
                "slow", stdout="timeout-out", stderr="timeout-err")
            self.assertFalse(wd.run_guest_recovery())
            self.assertTrue(any("timeout-out" in line for line in logs))
            self.assertTrue(any("timeout-err" in line for line in logs))
            wd.ssh.run_recovery.side_effect = None

            wd.recovery_invocation = w.RecoveryInvocation(
                script_path=os.path.join(temp, "missing.sh"), args=())
            self.assertFalse(wd.run_guest_recovery())

            empty = os.path.join(temp, "empty.sh")
            open(empty, "w", encoding="utf-8").close()
            wd.recovery_invocation = w.RecoveryInvocation(empty, ())
            self.assertFalse(wd.run_guest_recovery())

            wd.recovery_invocation = None
            self.assertFalse(wd.run_guest_recovery())

    def test_run_monitor_loop_recovers_after_dead(self):
        wd, _clock, logs = self._watchdog()
        wd.monitor_until_dead = mock.Mock(side_effect=[w.StopRequested()])
        with self.assertRaises(w.StopRequested):
            wd.run_monitor_loop()

        wd, _clock, logs = self._watchdog()
        calls = []

        def monitor():
            calls.append("monitor")
            if calls.count("monitor") >= 2:
                raise w.StopRequested()
            return "ssh_unreachable"

        def recover(reason):
            calls.append(("recover", reason))

        wd.monitor_until_dead = monitor
        wd.recover_from_dead = recover
        with self.assertRaises(w.StopRequested):
            wd.run_monitor_loop()
        self.assertEqual(calls, [
            "monitor", ("recover", "ssh_unreachable"), "monitor"])


class CliAndLaunchTests(unittest.TestCase):
    def test_launch_vm_only_success_and_immediate_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            log = []
            fake_lock = mock.MagicMock()
            fake_lock.__enter__.return_value = fake_lock
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "EventLog", return_value=log.append), \
                    mock.patch.object(w, "FileLock", return_value=fake_lock), \
                    mock.patch.object(w.Watchdog, "discover_qemu_pids",
                                      return_value=[]), \
                    mock.patch.object(w, "spawn_qemu") as spawn, \
                    mock.patch.object(w, "record_current_boot") as record, \
                    mock.patch.object(w.time, "sleep"), \
                    mock.patch("sys.stdout") as stdout:
                proc = FakeProc(pid=321)
                proc.poll = mock.Mock(return_value=None)
                spawn.return_value = w.LaunchResult(
                    pid=321, proc=proc,
                    serial_log=os.path.join(temp, "serial.log"),
                    qemu_log=os.path.join(temp, "qemu.log"),
                    argv=("qemu",), started_at=1.0)
                code = w.run_launch_vm_only(config)
            self.assertEqual(code, w.EXIT_OK)
            record.assert_called_once()
            spawn.assert_called_once()
            fake_lock.acquire.assert_called_once()
            fake_lock.release.assert_called_once()
            out = "".join(call.args[0] for call in stdout.write.call_args_list)
            self.assertIn("pid=321", out)
            self.assertIn("serial_log=", out)
            self.assertIn("qemu_log=", out)

        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            fake_lock = mock.MagicMock()
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "EventLog", return_value=lambda _m: None), \
                    mock.patch.object(w, "FileLock", return_value=fake_lock), \
                    mock.patch.object(w.Watchdog, "discover_qemu_pids",
                                      return_value=[]), \
                    mock.patch.object(w, "spawn_qemu") as spawn, \
                    mock.patch.object(w.time, "sleep"):
                proc = FakeProc(pid=321, rc=1)
                spawn.return_value = w.LaunchResult(
                    pid=321, proc=proc,
                    serial_log=os.path.join(temp, "serial.log"),
                    qemu_log=os.path.join(temp, "qemu.log"),
                    argv=("qemu",), started_at=1.0)
                with mock.patch("sys.stderr"):
                    code = w.run_launch_vm_only(config)
            self.assertEqual(code, w.EXIT_FATAL)

    def test_launch_vm_only_rejects_existing_qemu(self):
        config = _example_config()
        fake_lock = mock.MagicMock()
        with mock.patch.object(w, "validate_environment"), \
                mock.patch.object(w, "EventLog", return_value=lambda _m: None), \
                mock.patch.object(w, "FileLock", return_value=fake_lock), \
                mock.patch.object(w.Watchdog, "discover_qemu_pids",
                                  return_value=[123]):
            with self.assertRaises(w.WatchdogError):
                w.run_launch_vm_only(config)
        fake_lock.release.assert_called_once()

    def test_run_cli_dispatches_launch_only_and_watch(self):
        config = _example_config()
        calls = []

        def loader(path):
            calls.append(("load", path))
            return config

        def no_builder(_config):
            raise AssertionError("recovery builder must not run in launch-only")

        with mock.patch.object(
                w, "run_launch_vm_only",
                side_effect=lambda cfg: (calls.append(("launch", cfg)) or
                                         w.EXIT_OK)):
            code = w.run_cli(
                ["--config", "vm.json", "--launch-vm-only"],
                description="test watchdog",
                load_config_fn=loader,
                recovery_builder=no_builder,
            )
        self.assertEqual(code, w.EXIT_OK)
        self.assertEqual(calls, [("load", "vm.json"), ("launch", config)])

        invocation = w.RecoveryInvocation("/tmp/guest.sh", ("a", "b"))
        calls.clear()
        with mock.patch.object(w, "run_watchdog",
                               return_value=w.EXIT_OK) as runner:
            code = w.run_cli(
                ["--config", "vm.json"],
                description="test watchdog",
                load_config_fn=loader,
                recovery_builder=lambda cfg: invocation,
            )
        self.assertEqual(code, w.EXIT_OK)
        runner.assert_called_once_with(config, invocation)

    def test_run_cli_maps_config_and_runtime_errors(self):
        def bad_loader(_path):
            raise w.ConfigError("bad config")

        with mock.patch("sys.stderr"):
            self.assertEqual(
                w.run_cli(["--config", "x"], description="test",
                          load_config_fn=bad_loader,
                          recovery_builder=lambda _c: None),
                w.EXIT_CONFIG)

        config = _example_config()

        def failing_builder(_config):
            raise w.FatalIsolationError("multiple qemu")

        with mock.patch("sys.stderr"):
            self.assertEqual(
                w.run_cli(["--config", "x"], description="test",
                          load_config_fn=lambda _p: config,
                          recovery_builder=failing_builder),
                w.EXIT_FATAL)

        with mock.patch.object(w, "run_watchdog",
                               side_effect=w.RecoveryExhausted("out")), \
                mock.patch("sys.stderr"):
            self.assertEqual(
                w.run_cli(["--config", "x"], description="test",
                          load_config_fn=lambda _p: config,
                          recovery_builder=lambda _c: w.RecoveryInvocation(
                              "/tmp/x", ())),
                w.EXIT_RECOVERY)

        with mock.patch.object(w, "run_launch_vm_only",
                               side_effect=KeyboardInterrupt()), \
                mock.patch("sys.stderr"):
            self.assertEqual(
                w.run_cli(["--config", "x", "--launch-vm-only"],
                          description="test",
                          load_config_fn=lambda _p: config,
                          recovery_builder=lambda _c: None),
                w.EXIT_FATAL)

    def test_run_watchdog_logs_startup_and_fatal_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            missing = os.path.join(temp, "missing.sh")
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "FileLock") as lock_cls:
                with self.assertRaises(w.ConfigError):
                    w.run_watchdog(config,
                                   w.RecoveryInvocation(missing, ()))
            lock_cls.assert_not_called()
            log_path = os.path.join(config.host_log_dir, "watchdog.log")
            with open(log_path, "r", encoding="utf-8") as handle:
                self.assertIn("startup recovery validation failed",
                              handle.read())

        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            script = os.path.join(temp, "recover.sh")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/bash\nexit 0\n")
            fake_lock = mock.MagicMock()
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "FileLock",
                                      return_value=fake_lock), \
                    mock.patch.object(
                        w.Watchdog, "attach_existing",
                        side_effect=w.FatalIsolationError("multiple qemu")):
                with self.assertRaises(w.FatalIsolationError):
                    w.run_watchdog(config, w.RecoveryInvocation(script, ()))
            fake_lock.acquire.assert_called_once()
            fake_lock.release.assert_called_once()
            log_path = os.path.join(config.host_log_dir, "watchdog.log")
            with open(log_path, "r", encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn(
                "fatal exit: FatalIsolationError: multiple qemu", text)

    def test_run_watchdog_logs_startup_lock_error(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            script = os.path.join(temp, "recover.sh")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/bash\nexit 0\n")
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "FileLock") as lock_cls:
                lock_cls.return_value.acquire.side_effect = OSError("disk full")
                with self.assertRaises(OSError):
                    w.run_watchdog(config, w.RecoveryInvocation(script, ()))
            log_path = os.path.join(config.host_log_dir, "watchdog.log")
            with open(log_path, "r", encoding="utf-8") as handle:
                self.assertIn("startup lock failed: disk full", handle.read())

    def test_launch_only_logs_startup_lock_error(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "FileLock") as lock_cls:
                lock_cls.return_value.acquire.side_effect = OSError("disk full")
                with self.assertRaises(OSError):
                    w.run_launch_vm_only(config)
                lock_cls.return_value.release.assert_not_called()
            log_path = os.path.join(config.host_log_dir, "watchdog.log")
            with open(log_path, "r", encoding="utf-8") as handle:
                self.assertIn("startup lock failed: disk full", handle.read())

    def test_launch_only_interrupt_records_running_vm(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _config_with_temp_paths(_example_config(), temp)
            fake_lock = mock.MagicMock()
            with mock.patch.object(w, "validate_environment"), \
                    mock.patch.object(w, "EventLog",
                                      return_value=lambda _m: None), \
                    mock.patch.object(w, "FileLock", return_value=fake_lock), \
                    mock.patch.object(w.Watchdog, "discover_qemu_pids",
                                      return_value=[]), \
                    mock.patch.object(w, "spawn_qemu") as spawn, \
                    mock.patch.object(w, "record_current_boot") as record, \
                    mock.patch.object(w.time, "sleep",
                                      side_effect=KeyboardInterrupt()):
                proc = FakeProc(pid=321)
                proc.poll = mock.Mock(return_value=None)
                spawn.return_value = w.LaunchResult(
                    pid=321, proc=proc,
                    serial_log=os.path.join(temp, "serial.log"),
                    qemu_log=os.path.join(temp, "qemu.log"),
                    argv=("qemu",), started_at=1.0)
                with self.assertRaises(KeyboardInterrupt):
                    w.run_launch_vm_only(config)
            record.assert_called_once()
            fake_lock.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
