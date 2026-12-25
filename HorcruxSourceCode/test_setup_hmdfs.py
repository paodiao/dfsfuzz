from __future__ import annotations

import os
import socket
import struct
import tempfile
import unittest
from unittest import mock

from restore import setup_hmdfs as setup

SAMPLE_CIDS = (
    "74cb462516cfffbafa9415c440ebfe7d60658c7b277dfc72ca03ac7c442791e9;"
    "edd5a2a95088dcc63f877562053c4cd8eda99290f867caf2fd80e269f19815f9;"
    "ab44c6adae414c8a0ec5e045488beff07fb95e7b11a9395d82263c088d44fa4a"
)
CID_LIST = SAMPLE_CIDS.split(";")


def _write_fake_proc(root: str, pid: int, argv: list[str],
                     state: str = "S") -> None:
    base = os.path.join(root, str(pid))
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, "cmdline"), "wb") as handle:
        handle.write(b"\x00".join(part.encode("utf-8") for part in argv) + b"\x00")
    with open(os.path.join(base, "stat"), "w", encoding="utf-8") as handle:
        handle.write("%d (proc) %s 1 1 1 0 -1 0\n" % (pid, state))


def _hex_ip(ip: str) -> str:
    value = struct.unpack("=I", socket.inet_aton(ip))[0]
    return "%08X" % value


class SetupHmdfsParseTests(unittest.TestCase):
    def test_parse_dry_run_defaults(self):
        args = setup.parse_args(["--cids", SAMPLE_CIDS, "--dry-run"])
        self.assertEqual(args.mounts, setup.DEFAULT_MOUNTS)
        self.assertEqual(args.sources, setup.DEFAULT_SOURCES)
        self.assertEqual(args.caches, setup.DEFAULT_CACHES)
        self.assertEqual(args.baselines, setup.DEFAULT_BASELINES)
        self.assertEqual(args.agent_logs, setup.DEFAULT_AGENT_LOGS)
        self.assertEqual(args.agent_bin, setup.DEFAULT_AGENT_BIN)
        self.assertEqual(args.agent_pattern, "hmdfs_agent_local3")
        self.assertEqual(args.cid_list, CID_LIST)
        self.assertEqual(args.init_ip, "127.0.0.1")
        self.assertEqual(args.base_port, 12345)
        self.assertEqual(args.top_name, "merge_view")
        self.assertEqual(args.verify_timeout_sec, 45.0)
        self.assertEqual(args.peer_settle_sec, 3.0)

    def test_parse_rejects_bad_cids_ports_and_non_local3(self):
        bad_cases = [
            ["--cids", "a;b", "--dry-run"],
            ["--cids", "a;a;c", "--dry-run"],
            ["--cids", "a;<FILL_CID1>;c", "--dry-run"],
            ["--cids", "a;b/c;d", "--dry-run"],
            ["--cids", "%s;cid1;cid2" % ("a" * 65), "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--base-port", "65534", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--base-port", "0", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--init-ip", "not-an-ip", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--agent-bin", "/home/hmdfs_agent",
             "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--agent-pattern", "hmdfs_agent",
             "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--agent-pattern",
             "hmdfs_agent_local3 extra", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--top-name", "a/b", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--restore-from-baseline", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--mounts", "/a", "/a", "/c", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--caches",
             "/data/service/el2/100/non_account/cache",
             "/var/cache/hmdfs/101", "/var/cache/hmdfs/102", "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--agent-logs",
             "/home/baseline/hmdfs/100/agent0.log",
             "/var/log/hmdfs/agent1.log", "/var/log/hmdfs/agent2.log",
             "--dry-run"],
            ["--cids", SAMPLE_CIDS, "--agent-logs",
             "/var/cache/hmdfs/100/agent0.log",
             "/var/log/hmdfs/agent1.log", "/var/log/hmdfs/agent2.log",
             "--dry-run"],
        ]
        for argv in bad_cases:
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit):
                    setup.parse_args(argv)


class SetupHmdfsHealthAndProcTests(unittest.TestCase):
    def test_discover_agents_ignores_wrappers_and_zombies(self):
        mounts = setup.DEFAULT_MOUNTS
        with tempfile.TemporaryDirectory() as proc:
            # Campaign wrapper mentioning hmdfs_agent_local3 in args must NOT match.
            _write_fake_proc(proc, 100, [
                "python3", "/home/HorcruxSourceCode/run_hmdfs_campaign.py",
                "--setup-agent-bin", "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "local_idx=0", "mount_point=" + mounts[0],
            ])
            # Zombie agent must NOT match.
            _write_fake_proc(proc, 101, [
                "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "local_idx=0", "mount_point=" + mounts[0],
            ], state="Z")
            # Agent without mount_point= must NOT match.
            _write_fake_proc(proc, 102, [
                "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "node_num=3", "local_idx=0",
            ])
            # Live agents (including single-quoted arg style for idx=2).
            _write_fake_proc(proc, 200, [
                "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "node_num=3", "local_idx=0", "mount_point=" + mounts[0],
            ])
            _write_fake_proc(proc, 201, [
                "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "node_num=3", "local_idx=1", "mount_point=" + mounts[1],
            ])
            _write_fake_proc(proc, 202, [
                "/home/HorcruxSourceCode/hmdfs_agent_local3",
                "node_num=3 local_idx=2 mount_point=" + mounts[2],
            ])
            discovered = setup.discover_agent_pids(
                "hmdfs_agent_local3", mounts, proc_root=proc)
            self.assertEqual(discovered, {0: [200], 1: [201], 2: [202]})
            self.assertEqual(
                setup.all_matching_agent_pids("hmdfs_agent_local3",
                                              proc_root=proc),
                [102, 200, 201, 202])

    def test_listening_tcp_ports_parses_proc_net_tcp(self):
        with tempfile.TemporaryDirectory() as proc_net:
            any_ip = _hex_ip("0.0.0.0")
            loop_ip = _hex_ip("127.0.0.1")
            other_ip = _hex_ip("10.0.0.9")
            lines = [
                "  sl  local_address rem_address   st tx_queue rx_queue\n",
                "   0: %s:%04X 00000000:0000 0A 0:0\n" % (any_ip, 12345),
                "   1: %s:%04X 00000000:0000 0A 0:0\n" % (loop_ip, 12346),
                "   2: %s:%04X 00000000:0000 01 0:0\n" % (any_ip, 12347),
                "   3: %s:%04X 00000000:0000 0A 0:0\n" % (other_ip, 12348),
            ]
            with open(os.path.join(proc_net, "tcp"), "w",
                      encoding="utf-8") as handle:
                handle.writelines(lines)
            ports = setup.listening_tcp_ports(
                proc_net_root=proc_net, init_ip="127.0.0.1")
            self.assertEqual(ports, {12345, 12346})

    def test_health_fast_and_full_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            mounts = [os.path.join(temp, "m0"), os.path.join(temp, "m1"),
                      os.path.join(temp, "m2")]
            for i, mnt in enumerate(mounts):
                os.makedirs(os.path.join(mnt, "merge_view"), exist_ok=True)
                os.makedirs(os.path.join(mnt, "device_view", "local"),
                            exist_ok=True)
                for j, cid in enumerate(CID_LIST):
                    if j != i:
                        os.makedirs(os.path.join(mnt, "device_view", cid),
                                    exist_ok=True)

            def fake_mountinfo(path):
                return {"target": path, "fstype": "hmdfs",
                        "source": "/src", "options": "rw"}

            with mock.patch.object(setup, "mountinfo_exact",
                                   side_effect=fake_mountinfo), \
                    mock.patch.object(setup, "discover_agent_pids",
                                      return_value={0: [10], 1: [11], 2: [12]}), \
                    mock.patch.object(setup, "listening_tcp_ports",
                                      return_value={12345, 12346, 12347}):
                healthy, errors = setup.health(
                    mounts, agent_pattern="hmdfs_agent_local3",
                    cids=CID_LIST, base_port=12345,
                    check_ports=True, check_peers=True)
                self.assertTrue(healthy, errors)

                # Remove one peer CID from node 1's device_view -> full fails, fast passes.
                os.rmdir(os.path.join(mounts[1], "device_view", CID_LIST[2]))
                fast_ok, fast_err = setup.health(
                    mounts, agent_pattern="hmdfs_agent_local3",
                    cids=CID_LIST, base_port=12345,
                    check_ports=False, check_peers=False)
                self.assertTrue(fast_ok, fast_err)
                full_ok, full_err = setup.health(
                    mounts, agent_pattern="hmdfs_agent_local3",
                    cids=CID_LIST, base_port=12345,
                    check_ports=True, check_peers=True)
                self.assertFalse(full_ok)
                self.assertTrue(any(CID_LIST[2] in item for item in full_err))

    def test_health_rejects_non_hmdfs_mount_and_missing_agent(self):
        with mock.patch.object(
                setup, "mountinfo_exact",
                return_value={"target": "/mnt/hmdfs/100/non_account",
                              "fstype": "ext4", "source": "/dev/sda",
                              "options": ""}), \
                mock.patch.object(setup, "discover_agent_pids",
                                  return_value={0: [], 1: [11], 2: [12]}):
            ok, errors = setup.health(
                setup.DEFAULT_MOUNTS, agent_pattern="hmdfs_agent_local3",
                cids=CID_LIST, base_port=12345)
        self.assertFalse(ok)
        self.assertTrue(any("not an HMDFS mount" in e for e in errors))
        self.assertTrue(any("local_idx=0" in e for e in errors))


class SetupHmdfsUmountTests(unittest.TestCase):
    def test_umount_refuses_non_hmdfs_mount(self):
        info = {"target": "/mnt/hmdfs/100/non_account", "fstype": "ext4",
                "source": "/dev/sda", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup._umount("/mnt/hmdfs/100/non_account", 30.0)
        run.assert_not_called()

    def test_lazy_umount_requires_opt_in(self):
        info = {"target": "/mnt/hmdfs/100/non_account", "fstype": "hmdfs",
                "source": "/src", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted", return_value=True), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup._umount("/mnt/hmdfs/100/non_account", 30.0)
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ["umount", "/mnt/hmdfs/100/non_account"],
            ["umount", "-f", "/mnt/hmdfs/100/non_account"],
        ])

    def test_umount_falls_back_to_lazy_when_opted_in(self):
        mounted_seq = [True, True, False]

        def mounted(_path):
            val = mounted_seq[0]
            if len(mounted_seq) > 1:
                mounted_seq.pop(0)
            return val

        info = {"target": "/mnt/hmdfs/100/non_account", "fstype": "hmdfs",
                "source": "/src", "options": ""}
        with mock.patch.object(setup, "mountinfo_exact", return_value=info), \
                mock.patch.object(setup, "is_mounted", side_effect=mounted), \
                mock.patch.object(setup, "run") as run, \
                mock.patch.object(setup, "log") as log:
            setup._umount("/mnt/hmdfs/100/non_account", 30.0, allow_lazy=True)
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ["umount", "/mnt/hmdfs/100/non_account"],
            ["umount", "-f", "/mnt/hmdfs/100/non_account"],
            ["umount", "-l", "/mnt/hmdfs/100/non_account"],
        ])
        self.assertTrue(any("lazy-unmounted" in call.args[0]
                            for call in log.call_args_list))


class SetupHmdfsFlowTests(unittest.TestCase):
    def test_verify_ready_polls_and_settles(self):
        states = [
            (False, ["missing peer CID"]),
            (True, []),
            (True, []),
        ]
        with mock.patch.object(setup, "health", side_effect=states) as health, \
                mock.patch.object(setup.time, "sleep") as sleep, \
                mock.patch.object(setup, "log"):
            setup.verify_ready(
                setup.DEFAULT_MOUNTS,
                agent_pattern="hmdfs_agent_local3",
                cids=CID_LIST,
                base_port=12345,
                timeout=10.0,
                settle_sec=3.0,
            )
        self.assertEqual(health.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 3.0])

    def test_verify_ready_fails_when_unhealthy_after_settle(self):
        states = [(True, []), (False, ["agent died during settle"])]
        with mock.patch.object(setup, "health", side_effect=states), \
                mock.patch.object(setup.time, "sleep"), \
                mock.patch.object(setup, "log"):
            with self.assertRaises(SystemExit):
                setup.verify_ready(
                    setup.DEFAULT_MOUNTS,
                    agent_pattern="hmdfs_agent_local3",
                    cids=CID_LIST,
                    base_port=12345,
                    timeout=5.0,
                    settle_sec=3.0,
                )

    def test_stop_agents_sends_term_then_kill(self):
        pid_seq = [[101], [101], [101], []]
        with mock.patch.object(setup, "all_matching_agent_pids",
                               side_effect=pid_seq), \
                mock.patch.object(setup.os, "kill") as kill_call, \
                mock.patch.object(setup.time, "sleep"), \
                mock.patch.object(setup, "log"):
            setup.stop_agents("hmdfs_agent_local3", exit_timeout=0.0,
                              kill_timeout=5.0)
        self.assertEqual(
            [c.args for c in kill_call.call_args_list],
            [(101, setup.SIGTERM), (101, setup.SIGKILL)],
        )

    def test_remount_cluster_soft_vs_baseline_and_seed(self):
        with tempfile.TemporaryDirectory() as temp:
            mounts = [os.path.join(temp, "mnt", str(i)) for i in range(3)]
            sources = [os.path.join(temp, "src", str(i)) for i in range(3)]
            caches = [os.path.join(temp, "cache", str(i)) for i in range(3)]
            baselines = [os.path.join(temp, "base", str(i)) for i in range(3)]
            logs = [os.path.join(temp, "log", "a%d.log" % i) for i in range(3)]
            seeds = [os.path.join(temp, "seed", str(i)) for i in range(3)]
            for path in sources + baselines + seeds:
                os.makedirs(path, exist_ok=True)
            for i, seed in enumerate(seeds):
                with open(os.path.join(seed, "f%d" % i), "w",
                          encoding="utf-8") as handle:
                    handle.write("x")
            agent_bin = os.path.join(temp, "hmdfs_agent_local3")
            with open(agent_bin, "w", encoding="utf-8") as handle:
                handle.write("bin")

            commands = []

            def fake_run(cmd, **_kwargs):
                commands.append(cmd)
                return mock.Mock(returncode=0)

            # Soft remount: no rsync
            with mock.patch.object(setup.os, "access", return_value=True), \
                    mock.patch.object(setup.os, "chdir"), \
                    mock.patch.object(setup, "stop_agents") as stop_call, \
                    mock.patch.object(setup, "_umount") as umount_call, \
                    mock.patch.object(setup, "run", side_effect=fake_run), \
                    mock.patch.object(setup, "_drop_caches") as drop_call, \
                    mock.patch.object(setup, "_mount_node") as mount_call, \
                    mock.patch.object(setup, "_start_agents") as start_call, \
                    mock.patch.object(setup, "verify_ready") as verify_call, \
                    mock.patch.object(setup, "log"):
                setup.remount_cluster(
                    mounts, sources, caches, baselines, logs,
                    agent_bin, "hmdfs_agent_local3", CID_LIST,
                    restore_from_baseline=False)
            stop_call.assert_called_once()
            self.assertEqual(umount_call.call_count, 3)
            self.assertEqual(mount_call.call_count, 3)
            start_call.assert_called_once()
            verify_call.assert_called_once()
            drop_call.assert_called_once()
            self.assertFalse(any(cmd[0] == "rsync" for cmd in commands))

            # Restore from baseline: 3 rsync calls
            commands.clear()
            with mock.patch.object(setup.os, "access", return_value=True), \
                    mock.patch.object(setup.os, "chdir"), \
                    mock.patch.object(setup, "stop_agents"), \
                    mock.patch.object(setup, "_umount"), \
                    mock.patch.object(setup, "run", side_effect=fake_run), \
                    mock.patch.object(setup, "_drop_caches"), \
                    mock.patch.object(setup, "_mount_node"), \
                    mock.patch.object(setup, "_start_agents"), \
                    mock.patch.object(setup, "verify_ready"), \
                    mock.patch.object(setup, "log"):
                setup.remount_cluster(
                    mounts, sources, caches, baselines, logs,
                    agent_bin, "hmdfs_agent_local3", CID_LIST,
                    restore_from_baseline=True)
            self.assertEqual(
                sum(1 for cmd in commands if cmd[0] == "rsync"), 3)

            # Seed from 3 seed_sources: 6 rsync calls (baseline + source x 3)
            # and merged view count must cover all 3 nodes' files.
            commands.clear()

            def fake_count(path):
                if path.endswith("merge_view"):
                    return (3, 0)
                return (1, 0)

            with mock.patch.object(setup.os, "access", return_value=True), \
                    mock.patch.object(setup.os, "chdir"), \
                    mock.patch.object(setup, "stop_agents"), \
                    mock.patch.object(setup, "_umount"), \
                    mock.patch.object(setup, "run", side_effect=fake_run), \
                    mock.patch.object(setup, "_drop_caches"), \
                    mock.patch.object(setup, "_mount_node"), \
                    mock.patch.object(setup, "_start_agents"), \
                    mock.patch.object(setup, "verify_ready"), \
                    mock.patch.object(setup, "count_tree",
                                      side_effect=fake_count), \
                    mock.patch.object(setup, "log"):
                setup.remount_cluster(
                    mounts, sources, caches, baselines, logs,
                    agent_bin, "hmdfs_agent_local3", CID_LIST,
                    seed_sources=seeds, verify_timeout=0.0)
            self.assertEqual(
                sum(1 for cmd in commands if cmd[0] == "rsync"), 6)

            # Broken merge showing only 1 local file per mount must fail even
            # though all 3 mounts agree on (1, 0).
            with mock.patch.object(setup.os, "access", return_value=True), \
                    mock.patch.object(setup.os, "chdir"), \
                    mock.patch.object(setup, "stop_agents"), \
                    mock.patch.object(setup, "_umount"), \
                    mock.patch.object(setup, "run", side_effect=fake_run), \
                    mock.patch.object(setup, "_drop_caches"), \
                    mock.patch.object(setup, "_mount_node"), \
                    mock.patch.object(setup, "_start_agents"), \
                    mock.patch.object(setup, "verify_ready"), \
                    mock.patch.object(setup, "count_tree",
                                      return_value=(1, 0)), \
                    mock.patch.object(setup, "log"):
                with self.assertRaises(SystemExit):
                    setup.remount_cluster(
                        mounts, sources, caches, baselines, logs,
                        agent_bin, "hmdfs_agent_local3", CID_LIST,
                        seed_sources=seeds, verify_timeout=0.0)

    def test_mount_node_rejects_non_empty_unmounted_dir(self):
        with tempfile.TemporaryDirectory() as temp:
            src = os.path.join(temp, "src")
            mnt = os.path.join(temp, "mnt")
            cache = os.path.join(temp, "cache")
            os.makedirs(src)
            os.makedirs(mnt)
            with open(os.path.join(mnt, "stray"), "w",
                      encoding="utf-8") as handle:
                handle.write("x")
            with mock.patch.object(setup, "is_mounted", return_value=False), \
                    mock.patch.object(setup, "run") as run_call, \
                    mock.patch.object(setup, "log"):
                with self.assertRaises(SystemExit):
                    setup._mount_node(src, mnt, cache, 30.0)
            run_call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
