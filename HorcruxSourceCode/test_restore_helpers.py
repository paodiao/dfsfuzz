import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows test hosts
    fcntl = None


HERE = os.path.dirname(os.path.abspath(__file__))
RESTORE_DIR = os.path.join(HERE, "restore")
START_NFS = os.path.join(RESTORE_DIR, "start_nfs_server.sh")
INIT_GLUSTER = os.path.join(RESTORE_DIR, "init_glusterfs_volume.sh")
GUEST_RECOVER = os.path.join(HERE, "nfs_vm_guest_recover.sh")
HMDFS_GUEST_RECOVER = os.path.join(HERE, "hmdfs_vm_guest_recover.sh")
ORANGEFS_GUEST_RECOVER = os.path.join(HERE, "orangefs_vm_guest_recover.sh")
GLUSTERFS_GUEST_RECOVER = os.path.join(HERE, "glusterfs_vm_guest_recover.sh")
RESTORE_ORANGEFS = os.path.join(RESTORE_DIR, "restore_orangefs.sh")
BASH = shutil.which("bash")
REAL_CAT = shutil.which("cat") or "/bin/cat"
REAL_SLEEP = shutil.which("sleep") or "/bin/sleep"
REAL_FLOCK = shutil.which("flock")
REAL_REALPATH = shutil.which("realpath")

POSIX_BASH = (BASH is not None and os.name == "posix" and
              sys.platform.startswith("linux"))


class ShellTestBase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = self._temp.name
        self.bin = os.path.join(self.root, "bin")
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.bin, exist_ok=True)
        os.makedirs(self.state, exist_ok=True)

    def write_exec(self, name, content, *, target_dir=None):
        directory = target_dir or self.bin
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP |
                 stat.S_IXOTH)
        return path

    def run_script(self, script, args=(), env_extra=None):
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("HORCRUX_") or key.startswith("HMDFS_") or key in (
                "NFSD_THREADS", "EXPORT_ROOT", "VOLUME", "BRICK_ROOT",
                "BRICK_HOST", "FAKE_SLEEP_SEC", "NFS_SERVER",
                "NFS_EXPORT_TOP", "NFS_BASELINE", "TOP_GUARD_MARKER",
            ):
                env.pop(key, None)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["STATE"] = self.state
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [BASH, script] + list(args),
            cwd=self.root,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=40,
        )

    def read_state(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def touch_state(self, name):
        open(os.path.join(self.state, name), "w").close()


@unittest.skipUnless(POSIX_BASH and REAL_REALPATH is not None,
                     "requires Linux POSIX bash and realpath")
class StartNfsServerScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.export_dir = os.path.join(self.root, "export-root")
        os.makedirs(self.export_dir)
        self.write_exec("id", "#!/bin/sh\n"
                               "if [ -f \"$STATE/nonroot\" ]; then echo 1000; "
                               "else echo 0; fi\n")
        self.write_exec("pgrep", "#!/bin/sh\n"
                                 "[ -f \"$STATE/statd\" ] && exit 0\n"
                                 "exit 1\n")
        self.write_exec("systemctl", """#!/bin/sh
echo "systemctl $*" >> "$STATE/calls.log"
case "$*" in
  "is-active --quiet nfs-kernel-server")
    [ -f "$STATE/nfs_active" ] && exit 0
    exit 1
    ;;
  "start nfs-kernel-server")
    touch "$STATE/nfs_active"
    exit 0
    ;;
  "start nfs-common")
    [ -f "$STATE/noop_nfs_common" ] || touch "$STATE/statd"
    exit 0
    ;;
  "start rpc-statd")
    touch "$STATE/statd"
    exit 0
    ;;
  *)
    exit 1
    ;;
esac
""")
        self.write_exec("cat", """#!/bin/sh
if [ "$1" = "/proc/fs/nfsd/threads" ]; then
  %s "$STATE/threads"
  exit $?
fi
exec %s "$@"
""" % (REAL_CAT, REAL_CAT))
        self.write_exec("rpc.nfsd", """#!/bin/sh
echo "rpc.nfsd $*" >> "$STATE/calls.log"
echo "${1:-8}" > "$STATE/threads"
exit 0
""")
        self.write_exec("exportfs", """#!/bin/sh
echo "exportfs $*" >> "$STATE/calls.log"
if [ "$1" = "-v" ]; then
  if [ -f "$STATE/wrong_export" ]; then
    echo "/srv/other-export"
    echo "                *(async,rw,fsid=0,no_root_squash)"
  elif [ -f "$STATE/single_line_export" ]; then
    if [ -f "$STATE/no_fsid" ]; then
      echo "$EXPORT_ROOT *(async,rw,no_root_squash)"
    else
      echo "$EXPORT_ROOT *(async,rw,fsid=0,no_root_squash)"
    fi
  else
    echo "$EXPORT_ROOT"
    if [ -f "$STATE/no_fsid" ]; then
      echo "                *(async,rw,no_root_squash)"
    else
      echo "                *(async,rw,fsid=0,no_root_squash)"
    fi
  fi
fi
exit 0
""")
        self.write_exec("ss", """#!/bin/sh
echo "State Recv-Q Send-Q Local Address:Port Peer Address:Port Process"
if [ -f "$STATE/no_port" ]; then
  echo "LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*"
  exit 0
fi
if [ -f "$STATE/loopback_only" ]; then
  echo "LISTEN 0 4096 127.0.0.1:2049 0.0.0.0:*"
  echo "LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*"
  exit 0
fi
echo "LISTEN 0 4096 0.0.0.0:2049 0.0.0.0:*"
echo "LISTEN 0 4096 0.0.0.0:111 0.0.0.0:*"
echo "LISTEN 0 4096 [::]:2049 [::]:*"
echo "LISTEN 0 4096 [::]:22 [::]:*"
""")

    def _ready_state(self):
        self.touch_state("statd")
        self.touch_state("nfs_active")
        with open(os.path.join(self.state, "threads"), "w",
                  encoding="utf-8") as handle:
            handle.write("8\n")

    def test_starts_inactive_services_and_nfsd_when_zero(self):
        with open(os.path.join(self.state, "threads"), "w",
                  encoding="utf-8") as handle:
            handle.write("0\n")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir, "NFSD_THREADS": "8"})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertIn("systemctl start nfs-common", calls)
        self.assertIn("systemctl start nfs-kernel-server", calls)
        self.assertIn("rpc.nfsd 8", calls)
        self.assertIn("exportfs -ra", calls)
        self.assertIn("exportfs -v", calls)
        self.assertNotIn("restart", calls)
        with open(os.path.join(self.state, "threads"),
                  "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "8")
        self.assertIn("NFS server ready", result.stderr)

    def test_already_running_is_idempotent_and_accepts_trailing_slash(self):
        self._ready_state()
        self.touch_state("single_line_export")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir + "/"})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("start nfs-common", calls)
        self.assertNotIn("start nfs-kernel-server", calls)
        self.assertNotIn("rpc.nfsd", calls)
        self.assertNotIn("restart", calls)
        self.assertIn("exportfs -ra", calls)

    def test_fails_without_wildcard_port_2049(self):
        for name in ("no_port", "loopback_only"):
            with self.subTest(name=name):
                self._ready_state()
                self.touch_state(name)
                result = self.run_script(START_NFS, env_extra={
                    "EXPORT_ROOT": self.export_dir})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("2049", result.stderr)
                os.unlink(os.path.join(self.state, name))

    def test_fails_without_fsid0_export(self):
        self._ready_state()
        self.touch_state("no_fsid")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fsid=0", result.stderr)

    def test_fails_when_export_root_is_not_exported(self):
        self._ready_state()
        self.touch_state("wrong_export")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fsid=0", result.stderr)
        self.assertIn("not visible", result.stderr)

    def test_nfs_common_noop_falls_back_to_rpc_statd(self):
        self._ready_state()
        os.unlink(os.path.join(self.state, "statd"))
        self.touch_state("noop_nfs_common")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertIn("systemctl start nfs-common", calls)
        self.assertIn("systemctl start rpc-statd", calls)

    def test_requires_root(self):
        self.touch_state("nonroot")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run as root", result.stderr)


@unittest.skipUnless(POSIX_BASH, "requires Linux POSIX bash")
class InitGlusterVolumeScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.brick_root = os.path.join(self.root, "bricks")
        self.write_exec("sleep", "#!/bin/sh\nexit 0\n")
        self.write_exec("id", "#!/bin/sh\n"
                               "if [ -f \"$STATE/nonroot\" ]; then echo 1000; "
                               "else echo 0; fi\n")
        self.write_exec("hostname", "#!/bin/sh\n"
                                    "if [ -f \"$STATE/hostname_ips\" ]; then\n"
                                    "  cat \"$STATE/hostname_ips\"\n"
                                    "  exit 0\n"
                                    "fi\n"
                                    "exit 1\n")
        self.write_exec("systemctl", """#!/bin/sh
echo "systemctl $*" >> "$STATE/calls.log"
case "$*" in
  "is-active --quiet glusterd")
    [ -f "$STATE/glusterd" ] && exit 0
    exit 1
    ;;
  "start glusterd")
    touch "$STATE/glusterd"
    exit 0
    ;;
esac
exit 1
""")
        self.write_exec("gluster", """#!/bin/sh
echo "gluster $*" >> "$STATE/calls.log"
xml=0
if [ "$1" = "--xml" ]; then
  xml=1
  shift
fi
host="${BRICK_HOST:-}"
if [ -f "$STATE/brick_host_expected" ]; then
  host="$(cat "$STATE/brick_host_expected")"
fi
root="${BRICK_ROOT:-/root/horcrux-bricks}"
if [ -f "$STATE/wrong_brick_path" ]; then
  root="$root-other"
fi
case "$1 $2" in
  "volume list")
    if [ -f "$STATE/volume" ]; then echo "horcrux-test-volume"; fi
    exit 0
    ;;
  "volume create")
    touch "$STATE/volume"
    exit 0
    ;;
  "volume start")
    touch "$STATE/started"
    exit 0
    ;;
  "volume info")
    type="Replicate"
    if [ -f "$STATE/bad_type" ]; then type="Distributed"; fi
    number="Number of Bricks: 1 x 3 = 3"
    bricks=3
    if [ -f "$STATE/two_bricks" ]; then
      number="Number of Bricks: 1 x 2 = 2"
      bricks=2
    fi
    if [ -f "$STATE/arbiter" ]; then
      number="Number of Bricks: 1 x (2 + 1) = 3"
    fi
    echo "Volume Name: horcrux-test-volume"
    echo "Type: $type"
    echo "$number"
    if [ -f "$STATE/started" ]; then
      if [ -f "$STATE/status_padded" ]; then
        echo "Status: Started   "
      else
        echo "Status: Started"
      fi
    else
      echo "Status: Stopped"
    fi
    i=1
    while [ "$i" -le "$bricks" ]; do
      echo "Brick$i: $host:$root/gfs$i"
      i=$((i + 1))
    done
    exit 0
    ;;
  "volume status")
    if [ "$xml" -eq 1 ]; then
      s1=1
      if [ -f "$STATE/offline_brick1" ]; then s1=0; fi
      opret=0
      if [ -f "$STATE/bad_status_xml" ]; then opret=1; fi
      echo '<?xml version="1.0" encoding="UTF-8"?>'
      echo "<cliOutput><opRet>$opret</opRet><opErrno>0</opErrno><volStatus><volumes><volume>"
      echo '<volName>horcrux-test-volume</volName><nodeCount>3</nodeCount>'
      echo "<node><hostname>$host</hostname><path>$root/gfs1</path><status>$s1</status></node>"
      echo "<node><hostname>$host</hostname><path>$root/gfs2</path><status>1</status></node>"
      echo "<node><hostname>$host</hostname><path>$root/gfs3</path><status>1</status></node>"
      echo '</volume></volumes></volStatus></cliOutput>'
    elif [ -f "$STATE/wrapped_status_text" ]; then
      echo "Status of volume: horcrux-test-volume"
      echo "Brick $host:$root/gfs1"
      echo "               49152 0 Y 100"
      echo "Brick $host:$root/gfs2"
      echo "               49152 0 Y 101"
      echo "Brick $host:$root/gfs3"
      echo "               49152 0 Y 102"
    else
      echo "Status of volume: horcrux-test-volume"
      echo "Brick $host:$root/gfs1 49152 0 Y 100"
      echo "Brick $host:$root/gfs2 49152 0 Y 101"
      echo "Brick $host:$root/gfs3 49152 0 Y 102"
    fi
    exit 0
    ;;
esac
exit 1
""")

    def _env(self, **extra):
        env = {
            "VOLUME": "horcrux-test-volume",
            "BRICK_ROOT": self.brick_root,
            "BRICK_HOST": "10.0.0.5",
        }
        env.update(extra)
        return env

    def test_creates_starts_and_validates_missing_volume(self):
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        for index in (1, 2, 3):
            self.assertTrue(os.path.isdir(
                os.path.join(self.brick_root, "gfs%d" % index)))
        calls = self.read_state("calls.log")
        self.assertIn("systemctl start glusterd", calls)
        self.assertIn(
            "gluster volume create horcrux-test-volume replica 3 "
            "10.0.0.5:%s/gfs1 10.0.0.5:%s/gfs2 10.0.0.5:%s/gfs3 force" %
            (self.brick_root, self.brick_root, self.brick_root), calls)
        self.assertIn("gluster volume start horcrux-test-volume", calls)
        self.assertNotIn("delete", calls)
        self.assertIn("Type: Replicate", result.stdout)
        self.assertIn("Status: Started", result.stdout)
        self.assertIn("GlusterFS volume ready", result.stderr)

    def test_existing_started_volume_is_not_recreated_and_trims_status(self):
        for name in ("glusterd", "volume", "started", "status_padded"):
            self.touch_state(name)
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertNotIn("volume start", calls)
        self.assertIn("gluster volume info horcrux-test-volume", calls)
        self.assertIn("gluster volume status horcrux-test-volume", calls)

    def test_existing_stopped_volume_is_started_only(self):
        for name in ("glusterd", "volume"):
            self.touch_state(name)
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertIn("gluster volume start horcrux-test-volume", calls)
        self.assertIn("GlusterFS volume ready", result.stderr)

    def test_wrong_layouts_and_paths_fail_without_modifying_volume(self):
        for flag in ("bad_type", "two_bricks", "arbiter", "wrong_brick_path"):
            with self.subTest(flag=flag):
                for name in ("glusterd", "volume", "started"):
                    path = os.path.join(self.state, name)
                    if not os.path.exists(path):
                        open(path, "w").close()
                self.touch_state(flag)
                result = self.run_script(INIT_GLUSTER, env_extra=self._env())
                self.assertNotEqual(result.returncode, 0)
                calls = self.read_state("calls.log")
                self.assertNotIn("volume create", calls)
                self.assertNotIn("volume start", calls)
                os.unlink(os.path.join(self.state, flag))

    def test_offline_brick_fails_online_check(self):
        for name in ("glusterd", "volume", "started", "offline_brick1"):
            self.touch_state(name)
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("online bricks", result.stderr)

    def test_bad_xml_status_opret_fails_online_check(self):
        for name in ("glusterd", "volume", "started", "bad_status_xml"):
            self.touch_state(name)
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("online bricks", result.stderr)

    def test_wrapped_text_status_is_ignored_when_xml_is_valid(self):
        for name in ("glusterd", "volume", "started",
                     "wrapped_status_text"):
            self.touch_state(name)
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GlusterFS volume ready", result.stderr)
        self.assertIn("Brick %s:%s/gfs1" % ("10.0.0.5", self.brick_root),
                      result.stdout)

    def test_auto_brick_host_skips_loopback_and_picks_ipv4(self):
        self.touch_state("hostname_ips")
        with open(os.path.join(self.state, "hostname_ips"), "w",
                  encoding="utf-8") as handle:
            handle.write("127.0.0.1 10.1.2.3 fe80::1\n")
        with open(os.path.join(self.state, "brick_host_expected"), "w",
                  encoding="utf-8") as handle:
            handle.write("10.1.2.3")
        result = self.run_script(INIT_GLUSTER, env_extra={
            "VOLUME": "horcrux-test-volume",
            "BRICK_ROOT": self.brick_root,
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("10.1.2.3:", self.read_state("calls.log"))

    def test_rejects_bad_brick_host_root_and_volume(self):
        self.touch_state("glusterd")
        for env_extra, needle in (
            (self._env(BRICK_HOST="127.0.0.1"), "non-loopback"),
            (self._env(BRICK_HOST="::1"), "IPv6"),
            (self._env(BRICK_ROOT="/"), "must not be /"),
            (self._env(VOLUME="-bad"), "must not start"),
        ):
            with self.subTest(env_extra=env_extra):
                result = self.run_script(INIT_GLUSTER, env_extra=env_extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(needle, result.stderr)

    def test_requires_root(self):
        self.touch_state("nonroot")
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run as root", result.stderr)


@unittest.skipUnless(POSIX_BASH and os.path.exists("/proc/self/stat") and
                     REAL_FLOCK is not None and REAL_REALPATH is not None,
                     "requires Linux POSIX bash, /proc, flock and realpath")
class GuestRecoverScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        self.restore_dir = os.path.join(self.repo, "restore")
        os.makedirs(self.restore_dir, exist_ok=True)
        self.run_dir = os.path.join(self.root, "run")
        self.feedback_dir = os.path.join(self.root, "feedback")
        self.export_top = os.path.join(self.root, "export", "test_dfs_fuzzer")
        self.baseline = os.path.join(self.root, "baseline")
        os.makedirs(self.export_top, exist_ok=True)
        os.makedirs(self.baseline, exist_ok=True)
        self.fuzzer_config = os.path.join(self.root, "fuzzer.json")
        self.restore_conf = os.path.join(self.root, "restore.conf")
        self._write_restore_conf(self.restore_conf)
        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf)
        self._write_repo_files()
        self.write_exec("sleep", """#!/bin/sh
if [ -n "${FAKE_SLEEP_SEC:-}" ]; then
  %s "$FAKE_SLEEP_SEC"
fi
exit 0
""" % REAL_SLEEP)
        self.write_exec("flock", """#!/bin/sh
if [ -f "$STATE/fail_flock" ]; then
  case "$*" in
    *campaign.lock*) exit 1 ;;
  esac
fi
if [ -f "$STATE/fail_recovery_flock" ]; then
  case "$*" in
    *" 9") exit 1 ;;
  esac
fi
exec %s "$@"
""" % REAL_FLOCK)
        self._running_pids = []

    def tearDown(self):
        for pid in self._running_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + 2.0
        for pid in self._running_pids:
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.02)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        super().tearDown()

    def _write_restore_conf(self, path, *, server="local",
                            export_top=None, baseline=None,
                            marker="test_dfs_fuzzer", omit=()):
        values = (
            ("NFS_SERVER", server),
            ("NFS_EXPORT_TOP",
             self.export_top if export_top is None else export_top),
            ("NFS_BASELINE",
             self.baseline if baseline is None else baseline),
            ("TOP_GUARD_MARKER", marker),
        )
        content = ""
        for key, value in values:
            if key in omit:
                continue
            content += '%s="%s"\n' % (key, value)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)

    def _write_fuzzer_config(self, path, restore_conf,
                             *, include_restore_cmd=True):
        args = ["--dfs-type", "nfs", "--initial-tree", "generated"]
        if include_restore_cmd:
            args.extend([
                "--restore-cmd",
                "bash %s/restore_nfs.sh" % self.restore_dir,
            ])
        args.extend(["--restore-conf", restore_conf])
        payload = {
            "fuzzer": os.path.join(self.repo, "dfsFuzzer.py"),
            "args": args,
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)

    def _write_repo_files(self):
        with open(os.path.join(self.repo, "config.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import argparse


def parse_duration(value):
    text = str(value).strip().lower()
    if not text:
        return 0
    try:
        if text.endswith("h"):
            return int(float(text[:-1]) * 3600)
        if text.endswith("m"):
            return int(float(text[:-1]) * 60)
        if text.endswith("s"):
            return int(float(text[:-1]))
        return int(float(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "invalid duration: %r" % value) from exc
""")
        with open(os.path.join(self.repo, "run_nfs_campaign.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import json
import os
import sys
import time
import types


def _parse_args(argv):
    if os.path.exists(os.path.join(os.environ["STATE"], "fail_preflight")):
        raise SystemExit(2)
    fuzzer_config = ""
    index = 0
    while index < len(argv):
        if argv[index] == "--fuzzer-config" and index + 1 < len(argv):
            fuzzer_config = argv[index + 1]
            index += 2
            continue
        index += 1
    return types.SimpleNamespace(fuzzer_config=fuzzer_config)


def _load_fuzzer_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    restore_conf = ""
    restore_cmd = ""
    args = payload.get("args", [])
    index = 0
    while index < len(args):
        if args[index] == "--restore-conf" and index + 1 < len(args):
            restore_conf = args[index + 1]
            index += 2
            continue
        if args[index] == "--restore-cmd" and index + 1 < len(args):
            restore_cmd = args[index + 1]
            index += 2
            continue
        index += 1
    if restore_conf and not os.path.isabs(restore_conf):
        restore_conf = os.path.abspath(restore_conf)
    return {"restore_conf": restore_conf, "restore_cmd": restore_cmd}


if __name__ == "__main__":
    with open(os.path.join(os.environ["STATE"], "runner_args.log"), "a",
              encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv[1:]) + "\\n")
    print("fake runner started", flush=True)
    if os.path.exists(os.path.join(os.environ["STATE"], "fail_runner")):
        print("simulated runner failure", flush=True)
        sys.exit(2)
    if os.path.exists(os.path.join(os.environ["STATE"], "exit_zero_runner")):
        print("simulated completed startup", flush=True)
        sys.exit(0)
    time.sleep(60)
""")
        with open(os.path.join(self.repo, "restore", "start_nfs_server.sh"),
                  "w", encoding="utf-8", newline="\n") as handle:
            handle.write("""#!/bin/sh
echo "start_nfs_server $*" >> "$STATE/start_nfs.log"
echo "export_root=$EXPORT_ROOT" >> "$STATE/start_nfs.log"
if [ -f "$STATE/fail_start_nfs" ]; then
  echo "simulated start failure" >&2
  exit 1
fi
exit 0
""")
        with open(os.path.join(self.repo, "restore", "restore_nfs.sh"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""#!/bin/sh
echo "restore conf=${HORCRUX_RESTORE_CONF:-} args=$*" >> "$STATE/restore.log"
if [ -f "$STATE/fail_restore" ]; then
  echo "simulated restore failure" >&2
  exit 1
fi
exit 0
""")
        with open(os.path.join(self.repo, "restore", "setup_nfs.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import json
import os
import sys
with open(os.path.join(os.environ["STATE"], "setup_args.log"), "a",
          encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
if os.path.exists(os.path.join(os.environ["STATE"], "fail_setup")):
    print("simulated setup failure", file=sys.stderr)
    sys.exit(1)
""")

    def _args(self, total_fuzz_sec="72h"):
        return [
            self.run_dir,
            self.feedback_dir,
            self.fuzzer_config,
            self.export_top,
            self.baseline,
            "test_dfs_fuzzer",
            "vers=4.2,timeo=1,retrans=1,soft",
            "10m",
            total_fuzz_sec,
            "720",
            "420",
            "10",
            "/mnt/nfsA",
            "/mnt/nfsB",
            "/mnt/nfsC",
            "127.0.0.2",
            "127.0.0.3",
            "127.0.0.4",
            "nfsA",
            "nfsB",
            "nfsC",
        ]

    def _run_recover(self, args=None, env_extra=None):
        env = {"HORCRUX_VM_REPO_ROOT": self.repo}
        if env_extra:
            env.update(env_extra)
        result = self.run_script(
            GUEST_RECOVER, args=args if args is not None else self._args(),
            env_extra=env)
        # Record any runner PID before assertions so tearDown always cleans up.
        self._remember_pid(result.stdout)
        return result

    def _remember_pid(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("run_pid="):
                pid = int(line.split("=", 1)[1])
                if pid not in self._running_pids:
                    self._running_pids.append(pid)
                return pid
        return None

    def _wait_state(self, name, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = self.read_state(name)
            if value.strip():
                return value
            time.sleep(0.02)
        return self.read_state(name)

    def _write_state(self, payload):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)

    def _write_pending(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "recovery_pending.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"reason": "stalled"}, handle)

    def test_no_pending_restores_remounts_and_launches_resume(self):
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)

        start_log = self.read_state("start_nfs.log")
        self.assertIn("export_root=%s" % os.path.dirname(self.export_top),
                      start_log)
        restore_log = self.read_state("restore.log")
        self.assertIn("restore", restore_log)
        self.assertIn("conf=%s" % self.restore_conf, restore_log)

        setup = json.loads(self.read_state("setup_args.log").strip())
        self.assertIn("--remount", setup)
        self.assertIn("--check", setup)
        self.assertEqual(setup[setup.index("--top-name") + 1],
                         "test_dfs_fuzzer")
        self.assertEqual(setup[setup.index("--mounts") + 1:
                               setup.index("--mounts") + 4],
                         ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"])
        self.assertEqual(setup[setup.index("--mount-opts") + 1],
                         "vers=4.2,timeo=1,retrans=1,soft")
        self.assertEqual(setup[setup.index("--export-top") + 1],
                         self.export_top)
        self.assertEqual(setup[setup.index("--baseline") + 1], self.baseline)
        self.assertNotIn("--allow-lazy-umount", setup)

        runner = json.loads(self._wait_state("runner_args.log").strip())
        self.assertEqual(runner[runner.index("--run-dir") + 1], self.run_dir)
        self.assertEqual(runner[runner.index("--feedback-dir") + 1],
                         self.feedback_dir)
        self.assertEqual(runner[runner.index("--setup-mount-opts") + 1],
                         "vers=4.2,timeo=1,retrans=1,soft")
        self.assertEqual(runner[runner.index("--setup-server-ips") + 1:
                                runner.index("--setup-server-ips") + 4],
                         ["127.0.0.2", "127.0.0.3", "127.0.0.4"])
        self.assertEqual(runner[runner.index("--setup-hostnames") + 1:
                                runner.index("--setup-hostnames") + 4],
                         ["nfsA", "nfsB", "nfsC"])
        self.assertEqual(runner[runner.index("--segment-sec") + 1], "10m")
        self.assertEqual(runner[runner.index("--total-fuzz-sec") + 1], "72h")
        self.assertEqual(runner[runner.index("--hard-mount-age-sec") + 1],
                         "720")
        self.assertEqual(runner[runner.index("--stall-timeout-sec") + 1], "420")
        self.assertEqual(
            runner[runner.index("--fuzz-checkpoint-interval-sec") + 1], "10")
        for forbidden in ("--initial-setup", "--initial-seed-source",
                          "--recovery-seed-source"):
            self.assertNotIn(forbidden, runner)
        with open(os.path.join(self.run_dir, "campaign",
                               "watchdog-resume.log"), "r",
                  encoding="utf-8") as handle:
            self.assertIn("watchdog recovery resume launch", handle.read())

    def test_pending_skips_manual_restore_and_remount(self):
        self._write_pending()
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)
        self.assertIn("start_nfs_server", self.read_state("start_nfs.log"))
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertTrue(self._wait_state("runner_args.log").strip())

    def test_pending_with_target_reached_still_launches_runner(self):
        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 259200})
        self._write_pending()
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)
        self.assertNotIn("status=already_complete", result.stdout)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertTrue(self._wait_state("runner_args.log").strip())

    def test_target_reached_with_no_pending_returns_already_complete(self):
        self._write_state({"target_fuzz_sec": 1, "total_fuzz_sec": 259200})
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_increased_watchdog_target_resumes_runner(self):
        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 259200})
        result = self._run_recover(args=self._args(total_fuzz_sec="96h"))
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)
        self.assertTrue(self._wait_state("runner_args.log").strip())

    def test_decreased_watchdog_target_uses_effective_target(self):
        # Stored target is larger, but the watchdog target passed to the
        # runner (48h) is already reached by total_fuzz_sec.
        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 172800})
        result = self._run_recover(args=self._args(total_fuzz_sec="48h"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_existing_campaign_lock_returns_already_running(self):
        os.makedirs(self.run_dir, exist_ok=True)
        lock_path = os.path.join(self.run_dir, "campaign.lock")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self._run_recover()
        finally:
            handle.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_running", result.stdout)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_campaign_lock_error_is_not_already_running(self):
        os.makedirs(self.run_dir, exist_ok=True)
        open(os.path.join(self.run_dir, "campaign.lock"), "w").close()
        self.touch_state("fail_flock")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("status=already_running", result.stdout)
        self.assertIn("cannot check campaign lock", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")

    def test_recovery_lock_busy_fails_before_mutation(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        lock_path = os.path.join(campaign, "watchdog-recovery.lock")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self._run_recover()
        finally:
            handle.close()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already in progress", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_recovery_lock_non_contention_error_fails(self):
        self.touch_state("fail_recovery_flock")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot acquire recovery lock", result.stderr)
        self.assertNotIn("already in progress", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_invalid_state_json_fails(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            handle.write("{broken")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("campaign", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")

    def test_preflight_failure_aborts_before_start_nfs(self):
        self.touch_state("fail_preflight")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preflight failed", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("restore.log"), "")

    def test_preflight_requires_restore_cmd(self):
        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf,
                                  include_restore_cmd=False)
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preflight failed", result.stderr)
        self.assertIn("--restore-cmd", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")

    def test_preflight_requires_existing_restore_conf(self):
        missing = os.path.join(self.root, "missing-restore.conf")
        self._write_fuzzer_config(self.fuzzer_config, missing)
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preflight failed", result.stderr)
        self.assertIn("restore config not found", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")

    def test_restore_conf_mismatch_aborts_before_start_nfs(self):
        other_export = os.path.join(self.root, "other-export",
                                    "test_dfs_fuzzer")
        os.makedirs(other_export, exist_ok=True)
        for kwargs in (
            {"server": "remote"},
            {"export_top": other_export},
            {"baseline": os.path.join(self.root, "other-baseline")},
            {"marker": "wrong_marker"},
        ):
            with self.subTest(kwargs=kwargs):
                self._write_restore_conf(self.restore_conf, **kwargs)
                result = self._run_recover()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("restore config", result.stderr)
                self.assertEqual(self.read_state("start_nfs.log"), "")
        self._write_restore_conf(self.restore_conf)

    def test_restore_conf_requires_explicit_fields(self):
        for field in ("NFS_SERVER", "NFS_EXPORT_TOP", "NFS_BASELINE",
                      "TOP_GUARD_MARKER"):
            with self.subTest(field=field):
                self._write_restore_conf(self.restore_conf, omit=(field,))
                result = self._run_recover()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("missing required %s" % field, result.stderr)
                self.assertIn("restore config", result.stderr)
                self.assertEqual(self.read_state("start_nfs.log"), "")
                self.assertEqual(self.read_state("restore.log"), "")
        self._write_restore_conf(self.restore_conf)

    def test_restore_conf_does_not_accept_env_substitution(self):
        self._write_restore_conf(self.restore_conf, omit=("NFS_SERVER",))
        result = self._run_recover(env_extra={
            "NFS_SERVER": "local",
            "NFS_EXPORT_TOP": self.export_top,
            "NFS_BASELINE": self.baseline,
            "TOP_GUARD_MARKER": "test_dfs_fuzzer",
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing required NFS_SERVER", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")
        self.assertEqual(self.read_state("restore.log"), "")

    def test_custom_restore_conf_from_fuzzer_config_is_used(self):
        custom = os.path.join(self.root, "custom-restore.conf")
        self._write_restore_conf(custom)
        self._write_fuzzer_config(self.fuzzer_config, custom)
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNotNone(pid)
        self.assertIn("conf=%s" % custom, self.read_state("restore.log"))

    def test_start_nfs_failure_aborts_before_restore(self):
        self.touch_state("fail_start_nfs")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NFS server startup failed", result.stderr)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_restore_failure_stops_before_remount(self):
        self.touch_state("fail_restore")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restore_nfs.sh failed", result.stderr)
        self.assertIn("restore", self.read_state("restore.log"))
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_setup_failure_stops_before_resume(self):
        self.touch_state("fail_setup")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setup_nfs.py remount/check failed", result.stderr)
        self.assertIn("restore", self.read_state("restore.log"))
        self.assertTrue(self.read_state("setup_args.log").strip())
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_runner_exit_is_reported_as_failure(self):
        self.touch_state("fail_runner")
        result = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "1.0"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited during startup", result.stderr)
        self.assertIn("simulated runner failure", result.stderr)

    def test_runner_exit_zero_with_pending_reports_complete(self):
        self._write_pending()
        self.touch_state("exit_zero_runner")
        result = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertTrue(self._wait_state("runner_args.log").strip())

    def test_wrong_argument_count_fails(self):
        result = self._run_recover(args=self._args()[:-1])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected 21 arguments", result.stderr)


@unittest.skipUnless(POSIX_BASH and os.path.exists("/proc/self/stat") and
                     REAL_FLOCK is not None and REAL_REALPATH is not None,
                     "requires Linux POSIX bash, /proc, flock and realpath")
class HmdfsGuestRecoverScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        self.restore_dir = os.path.join(self.repo, "restore")
        os.makedirs(self.restore_dir, exist_ok=True)
        self.run_dir = os.path.join(self.root, "run")
        self.feedback_dir = os.path.join(self.root, "feedback")
        self.mounts = [os.path.join(self.root, "mnt", str(i)) for i in range(3)]
        self.sources = [os.path.join(self.root, "src", str(i)) for i in range(3)]
        self.caches = [os.path.join(self.root, "cache", str(i)) for i in range(3)]
        self.baselines = [os.path.join(self.root, "base", str(i)) for i in range(3)]
        self.agent_logs = [os.path.join(self.root, "logs", "agent%d.log" % i)
                           for i in range(3)]
        for directory in self.sources + self.baselines:
            os.makedirs(directory, exist_ok=True)
        self.agent_bin = self.write_exec(
            "hmdfs_agent_local3", "#!/bin/sh\nexit 0\n", target_dir=self.repo)
        self.agent_pattern = "hmdfs_agent_local3"
        self.cids = "cid0;cid1;cid2"
        self.fuzzer_config = os.path.join(self.root, "hmdfs_fuzzer.json")
        self.restore_conf = os.path.join(self.root, "restore.conf")
        self._write_restore_conf(self.restore_conf)
        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf)
        self._write_repo_files()
        self.write_exec("sleep", """#!/bin/sh
if [ -n "${FAKE_SLEEP_SEC:-}" ]; then
  %s "$FAKE_SLEEP_SEC"
fi
exit 0
""" % REAL_SLEEP)
        self.write_exec("flock", """#!/bin/sh
if [ -f "$STATE/fail_flock" ]; then
  case "$*" in
    *campaign.lock*) exit 1 ;;
  esac
fi
if [ -f "$STATE/fail_recovery_flock" ]; then
  case "$*" in
    *" 9") exit 1 ;;
  esac
fi
exec %s "$@"
""" % REAL_FLOCK)
        self._running_pids = []

    def tearDown(self):
        for pid in self._running_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + 2.0
        for pid in self._running_pids:
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.02)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        super().tearDown()

    def _write_restore_conf(self, path, *, node_num="3", same_ip="1",
                            init_ip="127.0.0.1", base_port="12345",
                            agent_bin=None, agent_pattern=None, cids=None,
                            mounts=None, sources=None, caches=None,
                            baselines=None, agent_logs=None, omit=()):
        scalars = (
            ("HMDFS_NODE_NUM", node_num),
            ("HMDFS_INIT_IP", init_ip),
            ("HMDFS_AGENT_SAME_IP", same_ip),
            ("HMDFS_AGENT_BASE_PORT", base_port),
            ("HMDFS_AGENT_BIN",
             self.agent_bin if agent_bin is None else agent_bin),
            ("HMDFS_AGENT_PATTERN",
             self.agent_pattern if agent_pattern is None else agent_pattern),
            ("HMDFS_CIDS", self.cids if cids is None else cids),
        )
        arrays = (
            ("HMDFS_AGENT_MOUNTS",
             self.mounts if mounts is None else mounts),
            ("HMDFS_SOURCES",
             self.sources if sources is None else sources),
            ("HMDFS_CACHES",
             self.caches if caches is None else caches),
            ("HMDFS_BASELINES",
             self.baselines if baselines is None else baselines),
            ("HMDFS_AGENT_LOGS",
             self.agent_logs if agent_logs is None else agent_logs),
        )
        lines = []
        for key, value in scalars:
            if key in omit:
                continue
            lines.append('%s="%s"' % (key, value))
        for key, values in arrays:
            if key in omit:
                continue
            quoted = " ".join('"%s"' % item for item in values)
            lines.append("%s=(%s)" % (key, quoted))
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")

    def _write_fuzzer_config(self, path, restore_conf,
                             *, include_restore_cmd=True,
                             restore_cmd_override=None):
        args = ["--dfs-type", "hmdfs", "--initial-tree", "generated",
                "--top-marker", "merge_view"]
        if include_restore_cmd:
            cmd = (restore_cmd_override if restore_cmd_override is not None
                   else "bash %s/restore_hmdfs.sh" % self.restore_dir)
            args.extend(["--restore-cmd", cmd])
        args.extend(["--restore-conf", restore_conf])
        payload = {
            "fuzzer": os.path.join(self.repo, "dfsFuzzer.py"),
            "args": args,
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)

    def _write_repo_files(self):
        with open(os.path.join(self.repo, "config.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import argparse


def parse_duration(value):
    text = str(value).strip().lower()
    if not text:
        return 0
    try:
        if text.endswith("h"):
            return int(float(text[:-1]) * 3600)
        if text.endswith("m"):
            return int(float(text[:-1]) * 60)
        if text.endswith("s"):
            return int(float(text[:-1]))
        return int(float(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "invalid duration: %r" % value) from exc
""")
        with open(os.path.join(self.repo, "run_hmdfs_campaign.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import json
import os
import sys
import time
import types


def _parse_args(argv):
    if os.path.exists(os.path.join(os.environ["STATE"], "fail_preflight")):
        raise SystemExit(2)
    fuzzer_config = ""
    index = 0
    while index < len(argv):
        if argv[index] == "--fuzzer-config" and index + 1 < len(argv):
            fuzzer_config = argv[index + 1]
            index += 2
            continue
        index += 1
    return types.SimpleNamespace(fuzzer_config=fuzzer_config)


def _load_fuzzer_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    restore_conf = ""
    restore_cmd = ""
    args = payload.get("args", [])
    index = 0
    while index < len(args):
        if args[index] == "--restore-conf" and index + 1 < len(args):
            restore_conf = args[index + 1]
            index += 2
            continue
        if args[index] == "--restore-cmd" and index + 1 < len(args):
            restore_cmd = args[index + 1]
            index += 2
            continue
        index += 1
    if restore_conf and not os.path.isabs(restore_conf):
        restore_conf = os.path.abspath(restore_conf)
    return {"restore_conf": restore_conf, "restore_cmd": restore_cmd}


if __name__ == "__main__":
    with open(os.path.join(os.environ["STATE"], "runner_args.log"), "a",
              encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv[1:]) + "\\n")
    print("fake hmdfs runner started", flush=True)
    if os.path.exists(os.path.join(os.environ["STATE"], "fail_runner")):
        print("simulated runner failure", flush=True)
        sys.exit(2)
    if os.path.exists(os.path.join(os.environ["STATE"], "exit_zero_runner")):
        print("simulated completed startup", flush=True)
        sys.exit(0)
    time.sleep(60)
""")
        with open(os.path.join(self.repo, "restore", "restore_hmdfs.sh"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""#!/bin/sh
echo "restore conf=${HORCRUX_RESTORE_CONF:-} dfs=${HORCRUX_DFS_TYPE:-} marker=${HORCRUX_TOP_MARKER:-}" >> "$STATE/restore.log"
printf '%s\n' "${HORCRUX_MOUNTS:-}" >> "$STATE/restore_mounts.log"
if [ -f "$STATE/fail_restore" ]; then
  echo "simulated restore failure" >&2
  exit 1
fi
exit 0
""")
        with open(os.path.join(self.repo, "restore", "setup_hmdfs.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import json
import os
import sys
with open(os.path.join(os.environ["STATE"], "setup_args.log"), "a",
          encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
if os.path.exists(os.path.join(os.environ["STATE"], "fail_setup")):
    print("simulated setup failure", file=sys.stderr)
    sys.exit(1)
""")

    def _args(self, total_fuzz_sec="72h"):
        return [
            self.run_dir,
            self.feedback_dir,
            self.fuzzer_config,
            "merge_view",
            self.agent_bin,
            self.agent_pattern,
            self.cids,
            "127.0.0.1",
            "12345",
            "10m",
            total_fuzz_sec,
            "720",
            "480",
            "10",
            *self.mounts,
            *self.sources,
            *self.caches,
            *self.baselines,
            *self.agent_logs,
        ]

    def _run_recover(self, args=None, env_extra=None):
        env = {"HORCRUX_VM_REPO_ROOT": self.repo}
        if env_extra:
            env.update(env_extra)
        result = self.run_script(
            HMDFS_GUEST_RECOVER,
            args=args if args is not None else self._args(),
            env_extra=env)
        self._remember_pid(result.stdout)
        return result

    def _remember_pid(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("run_pid="):
                pid = int(line.split("=", 1)[1])
                if pid not in self._running_pids:
                    self._running_pids.append(pid)
                return pid
        return None

    def _wait_state(self, name, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = self.read_state(name)
            if value.strip():
                return value
            time.sleep(0.02)
        return self.read_state(name)

    def _write_state(self, payload):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)

    def _write_pending(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "recovery_pending.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"reason": "stalled"}, handle)

    def test_no_pending_restores_checks_and_launches_resume(self):
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)

        restore_log = self.read_state("restore.log")
        self.assertIn("conf=%s" % self.restore_conf, restore_log)
        self.assertIn("dfs=hmdfs", restore_log)
        self.assertIn("marker=merge_view", restore_log)
        restore_mounts = self.read_state("restore_mounts.log").strip().splitlines()
        self.assertEqual(restore_mounts, [
            "%s/merge_view" % m for m in self.mounts
        ])

        setup = json.loads(self.read_state("setup_args.log").strip())
        self.assertIn("--check", setup)
        self.assertIn("--wait", setup)
        self.assertIn("--settle", setup)
        self.assertNotIn("--remount", setup)

        runner = json.loads(self._wait_state("runner_args.log").strip())
        self.assertEqual(runner[runner.index("--run-dir") + 1], self.run_dir)
        self.assertEqual(runner[runner.index("--top-marker") + 1], "merge_view")
        self.assertEqual(runner[runner.index("--setup-cids") + 1], self.cids)
        self.assertEqual(runner[runner.index("--setup-base-port") + 1], "12345")
        self.assertEqual(runner[runner.index("--stall-timeout-sec") + 1], "480")
        for forbidden in ("--initial-setup", "--initial-seed-sources",
                          "--recovery-seed-sources"):
            self.assertNotIn(forbidden, runner)

    def test_pending_skips_manual_restore_and_check(self):
        self._write_pending()
        result = self._run_recover()
        pid = self._remember_pid(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertIsNotNone(pid)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertTrue(self._wait_state("runner_args.log").strip())

    def test_pending_with_target_reached_still_launches_runner(self):
        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 259200})
        self._write_pending()
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self.assertNotIn("status=already_complete", result.stdout)

    def test_target_reached_without_pending_returns_already_complete(self):
        self._write_state({"target_fuzz_sec": 1, "total_fuzz_sec": 259200})
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_existing_campaign_lock_returns_already_running(self):
        os.makedirs(self.run_dir, exist_ok=True)
        lock_path = os.path.join(self.run_dir, "campaign.lock")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self._run_recover()
        finally:
            handle.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_running", result.stdout)
        self.assertEqual(self.read_state("restore.log"), "")

    def test_restore_conf_mismatch_and_env_isolation(self):
        other_src = os.path.join(self.root, "other_src")
        os.makedirs(other_src, exist_ok=True)
        for kwargs in (
            {"node_num": "2"},
            {"same_ip": "0"},
            {"init_ip": "127.0.0.2"},
            {"base_port": "12346"},
            {"agent_pattern": "other_local3"},
            {"cids": "x;y;z"},
            {"sources": [other_src, self.sources[1], self.sources[2]]},
            {"omit": ("HMDFS_CIDS",)},
            {"omit": ("HMDFS_SOURCES",)},
        ):
            with self.subTest(kwargs=kwargs):
                self._write_restore_conf(self.restore_conf, **kwargs)
                result = self._run_recover(env_extra={
                    "HMDFS_CIDS": self.cids,
                })
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("restore config", result.stderr)
                self.assertEqual(self.read_state("restore.log"), "")
        self._write_restore_conf(self.restore_conf)

    def test_restore_and_setup_failures_abort_before_runner(self):
        self.touch_state("fail_restore")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restore_hmdfs.sh failed", result.stderr)
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")
        os.unlink(os.path.join(self.state, "fail_restore"))

        self.touch_state("fail_setup")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setup_hmdfs.py readiness check failed", result.stderr)
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_runner_exit_failure_and_zero_complete(self):
        self.touch_state("fail_runner")
        result = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exited during startup", result.stderr)
        os.unlink(os.path.join(self.state, "fail_runner"))

        self._write_pending()
        self.touch_state("exit_zero_runner")
        result = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)

    def test_wrong_argument_count_fails(self):
        result = self._run_recover(args=self._args()[:-1])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected 29 arguments", result.stderr)

    def test_increased_and_decreased_watchdog_target(self):
        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 259200})
        result = self._run_recover(args=self._args(total_fuzz_sec="96h"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)

        self._write_state({"target_fuzz_sec": 259200,
                           "total_fuzz_sec": 172800})
        result = self._run_recover(args=self._args(total_fuzz_sec="48h"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)

    def test_lock_errors_and_recovery_lock_contention(self):
        os.makedirs(self.run_dir, exist_ok=True)
        open(os.path.join(self.run_dir, "campaign.lock"), "w").close()
        self.touch_state("fail_flock")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot check campaign lock", result.stderr)
        os.unlink(os.path.join(self.state, "fail_flock"))

        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        lock_path = os.path.join(campaign, "watchdog-recovery.lock")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self._run_recover()
        finally:
            handle.close()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already in progress", result.stderr)

        self.touch_state("fail_recovery_flock")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot acquire recovery lock", result.stderr)

    def test_invalid_state_preflight_and_restore_cmd_checks(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        state_file = os.path.join(campaign, "campaign_state.json")
        with open(state_file, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.read_state("restore.log"), "")
        os.unlink(state_file)

        self.touch_state("fail_preflight")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preflight failed", result.stderr)
        os.unlink(os.path.join(self.state, "fail_preflight"))

        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf,
                                  include_restore_cmd=False)
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--restore-cmd", result.stderr)

        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf,
            restore_cmd_override="bash /home/HorcruxSourceCode/restore/restore_hmdfs_shared.sh")
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restore_hmdfs.sh", result.stderr)
        self.assertEqual(self.read_state("restore.log"), "")

    def test_custom_restore_conf_and_sparse_array_rejection(self):
        custom = os.path.join(self.root, "custom-restore.conf")
        self._write_restore_conf(custom)
        self._write_fuzzer_config(self.fuzzer_config, custom)
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("conf=%s" % custom, self.read_state("restore.log"))

        # Sparse array of length 3 must fail with clear error, not unbound var.
        with open(custom, "r", encoding="utf-8") as handle:
            text = handle.read()
        sparse = "\n".join(
            line for line in text.splitlines()
            if not line.startswith("HMDFS_SOURCES=")
        ) + '\nHMDFS_SOURCES=([0]="%s" [2]="%s" [5]="%s")\n' % (
            self.sources[0], self.sources[1], self.sources[2])
        with open(custom, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(sparse)
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HMDFS_SOURCES[1] is empty", result.stderr)


@unittest.skipUnless(POSIX_BASH and os.path.exists("/proc/self/stat") and
                     REAL_FLOCK is not None and REAL_REALPATH is not None,
                     "requires Linux POSIX bash, /proc, flock and realpath")
class OrangefsGuestRecoverScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        self.restore_dir = os.path.join(self.repo, "restore")
        os.makedirs(self.restore_dir, exist_ok=True)
        self.run_dir = os.path.join(self.root, "run")
        self.feedback_dir = os.path.join(self.root, "feedback")
        self.mounts = [os.path.join(self.root, "mnt", "ofs%d" % i) for i in range(3)]
        self.fifos = [os.path.join(self.root, "fifos", "f%d" % i) for i in range(3)]
        self.servers = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]
        self.server_root = os.path.join(self.root, "server_root")
        self.baseline = os.path.join(self.root, "baseline")
        os.makedirs(self.baseline, exist_ok=True)
        self.fuzzer_config = os.path.join(self.root, "ofs_fuzzer.json")
        self.restore_conf = os.path.join(self.root, "restore.conf")
        self._write_restore_conf(self.restore_conf)
        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf)
        self._write_repo_files()
        self.write_exec("sleep", "#!/bin/sh\nexit 0\n")
        self._running_pids = []

    def tearDown(self):
        for pid in self._running_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        super().tearDown()

    def _write_restore_conf(self, path, *, baseline=None):
        val = self.baseline if baseline is None else baseline
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write('TOP_GUARD_MARKER="test_dfs_fuzzer"\n')
            handle.write('ORANGEFS_BASELINE="%s"\n' % val)

    def _write_fuzzer_config(self, path, restore_conf, *, restore_cmd=None):
        cmd = (restore_cmd if restore_cmd is not None
               else "bash %s/restore_orangefs.sh" % self.restore_dir)
        payload = {
            "fuzzer": os.path.join(self.repo, "dfsFuzzer.py"),
            "args": [
                "--dfs-type", "orangefs",
                "--initial-tree", "generated",
                "--collect-feedback",
                "--trace-bin", "/bin/true",
                "--restore-cmd", cmd,
                "--restore-conf", restore_conf,
            ],
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)

    def _write_repo_files(self):
        self.write_exec("dfsFuzzer.py", "#!/bin/sh\nexit 0\n", target_dir=self.repo)
        self.write_exec("config.py", """def parse_duration(v):
    s = str(v).strip().lower()
    if s.endswith('h'): return int(float(s[:-1]) * 3600)
    if s.endswith('m'): return int(float(s[:-1]) * 60)
    if s.endswith('s'): return int(float(s[:-1]))
    return int(float(s))
""", target_dir=self.repo)
        self.write_exec("run_orangefs_campaign.py", """#!/usr/bin/env python3
import json, os, sys, time, types
DEFAULT_TRACE_ROOT = 'test_dfs_fuzzer'
ofs_setup = types.SimpleNamespace(DEFAULT_FUSE_BIN='/opt/orangefs/bin/pvfs2fuse')
def _parse_args(argv):
    def val(flag, default=''):
        return argv[argv.index(flag) + 1] if flag in argv else default
    return types.SimpleNamespace(
        fuzzer_config=val('--fuzzer-config'),
        fuse_bin=val('--fuse-bin', '/opt/orangefs/bin/pvfs2fuse'),
    )
def _load_fuzzer_config(path):
    with open(path, 'r', encoding='utf-8') as h:
        d = json.load(h)
    args = d['args']
    def val(k):
        return args[args.index(k) + 1] if k in args else None
    return {
        'restore_cmd': val('--restore-cmd') or '',
        'restore_conf': val('--restore-conf') or '',
        'top_marker': val('--top-marker'),
        'orangefs_fuse_bin': val('--orangefs-fuse-bin'),
        'orangefs_trace_root': val('--orangefs-trace-root'),
    }
if __name__ == '__main__':
    with open(os.path.join(os.environ['STATE'], 'runner.log'), 'a', encoding='utf-8') as h:
        h.write(' '.join(sys.argv[1:]) + '\\n')
    if os.path.exists(os.path.join(os.environ['STATE'], 'fail_runner')):
        print('simulated runner crash', flush=True)
        sys.exit(2)
    if os.path.exists(os.path.join(os.environ['STATE'], 'exit_zero_runner')):
        sys.exit(0)
    time.sleep(30)
""", target_dir=self.repo)
        self.write_exec("setup_orangefs.py", """#!/usr/bin/env python3
import os, sys
with open(os.path.join(os.environ['STATE'], 'setup.log'), 'a', encoding='utf-8') as h:
    h.write(' '.join(sys.argv[1:]) + '\\n')
""", target_dir=self.restore_dir)
        self.write_exec("restore_orangefs.sh", """#!/usr/bin/env bash
printf 'conf=%s dry=%s mounts=%s\\n' "${HORCRUX_RESTORE_CONF:-}" "${HORCRUX_RESTORE_DRY_RUN:-}" "${HORCRUX_MOUNTS:-}" >> "$STATE/restore.log"
""", target_dir=self.restore_dir)

    def _args(self, total_fuzz_sec="72h"):
        return [
            self.run_dir, self.feedback_dir, self.fuzzer_config,
            "test_dfs_fuzzer", "orangefs", "3334", self.server_root,
            "/opt/orangefs/sbin/pvfs2-server", "/opt/orangefs/bin/pvfs2fuse",
            "10m", total_fuzz_sec, "720", "300", "10", "on-ucov-failure",
            *self.mounts, *self.fifos, *self.servers,
        ]

    def _run_recover(self, args=None, env_extra=None):
        env = {"HORCRUX_VM_REPO_ROOT": self.repo}
        if env_extra:
            env.update(env_extra)
        res = self.run_script(
            ORANGEFS_GUEST_RECOVER,
            args=self._args() if args is None else args,
            env_extra=env)
        for line in res.stdout.splitlines():
            if line.startswith("run_pid="):
                pid = int(line.split("=", 1)[1])
                if pid not in self._running_pids:
                    self._running_pids.append(pid)
        return res

    def _write_state(self, payload):
        cdir = os.path.join(self.run_dir, "campaign")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_wrong_arg_count_and_bad_restore_cmd_rejected(self):
        res = self._run_recover(args=self._args()[:-1])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("expected 24 arguments", res.stderr)

        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf,
            restore_cmd="bash /home/HorcruxSourceCode/restore/restore_glusterfs.sh")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("restore_orangefs.sh", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

    def test_restore_conf_env_isolation_and_missing_baseline_rejected(self):
        with open(self.restore_conf, "w", encoding="utf-8", newline="\n") as h:
            h.write('TOP_GUARD_MARKER="test_dfs_fuzzer"\n')
        res = self._run_recover(env_extra={"ORANGEFS_BASELINE": self.baseline})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ORANGEFS_BASELINE", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        self._write_restore_conf(
            self.restore_conf, baseline=os.path.join(self.root, "no-such-dir"))
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.read_state("setup.log"), "")

        # Explicit empty TOP_GUARD_MARKER="" must be rejected before setup.
        with open(self.restore_conf, "w", encoding="utf-8", newline="\n") as h:
            h.write('TOP_GUARD_MARKER=""\n')
            h.write('ORANGEFS_BASELINE="%s"\n' % self.baseline)
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("TOP_GUARD_MARKER", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # ORANGEFS_BASELINE overlapping server_root must be rejected before setup.
        os.makedirs(self.server_root, exist_ok=True)
        nested = os.path.join(self.server_root, "base")
        os.makedirs(nested, exist_ok=True)
        self._write_restore_conf(self.restore_conf, baseline=nested)
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("server_root", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # Omitted --orangefs-fuse-bin with custom --fuse-bin must fail preflight.
        self._write_restore_conf(self.restore_conf)
        custom_args = list(self._args())
        custom_args[8] = "/custom/pvfs2fuse"
        res = self._run_recover(args=custom_args)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("orangefs-fuse-bin", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

    def test_already_complete_and_pending_override(self):
        self._write_state({"total_fuzz_sec": 72 * 3600 + 5, "coverage_epoch": 1})
        res = self._run_recover()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=already_complete", res.stdout)
        self.assertEqual(self.read_state("setup.log"), "")

        # With recovery_pending.json present, bypasses already_complete and
        # hands off directly to run_orangefs_campaign.py without rebootstrap.
        with open(os.path.join(self.run_dir, "campaign", "recovery_pending.json"),
                  "w", encoding="utf-8") as h:
            json.dump({"reason": "bug"}, h)
        res2 = self._run_recover()
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("status=started", res2.stdout)
        self.assertEqual(self.read_state("setup.log"), "")

    def test_fresh_reboot_runs_rebootstrap_reset_ucov_bumps_epoch_and_restore(self):
        self._write_state({"total_fuzz_sec": 120.0, "coverage_epoch": 2})
        res = self._run_recover(env_extra={"HORCRUX_RESTORE_DRY_RUN": "1"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=started", res.stdout)
        setup_log = self.read_state("setup.log")
        self.assertIn("--rebootstrap", setup_log)
        self.assertIn("--reset-ucov", setup_log)
        restore_log = self.read_state("restore.log")
        self.assertIn(self.restore_conf, restore_log)
        self.assertIn("dry=0", restore_log)
        self.assertTrue(os.path.isfile(
            os.path.join(self.run_dir, "campaign", "watchdog-setup.log")))
        with open(os.path.join(self.run_dir, "campaign", "campaign_state.json"),
                  "r", encoding="utf-8") as h:
            st = json.load(h)
        self.assertEqual(st["coverage_epoch"], 3)

    def test_early_runner_crash_tails_resume_log(self):
        with open(os.path.join(self.state, "fail_runner"), "w",
                  encoding="utf-8") as h:
            h.write("1")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("simulated runner crash", res.stderr)


@unittest.skipUnless(POSIX_BASH and os.path.exists("/proc/self/stat") and
                     REAL_FLOCK is not None and REAL_REALPATH is not None,
                     "requires Linux POSIX bash, /proc, flock and realpath")
class GlusterfsGuestRecoverScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.root, "repo")
        self.restore_dir = os.path.join(self.repo, "restore")
        os.makedirs(self.restore_dir, exist_ok=True)
        self.run_dir = os.path.join(self.root, "run")
        self.feedback_dir = os.path.join(self.root, "feedback")
        self.mounts = [os.path.join(self.root, "mnt", "gfs%d" % i) for i in range(3)]
        self.fifos = [os.path.join(self.root, "fifos", "f%d" % i) for i in range(3)]
        self.baseline = os.path.join(self.root, "baseline")
        os.makedirs(self.baseline, exist_ok=True)
        self.fuzzer_config = os.path.join(self.root, "gfs_fuzzer.json")
        self.restore_conf = os.path.join(self.root, "restore.conf")
        self._write_restore_conf(self.restore_conf)
        self._write_fuzzer_config(self.fuzzer_config, self.restore_conf)
        self._write_repo_files()
        self.write_exec("sleep", """#!/bin/sh
if [ -n "${FAKE_SLEEP_SEC:-}" ]; then
  %s "$FAKE_SLEEP_SEC"
fi
exit 0
""" % REAL_SLEEP)
        self.write_exec("flock", """#!/bin/sh
if [ -f "$STATE/fail_flock" ]; then
  case "$*" in
    *campaign.lock*) exit 1 ;;
  esac
fi
if [ -f "$STATE/fail_recovery_flock" ]; then
  case "$*" in
    *" 9") exit 1 ;;
  esac
fi
exec %s "$@"
""" % REAL_FLOCK)
        # Stub findmnt/rsync so minimal Linux hosts without rsync still run.
        self.write_exec("findmnt", "#!/bin/sh\nexit 0\n")
        self.write_exec("rsync", "#!/bin/sh\nexit 0\n")
        self._running_pids = []

    def tearDown(self):
        for pid in self._running_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + 2.0
        for pid in self._running_pids:
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.02)
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        super().tearDown()

    def _write_restore_conf(self, path, *, baseline=None, marker="test_dfs_fuzzer",
                            top_override=None, readonly_baseline=False,
                            extra_stdout=False):
        val = self.baseline if baseline is None else baseline
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            if extra_stdout:
                handle.write('echo "stray stdout from restore.conf"\n')
            if marker is not None:
                handle.write('TOP_GUARD_MARKER="%s"\n' % marker)
            if readonly_baseline:
                handle.write('readonly GLUSTER_BASELINE="%s"\n' % val)
            else:
                handle.write('GLUSTER_BASELINE="%s"\n' % val)
            if top_override is not None:
                handle.write('GLUSTER_TOP_OVERRIDE="%s"\n' % top_override)

    def _write_fuzzer_config(self, path, restore_conf, *, restore_cmd=None,
                             trace_root=None, include_trace_bin=True,
                             top_marker=None):
        cmd = (restore_cmd if restore_cmd is not None
               else "bash %s/restore_glusterfs.sh" % self.restore_dir)
        args = [
            "--dfs-type", "glusterfs",
            "--initial-tree", "generated",
            "--collect-feedback",
            "--restore-cmd", cmd,
        ]
        if include_trace_bin:
            args.extend(["--trace-bin", "/bin/true"])
        if restore_conf is not None:
            args.extend(["--restore-conf", restore_conf])
        if trace_root is not None:
            args.extend(["--glusterfs-trace-root", trace_root])
        if top_marker is not None:
            args.extend(["--top-marker", top_marker])
        payload = {
            "fuzzer": os.path.join(self.repo, "dfsFuzzer.py"),
            "args": args,
        }
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)

    def _write_repo_files(self):
        self.write_exec("dfsFuzzer.py", "#!/bin/sh\nexit 0\n", target_dir=self.repo)
        self.write_exec("config.py", """def parse_duration(v):
    s = str(v).strip().lower()
    if s.endswith('h'): return int(float(s[:-1]) * 3600)
    if s.endswith('m'): return int(float(s[:-1]) * 60)
    if s.endswith('s'): return int(float(s[:-1]))
    return int(float(s))
""", target_dir=self.repo)
        self.write_exec("run_glusterfs_campaign.py", """#!/usr/bin/env python3
import json, os, sys, time, types
def _option_value(args, opt):
    val = None
    i = 0
    while i < len(args):
        if args[i] == opt:
            if i + 1 >= len(args):
                raise RuntimeError('%s needs a value' % opt)
            val = args[i + 1]
            i += 2
            continue
        if args[i].startswith(opt + '='):
            val = args[i].split('=', 1)[1]
        i += 1
    return val
def _parse_args(argv):
    return types.SimpleNamespace(
        fuzzer_config=_option_value(argv, '--fuzzer-config') or '',
    )
def _load_fuzzer_config(path):
    with open(path, 'r', encoding='utf-8') as h:
        d = json.load(h)
    args = d['args']
    return {
        'args': list(args),
        'restore_cmd': _option_value(args, '--restore-cmd') or '',
        'restore_conf': _option_value(args, '--restore-conf') or '',
        'top_marker': _option_value(args, '--top-marker'),
    }
if __name__ == '__main__':
    fd9_open = True
    try:
        os.fstat(9)
    except OSError:
        fd9_open = False
    with open(os.path.join(os.environ['STATE'], 'runner_meta.json'), 'w', encoding='utf-8') as h:
        json.dump({'argv': sys.argv[1:], 'path': os.environ.get('PATH', ''), 'fd9_open': fd9_open}, h)
    with open(os.path.join(os.environ['STATE'], 'runner.log'), 'a', encoding='utf-8') as h:
        h.write(' '.join(sys.argv[1:]) + '\\n')
    if os.path.exists(os.path.join(os.environ['STATE'], 'fail_runner')):
        print('simulated gluster runner crash', flush=True)
        sys.exit(2)
    if os.path.exists(os.path.join(os.environ['STATE'], 'exit_zero_runner')):
        sys.exit(0)
    time.sleep(30)
""", target_dir=self.repo)
        self.write_exec("setup_glusterfs.py", """#!/usr/bin/env python3
import json, os, sys
fd9_open = True
try:
    os.fstat(9)
except OSError:
    fd9_open = False
with open(os.path.join(os.environ['STATE'], 'setup_meta.json'), 'w', encoding='utf-8') as h:
    json.dump({'argv': sys.argv[1:], 'path': os.environ.get('PATH', ''), 'fd9_open': fd9_open}, h)
with open(os.path.join(os.environ['STATE'], 'setup.log'), 'a', encoding='utf-8') as h:
    h.write(' '.join(sys.argv[1:]) + '\\n')
if os.path.exists(os.path.join(os.environ['STATE'], 'fail_setup')):
    print('simulated setup failure detail', file=sys.stderr)
    sys.exit(1)
""", target_dir=self.restore_dir)
        self.write_exec("restore_glusterfs.sh", """#!/usr/bin/env bash
fd9_open=1
if ! { true >&9; } 2>/dev/null; then fd9_open=0; fi
printf 'conf=%s dfs=%s dry=%s fd9=%s mounts=%s\\n' \
  "${HORCRUX_RESTORE_CONF:-}" "${HORCRUX_DFS_TYPE:-}" \
  "${HORCRUX_RESTORE_DRY_RUN:-}" "$fd9_open" "${HORCRUX_MOUNTS:-}" >> "$STATE/restore.log"
if [ -f "$STATE/fail_restore" ]; then
  echo "simulated restore failure" >&2
  exit 1
fi
""", target_dir=self.restore_dir)

    def _args(self, total_fuzz_sec="72h", top_marker="test_dfs_fuzzer"):
        return [
            self.run_dir, self.feedback_dir, self.fuzzer_config,
            top_marker, "127.0.0.1", "horcrux-test-volume",
            "6m", total_fuzz_sec, "510", "5", "on-ucov-failure",
            *self.mounts, *self.fifos,
        ]

    def _run_recover(self, args=None, env_extra=None):
        env = {"HORCRUX_VM_REPO_ROOT": self.repo}
        if env_extra:
            env.update(env_extra)
        res = self.run_script(
            GLUSTERFS_GUEST_RECOVER,
            args=self._args() if args is None else args,
            env_extra=env)
        for line in res.stdout.splitlines():
            if line.startswith("run_pid="):
                pid = int(line.split("=", 1)[1])
                if pid not in self._running_pids:
                    self._running_pids.append(pid)
        return res

    def _wait_state(self, name, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            val = self.read_state(name)
            if val.strip():
                return val
            time.sleep(0.02)
        return self.read_state(name)

    def _write_state(self, payload):
        cdir = os.path.join(self.run_dir, "campaign")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_wrong_arg_count_bad_restore_cmd_top_marker_and_trace_root(self):
        res = self._run_recover(args=self._args()[:-1])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("expected 17 arguments", res.stderr)

        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf,
            restore_cmd="bash /home/HorcruxSourceCode/restore/restore_orangefs.sh")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("restore_glusterfs.sh", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf, top_marker="wrong_marker")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--top-marker", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf, trace_root="other_root")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--glusterfs-trace-root", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # Without --trace-bin, custom top_marker without --glusterfs-trace-root is allowed.
        self._write_restore_conf(self.restore_conf, marker="custom_top")
        self._write_fuzzer_config(
            self.fuzzer_config, self.restore_conf, include_trace_bin=False)
        res = self._run_recover(args=self._args(top_marker="custom_top"))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=started", res.stdout)

    def test_restore_conf_env_isolation_guard_paths_and_overlap(self):
        with open(self.restore_conf, "w", encoding="utf-8", newline="\n") as h:
            h.write('TOP_GUARD_MARKER="test_dfs_fuzzer"\n')
        res = self._run_recover(env_extra={"GLUSTER_BASELINE": self.baseline})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("GLUSTER_BASELINE", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # Explicit empty TOP_GUARD_MARKER="" would disable guard_top -> rejected.
        self._write_restore_conf(self.restore_conf, marker="")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("TOP_GUARD_MARKER", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # Relative or .. GLUSTER_BASELINE rejected before rebootstrap.
        for bad_base in ("relative/dir", os.path.join(self.root, "x", "..", "baseline")):
            self._write_restore_conf(self.restore_conf, baseline=bad_base)
            res = self._run_recover()
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("absolute path without ..", res.stderr)
            self.assertEqual(self.read_state("setup.log"), "")

        # Baseline overlapping mount rejected before rebootstrap.
        overlap_dir = os.path.join(self.mounts[0], "nested_base")
        os.makedirs(overlap_dir, exist_ok=True)
        self._write_restore_conf(self.restore_conf, baseline=overlap_dir)
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("overlaps mount", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        # GLUSTER_TOP_OVERRIDE mismatch or .. rejected.
        self._write_restore_conf(
            self.restore_conf,
            top_override=os.path.join(self.mounts[1], "test_dfs_fuzzer"))
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("GLUSTER_TOP_OVERRIDE", res.stderr)

        # Omitted TOP_GUARD_MARKER + readonly GLUSTER_BASELINE + stray stdout succeeds.
        self._write_restore_conf(
            self.restore_conf, marker=None, readonly_baseline=True,
            extra_stdout=True)
        res = self._run_recover()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=started", res.stdout)

    def test_campaign_and_recovery_locks(self):
        os.makedirs(self.run_dir, exist_ok=True)
        lock_path = os.path.join(self.run_dir, "campaign.lock")
        handle = open(lock_path, "a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = self._run_recover()
        finally:
            handle.close()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=already_running", res.stdout)
        self.assertEqual(self.read_state("setup.log"), "")

        self.touch_state("fail_flock")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("status=already_running", res.stdout)
        os.unlink(os.path.join(self.state, "fail_flock"))

        cdir = os.path.join(self.run_dir, "campaign")
        os.makedirs(cdir, exist_ok=True)
        rlock = os.path.join(cdir, "watchdog-recovery.lock")
        rhandle = open(rlock, "a+", encoding="utf-8")
        fcntl.flock(rhandle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res = self._run_recover()
        finally:
            rhandle.close()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("watchdog-recovery.lock", res.stderr)
        self.assertEqual(self.read_state("setup.log"), "")

        self.touch_state("fail_recovery_flock")
        res = self._run_recover()
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.read_state("setup.log"), "")

    def test_already_complete_pending_override_and_exit_zero_runner(self):
        self._write_state({"total_fuzz_sec": 72 * 3600 + 5, "coverage_epoch": 1})
        res = self._run_recover()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=already_complete", res.stdout)
        self.assertEqual(self.read_state("setup.log"), "")

        with open(os.path.join(self.run_dir, "campaign", "recovery_pending.json"),
                  "w", encoding="utf-8") as h:
            json.dump({"reason": "asan"}, h)
        res2 = self._run_recover()
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("status=started", res2.stdout)
        self.assertEqual(self.read_state("setup.log"), "")

        self.touch_state("exit_zero_runner")
        res3 = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertIn("status=already_complete", res3.stdout)

    def test_fresh_reboot_path_fd9_epoch_restore_and_failure_gates(self):
        self._write_state({"total_fuzz_sec": 120.0, "coverage_epoch": 2})

        # Setup failure must not bump coverage_epoch or run restore, and tails setup log.
        self.touch_state("fail_setup")
        fail_res = self._run_recover()
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertIn("simulated setup failure detail", fail_res.stderr)
        self.assertEqual(self.read_state("restore.log"), "")
        with open(os.path.join(self.run_dir, "campaign", "campaign_state.json"),
                  "r", encoding="utf-8") as h:
            self.assertEqual(json.load(h)["coverage_epoch"], 2)
        os.unlink(os.path.join(self.state, "fail_setup"))

        # Restore failure must not launch runner.
        self.touch_state("fail_restore")
        fail_rest = self._run_recover()
        self.assertNotEqual(fail_rest.returncode, 0)
        self.assertIn("restore_glusterfs.sh failed", fail_rest.stderr)
        self.assertEqual(self.read_state("runner.log"), "")
        os.unlink(os.path.join(self.state, "fail_restore"))

        # Reset epoch to 2 and test clean full recovery with minimal SSH PATH + DRY_RUN=1.
        self._write_state({"total_fuzz_sec": 120.0, "coverage_epoch": 2})
        minimal_path = "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin
        res = self._run_recover(env_extra={
            "PATH": minimal_path,
            "HORCRUX_RESTORE_DRY_RUN": "1",
        })
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("status=started", res.stdout)

        setup_meta = json.loads(self.read_state("setup_meta.json"))
        self.assertFalse(setup_meta["fd9_open"])
        setup_parts = setup_meta["path"].split(":")
        self.assertEqual(setup_parts[0], self.bin)
        self.assertLess(setup_parts.index("/usr/local/sbin"),
                        setup_parts.index("/usr/sbin"))
        self.assertIn("--rebootstrap", setup_meta["argv"])
        self.assertIn("--reset-ucov", setup_meta["argv"])
        self.assertTrue(os.path.isfile(
            os.path.join(self.run_dir, "campaign", "watchdog-setup.log")))

        restore_log = self.read_state("restore.log")
        self.assertIn(self.restore_conf, restore_log)
        self.assertIn("dfs=glusterfs", restore_log)
        self.assertIn("dry=0", restore_log)
        self.assertIn("fd9=0", restore_log)

        runner_meta = json.loads(self._wait_state("runner_meta.json"))
        self.assertFalse(runner_meta["fd9_open"])
        runner_parts = runner_meta["path"].split(":")
        self.assertLess(runner_parts.index("/usr/local/sbin"),
                        runner_parts.index("/usr/sbin"))

        with open(os.path.join(self.run_dir, "campaign", "campaign_state.json"),
                  "r", encoding="utf-8") as h:
            self.assertEqual(json.load(h)["coverage_epoch"], 3)

    def test_early_runner_crash_tails_resume_log_and_ssh_stdin_works(self):
        self.touch_state("fail_runner")
        res = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("simulated gluster runner crash", res.stderr)
        os.unlink(os.path.join(self.state, "fail_runner"))

        # Verify streaming over stdin (`bash -s -- <args> < script`) works identically.
        env = os.environ.copy()
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["STATE"] = self.state
        env["HORCRUX_VM_REPO_ROOT"] = self.repo
        with open(GLUSTERFS_GUEST_RECOVER, "r", encoding="utf-8") as handle:
            script_text = handle.read()
        proc = subprocess.run(
            [BASH, "-s", "--", *self._args()],
            input=script_text, text=True, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        for line in proc.stdout.splitlines():
            if line.startswith("run_pid="):
                self._running_pids.append(int(line.split("=", 1)[1]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("status=started", proc.stdout)


@unittest.skipUnless(POSIX_BASH and REAL_REALPATH,
                     "requires Linux bash and realpath")
class OrangefsRestoreScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.baseline = os.path.join(self.root, "baseline")
        self.mount_a = os.path.join(self.root, "mntA")
        self.mount_b = os.path.join(self.root, "mntB")
        self.top_a = os.path.join(self.mount_a, "test_dfs_fuzzer")
        self.top_b = os.path.join(self.mount_b, "test_dfs_fuzzer")
        for d in (self.baseline, self.top_a, self.top_b):
            os.makedirs(d, exist_ok=True)
        self.conf = os.path.join(self.root, "restore.conf")
        with open(self.conf, "w", encoding="utf-8", newline="\n") as h:
            h.write('TOP_GUARD_MARKER="test_dfs_fuzzer"\n')
            h.write('ORANGEFS_BASELINE="%s"\n' % self.baseline)
        self.write_exec("id", "#!/bin/sh\necho 0\n")
        self.write_exec("rsync", """#!/bin/sh
echo "rsync $*" >> "$STATE/rsync.log"
exit 0
""")
        self.write_exec("sync", "#!/bin/sh\nexit 0\n")

    def _write_findmnt(self, fstype, source):
        self.write_exec("findmnt", """#!/bin/sh
for a in "$@"; do
  if [ "$a" = "FSTYPE" ]; then echo "%s"; exit 0; fi
  if [ "$a" = "SOURCE" ]; then echo "%s"; exit 0; fi
done
exit 1
""" % (fstype, source))

    def test_rejects_non_pvfs2fuse_and_malformed_source(self):
        self._write_findmnt("ext4", "/dev/sda1")
        res = self.run_script(
            RESTORE_ORANGEFS,
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s" % (self.top_a, self.top_b),
            })
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not on an active pvfs2fuse mount", res.stderr)

        self._write_findmnt("fuse", "pvfs2fuse#no-slash-fsname")
        res2 = self.run_script(
            RESTORE_ORANGEFS,
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s" % (self.top_a, self.top_b),
            })
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("cannot determine OrangeFS filesystem name", res2.stderr)

    def test_succeeds_on_valid_pvfs2fuse_mount_client_and_storage_modes(self):
        self._write_findmnt("fuse", "pvfs2fuse#tcp://127.0.0.2:3334/orangefs")
        leftover = os.path.join(self.top_a, "old.txt")
        with open(leftover, "w", encoding="utf-8") as h:
            h.write("stale")
        # Legacy client mode still deletes TOP and runs rsync.
        res_client = self.run_script(
            RESTORE_ORANGEFS,
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s" % (self.top_a, self.top_b),
                "ORANGEFS_RESTORE_MODE": "client",
            })
        self.assertEqual(res_client.returncode, 0, res_client.stderr)
        self.assertFalse(os.path.exists(leftover))
        self.assertIn("--numeric-ids", self.read_state("rsync.log"))

        # Default storage mode delegates cleanly to setup_orangefs.py --restore-storage,
        # forwards --mounts for 3 mounts, and inherits HORCRUX_ORANGEFS_SERVER_ROOT.
        mount_c = os.path.join(self.root, "mntC")
        top_c = os.path.join(mount_c, "test_dfs_fuzzer")
        fake_setup = os.path.join(self.root, "fake_setup_orangefs.py")
        with open(fake_setup, "w", encoding="utf-8", newline="\n") as h:
            h.write("import os, sys\n"
                    "open(os.path.join(os.environ['STATE'], 'setup.log'), 'w')"
                    ".write(' '.join(sys.argv[1:]) + '\\n')\n")
        custom_srv = os.path.join(self.root, "custom_srv")
        res_storage = self.run_script(
            RESTORE_ORANGEFS,
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s\n%s" % (self.top_a, self.top_b, top_c),
                "ORANGEFS_SETUP_SCRIPT": fake_setup,
                "HORCRUX_ORANGEFS_SERVER_ROOT": custom_srv,
            })
        self.assertEqual(res_storage.returncode, 0, res_storage.stderr)
        setup_args = self.read_state("setup.log")
        self.assertIn("--restore-storage", setup_args)
        self.assertIn("--server-root %s" % custom_srv, setup_args)
        self.assertIn("--baseline %s" % self.baseline, setup_args)
        self.assertIn("--top-name test_dfs_fuzzer", setup_args)
        self.assertIn("--mounts %s %s %s" % (self.mount_a, self.mount_b, mount_c), setup_args)

        # Unmounted / dead FUSE mount in storage mode still recovers and passes --dry-run.
        self.write_exec("findmnt", "#!/bin/sh\nexit 1\n")
        unmounted_top = os.path.join(self.root, "missingA", "test_dfs_fuzzer")
        res_dry = self.run_script(
            RESTORE_ORANGEFS,
            args=["--dry-run"],
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s\n%s" % (unmounted_top, self.top_b, top_c),
                "ORANGEFS_SETUP_SCRIPT": fake_setup,
                "HORCRUX_ORANGEFS_SERVER_ROOT": custom_srv,
            })
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
        self.assertIn("--dry-run", self.read_state("setup.log"))

        # Invalid mode is rejected.
        res_bad = self.run_script(
            RESTORE_ORANGEFS,
            env_extra={
                "HORCRUX_DFS_TYPE": "orangefs",
                "HORCRUX_RESTORE_CONF": self.conf,
                "HORCRUX_MOUNTS": "%s\n%s" % (self.top_a, self.top_b),
                "ORANGEFS_RESTORE_MODE": "bogus",
            })
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("invalid ORANGEFS_RESTORE_MODE", res_bad.stderr)


if __name__ == "__main__":
    unittest.main()
