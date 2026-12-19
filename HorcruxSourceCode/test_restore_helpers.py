import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows test hosts
    fcntl = None


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESTORE_DIR = os.path.join(REPO_ROOT, "HorcruxSourceCode", "restore")
START_NFS = os.path.join(RESTORE_DIR, "start_nfs_server.sh")
INIT_GLUSTER = os.path.join(RESTORE_DIR, "init_glusterfs_volume.sh")
GUEST_RECOVER = os.path.join(REPO_ROOT, "scripts",
                             "horcrux_vm_guest_recover.sh")
BASH = shutil.which("bash")
REAL_CAT = shutil.which("cat") or "/bin/cat"

POSIX_BASH = BASH is not None and os.name == "posix"


class ShellTestBase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = self._temp.name
        self.bin = os.path.join(self.root, "bin")
        self.state = os.path.join(self.root, "state")
        os.makedirs(self.bin, exist_ok=True)
        os.makedirs(self.state, exist_ok=True)

    def write_exec(self, name, content):
        path = os.path.join(self.bin, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP |
                 stat.S_IXOTH)
        return path

    def run_script(self, script, args=(), env_extra=None):
        env = os.environ.copy()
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
            timeout=30,
        )

    def read_state(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()


@unittest.skipUnless(POSIX_BASH, "requires POSIX bash")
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
  echo "$EXPORT_ROOT *(async,rw,fsid=0,no_root_squash)"
fi
exit 0
""")
        self.write_exec("ss", """#!/bin/sh
if [ -f "$STATE/no_port" ]; then
  echo "LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*"
else
  echo "LISTEN 0 4096 0.0.0.0:2049 0.0.0.0:*"
fi
""")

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

    def test_already_running_is_idempotent(self):
        for name in ("statd", "nfs_active"):
            open(os.path.join(self.state, name), "w").close()
        with open(os.path.join(self.state, "threads"), "w",
                  encoding="utf-8") as handle:
            handle.write("8\n")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("start nfs-common", calls)
        self.assertNotIn("start nfs-kernel-server", calls)
        self.assertNotIn("rpc.nfsd", calls)
        self.assertNotIn("restart", calls)
        self.assertIn("exportfs -ra", calls)

    def test_fails_without_port_2049(self):
        for name in ("statd", "nfs_active", "no_port"):
            open(os.path.join(self.state, name), "w").close()
        with open(os.path.join(self.state, "threads"), "w",
                  encoding="utf-8") as handle:
            handle.write("8\n")
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("2049", result.stderr)

    def test_requires_root(self):
        open(os.path.join(self.state, "nonroot"), "w").close()
        result = self.run_script(START_NFS, env_extra={
            "EXPORT_ROOT": self.export_dir})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run as root", result.stderr)


@unittest.skipUnless(POSIX_BASH, "requires POSIX bash")
class InitGlusterVolumeScriptTests(ShellTestBase):
    def setUp(self):
        super().setUp()
        self.brick_root = os.path.join(self.root, "bricks")
        self.write_exec("id", "#!/bin/sh\n"
                               "if [ -f \"$STATE/nonroot\" ]; then echo 1000; "
                               "else echo 0; fi\n")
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
    bricks=3
    if [ -f "$STATE/two_bricks" ]; then bricks=2; fi
    echo "Volume Name: horcrux-test-volume"
    echo "Type: $type"
    echo "Number of Bricks: 1 x $bricks = $bricks"
    if [ -f "$STATE/started" ]; then
      echo "Status: Started"
    else
      echo "Status: Stopped"
    fi
    i=1
    while [ "$i" -le "$bricks" ]; do
      echo "Brick$i: 10.0.0.5:$BRICK_ROOT/gfs$i"
      i=$((i + 1))
    done
    exit 0
    ;;
  "volume status")
    echo "Status of volume: horcrux-test-volume"
    echo "Brick 10.0.0.5:$BRICK_ROOT/gfs1 49152 0 Y 100"
    echo "Brick 10.0.0.5:$BRICK_ROOT/gfs2 49152 0 Y 101"
    echo "Brick 10.0.0.5:$BRICK_ROOT/gfs3 49152 0 Y 102"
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

    def test_existing_started_volume_is_not_recreated(self):
        for name in ("glusterd", "volume", "started"):
            open(os.path.join(self.state, name), "w").close()
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertNotIn("volume start", calls)
        self.assertIn("gluster volume info horcrux-test-volume", calls)
        self.assertIn("gluster volume status horcrux-test-volume", calls)

    def test_existing_stopped_volume_is_started_only(self):
        for name in ("glusterd", "volume"):
            open(os.path.join(self.state, name), "w").close()
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertIn("gluster volume start horcrux-test-volume", calls)
        self.assertIn("GlusterFS volume ready", result.stderr)

    def test_wrong_type_fails_without_modifying_volume(self):
        for name in ("glusterd", "volume", "started", "bad_type"):
            open(os.path.join(self.state, name), "w").close()
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Replicate", result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertNotIn("volume start", calls)

    def test_wrong_brick_count_fails(self):
        for name in ("glusterd", "volume", "started", "two_bricks"):
            open(os.path.join(self.state, name), "w").close()
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected 3", result.stderr)
        calls = self.read_state("calls.log")
        self.assertNotIn("volume create", calls)
        self.assertNotIn("volume start", calls)

    def test_requires_root(self):
        open(os.path.join(self.state, "nonroot"), "w").close()
        result = self.run_script(INIT_GLUSTER, env_extra=self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run as root", result.stderr)


@unittest.skipUnless(POSIX_BASH and fcntl is not None and
                     shutil.which("flock") is not None,
                     "requires POSIX bash and flock")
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
        self.fuzzer_config = os.path.join(self.root, "fuzzer.json")
        self._write_repo_files()
        real_sleep = shutil.which("sleep") or "/bin/sleep"
        self.write_exec("sleep", """#!/bin/sh
if [ -n "${FAKE_SLEEP_SEC:-}" ]; then
  %s "$FAKE_SLEEP_SEC"
fi
exit 0
""" % real_sleep)
        self._running_pids = []

    def tearDown(self):
        for pid in self._running_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if self._running_pids:
            time.sleep(0.1)
        super().tearDown()

    def _write_repo_files(self):
        with open(os.path.join(self.restore_dir, "start_nfs_server.sh"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""#!/bin/sh
echo "start_nfs_server $*" >> "$STATE/start_nfs.log"
echo "export_root=$EXPORT_ROOT" >> "$STATE/start_nfs.log"
if [ -f "$STATE/fail_start_nfs" ]; then
  echo "simulated start failure" >&2
  exit 1
fi
exit 0
""")
        with open(os.path.join(self.restore_dir, "restore_nfs.sh"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""#!/bin/sh
echo "restore $*" >> "$STATE/restore.log"
if [ -f "$STATE/fail_restore" ]; then
  echo "simulated restore failure" >&2
  exit 1
fi
exit 0
""")
        with open(os.path.join(self.restore_dir, "setup_nfs.py"), "w",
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
        with open(os.path.join(self.repo, "run_nfs_campaign.py"), "w",
                  encoding="utf-8", newline="\n") as handle:
            handle.write("""import json
import os
import sys
import time
with open(os.path.join(os.environ["STATE"], "runner_args.log"), "a",
          encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
print("fake runner started", flush=True)
if os.path.exists(os.path.join(os.environ["STATE"], "fail_runner")):
    print("simulated runner failure", flush=True)
    sys.exit(2)
time.sleep(60)
""")

    def _args(self):
        return [
            self.run_dir,
            self.feedback_dir,
            self.fuzzer_config,
            self.export_top,
            self.baseline,
            "test_dfs_fuzzer",
            "vers=4.2,timeo=1,retrans=1,soft",
            "10m",
            "72h",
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
        return self.run_script(
            GUEST_RECOVER, args=args if args is not None else self._args(),
            env_extra=env)

    def _remember_pid(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("run_pid="):
                pid = int(line.split("=", 1)[1])
                self._running_pids.append(pid)
                return pid
        return None

    def _wait_state(self, name, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = self.read_state(name)
            if value.strip():
                return value
            time.sleep(0.02)
        return self.read_state(name)

    def test_no_pending_restores_remounts_and_launches_resume(self):
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        pid = self._remember_pid(result.stdout)
        self.assertIsNotNone(pid)

        start_log = self.read_state("start_nfs.log")
        self.assertIn("export_root=%s" % os.path.dirname(self.export_top),
                      start_log)
        self.assertIn("restore", self.read_state("restore.log"))

        setup = json.loads(self.read_state("setup_args.log").strip())
        self.assertIn("--remount", setup)
        self.assertIn("--check", setup)
        self.assertIn("--top-name", setup)
        self.assertEqual(setup[setup.index("--top-name") + 1],
                         "test_dfs_fuzzer")
        self.assertIn("--mounts", setup)
        self.assertEqual(setup[setup.index("--mounts") + 1:
                               setup.index("--mounts") + 4],
                         ["/mnt/nfsA", "/mnt/nfsB", "/mnt/nfsC"])
        self.assertIn("--mount-opts", setup)
        self.assertNotIn("--allow-lazy-umount", setup)

        runner = json.loads(self._wait_state("runner_args.log").strip())
        self.assertIn("--run-dir", runner)
        self.assertEqual(runner[runner.index("--run-dir") + 1], self.run_dir)
        self.assertIn("--setup-mount-opts", runner)
        self.assertEqual(runner[runner.index("--setup-mount-opts") + 1],
                         "vers=4.2,timeo=1,retrans=1,soft")
        self.assertIn("--fuzz-checkpoint-interval-sec", runner)
        for forbidden in ("--initial-setup", "--initial-seed-source",
                          "--recovery-seed-source"):
            self.assertNotIn(forbidden, runner)
        resume_log = os.path.join(self.run_dir, "campaign",
                                  "watchdog-resume.log")
        with open(resume_log, "r", encoding="utf-8") as handle:
            self.assertIn("watchdog recovery resume launch", handle.read())

    def test_pending_skips_manual_restore_and_remount(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "recovery_pending.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"reason": "stalled"}, handle)
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=started", result.stdout)
        self._remember_pid(result.stdout)
        self.assertIn("start_nfs_server", self.read_state("start_nfs.log"))
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("setup_args.log"), "")
        self.assertTrue(self._wait_state("runner_args.log").strip())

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

    def test_target_reached_returns_already_complete(self):
        campaign = os.path.join(self.run_dir, "campaign")
        os.makedirs(campaign, exist_ok=True)
        with open(os.path.join(campaign, "campaign_state.json"), "w",
                  encoding="utf-8") as handle:
            json.dump({"target_fuzz_sec": 100, "total_fuzz_sec": 100}, handle)
        result = self._run_recover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=already_complete", result.stdout)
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
        self.assertIn("campaign_state.json", result.stderr)
        self.assertEqual(self.read_state("start_nfs.log"), "")

    def test_start_nfs_failure_aborts_before_restore(self):
        open(os.path.join(self.state, "fail_start_nfs"), "w").close()
        result = self._run_recover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NFS server startup failed", result.stderr)
        self.assertEqual(self.read_state("restore.log"), "")
        self.assertEqual(self.read_state("runner_args.log"), "")

    def test_runner_exit_is_reported_as_failure(self):
        open(os.path.join(self.state, "fail_runner"), "w").close()
        result = self._run_recover(env_extra={"FAKE_SLEEP_SEC": "0.5"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not stay running", result.stderr)
        self.assertIn("simulated runner failure", result.stderr)


if __name__ == "__main__":
    unittest.main()
