# -*- coding: utf-8 -*-
"""Unit tests for persistent fuzzing-guidance state."""
import json
import os
import random
import tempfile
import unittest
from types import SimpleNamespace

from commands_map import CommandMap
from guidance_state import (GuidanceError, GUIDANCE_VERSION, apply_sparse_weights,
                            command_fingerprint, guidance_exists, guidance_path,
                            load_guidance, random_state_from_json,
                            random_state_to_json, reconstruct_guidance,
                            save_guidance, sparse_weight_count,
                            sparse_weights)
from run_utils import write_json


def config_for(run_dir):
    return SimpleNamespace(
        dfs_type="glusterfs",
        mounts=["/mnt/gfsA/test", "/mnt/gfsB/test", "/mnt/gfsC/test"],
        seed=1,
        resume_feedback=True,
        run_dir=run_dir,
    )


class GuidanceStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = config_for(self.tmp.name)
        self.map = CommandMap()
        self.root = str(self.map.temp_root_command_list[0])
        self.parallel = str(self.map.temp_parallel_command_list[0])
        self.parallel2 = str(self.map.temp_parallel_command_list[1])
        self.path = guidance_path(self.tmp.name)

    def _save(self, **overrides):
        values = {
            "config": self.cfg,
            "iteration": 3,
            "command_map": self.map,
            "max_period": 12.5,
            "last_confirm_period": 12.5,
            "update_count": 2,
            "last_update_iteration": 3,
            "baseline_dirty": False,
            "baseline_dirty_since_iteration": -1,
            "random_state": random.getstate(),
        }
        values.update(overrides)
        save_guidance(self.path, **values)

    def test_sparse_roundtrip(self):
        self.map.set_weight(
            self.map.temp_root_command_list[0],
            self.map.temp_parallel_command_list[0], 4)
        self.map.set_weight(
            self.map.temp_root_command_list[0],
            self.map.temp_parallel_command_list[1], 0)
        weights = sparse_weights(self.map)
        self.assertEqual(weights[self.root][self.parallel], 4)
        self.assertEqual(weights[self.root][self.parallel2], 0)
        self.assertEqual(sparse_weight_count(weights), 2)

        self._save()
        loaded = load_guidance(self.path, self.cfg, CommandMap())
        self.assertEqual(loaded.max_period, 12.5)
        self.assertEqual(loaded.last_confirm_period, 12.5)
        self.assertEqual(loaded.update_count, 2)
        self.assertEqual(loaded.last_update_iteration, 3)
        self.assertFalse(loaded.baseline_dirty)
        fresh = CommandMap()
        apply_sparse_weights(fresh, loaded.weights)
        self.assertEqual(
            fresh.get_weight(fresh.temp_root_command_list[0],
                             fresh.temp_parallel_command_list[0]), 4)
        self.assertEqual(
            fresh.get_weight(fresh.temp_root_command_list[0],
                             fresh.temp_parallel_command_list[1]), 0)

    def test_random_state_roundtrip(self):
        self._save()
        loaded = load_guidance(self.path, self.cfg, CommandMap())
        self.assertIsNotNone(loaded.random_state)
        restored = random_state_from_json(loaded.random_state)
        random.setstate(restored)
        expected = [random.random() for _ in range(4)]
        random.setstate(restored)
        actual = [random.random() for _ in range(4)]
        self.assertEqual(actual, expected)
        encoded = random_state_to_json(restored)
        self.assertEqual(encoded["version"], 3)
        self.assertEqual(len(encoded["internal"]), 625)
        self.assertEqual(random_state_from_json(encoded), restored)

    def test_fingerprint_mismatch(self):
        self._save()
        with open(self.path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["command_fingerprint"] = "0" * 64
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        with self.assertRaises(GuidanceError):
            load_guidance(self.path, self.cfg, CommandMap())

    def test_unknown_weight_key_rejected(self):
        with self.assertRaises(GuidanceError):
            apply_sparse_weights(
                CommandMap(), {"not-a-command": {"not-a-parallel": 2}})

    def test_unknown_weight_key_in_payload_rejected(self):
        self._save()
        with open(self.path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["weights"] = {"not-a-command": {"not-a-parallel": 2}}
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        loaded = load_guidance(self.path, self.cfg, CommandMap())
        with self.assertRaises(GuidanceError):
            apply_sparse_weights(CommandMap(), loaded.weights)

    def test_corrupt_json_rejected(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(GuidanceError):
            load_guidance(self.path, self.cfg, CommandMap())

    def test_empty_guidance_not_exists(self):
        open(self.path, "w", encoding="utf-8").close()
        self.assertFalse(guidance_exists(self.path))

    def test_clean_baseline_requires_minus_one(self):
        with self.assertRaises(GuidanceError):
            self._save(baseline_dirty=False,
                       baseline_dirty_since_iteration=3)

    def test_legacy_summary_fallback(self):
        write_json(os.path.join(self.tmp.name, "summary.json"), {
            "max_period": 21.5,
            "update_count": 7,
            "last_update_iteration": 9,
            "baseline_dirty": True,
        })
        state = reconstruct_guidance(self.tmp.name, self.cfg)
        self.assertEqual(state.max_period, 21.5)
        self.assertEqual(state.update_count, 7)
        self.assertEqual(state.last_update_iteration, 9)
        self.assertTrue(state.baseline_dirty)
        self.assertEqual(state.weights, {})
        self.assertTrue(any("weights unavailable" in item
                            for item in state.diag))

    def test_legacy_csv_fallback(self):
        path = os.path.join(self.tmp.name, "consistency.csv")
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(
                "iteration,start,end,period,oracle_sec,result,bug_id,"
                "signature,aborted,confirm_period,max_period,updated,"
                "update_count,dirty_start\n")
            handle.write(
                "1,0,1,1,0,PASS,,,0,8.0,8.0,1,1,0\n")
            handle.write(
                "2,1,2,1,0,PASS,,,0,9.0,9.0,1,2,0\n")
        state = reconstruct_guidance(self.tmp.name, self.cfg)
        self.assertEqual(state.iteration, 2)
        self.assertEqual(state.max_period, 9.0)
        self.assertEqual(state.update_count, 2)
        self.assertEqual(state.last_update_iteration, 2)

    def test_fingerprint_is_stable(self):
        one = command_fingerprint(self.map)
        two = command_fingerprint(CommandMap())
        self.assertEqual(one, two)
        self.assertEqual(len(one), 64)


if __name__ == "__main__":
    unittest.main()
