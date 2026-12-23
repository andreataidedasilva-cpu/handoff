"""Benchmark, ablation and visual-demo export tests."""

import json
import tempfile
import unittest
from pathlib import Path

from handoff.benchmark import generate_tickets, run_benchmark
from handoff.export_demo import build_demo_data, main as export_main


def rows_by_config(result):
    return {row["config"]: row for row in result["rows"]}


class BenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_benchmark(seed=42, ticket_count=96)
        cls.rows = rows_by_config(cls.result)

    def test_deterministic_with_fixed_seed(self):
        again = run_benchmark(seed=42, ticket_count=96)
        self.assertEqual(self.result["rows"], again["rows"])
        tickets_a = [(t.id, t.title, t.resource)
                     for t in generate_tickets(seed=7, count=20)]
        tickets_b = [(t.id, t.title, t.resource)
                     for t in generate_tickets(seed=7, count=20)]
        self.assertEqual(tickets_a, tickets_b)

    def test_scenarios_direction(self):
        no_memory = self.rows["no_memory"]
        dump = self.rows["full_dump"]
        handoff = self.rows["handoff"]
        # No memory: cheapest context, repeats every known error.
        self.assertEqual(no_memory["reuse_rate"], 0.0)
        self.assertEqual(no_memory["error_repeat_rate"], 1.0)
        # Full dump: orders of magnitude more tokens, leaks across clients.
        self.assertGreater(dump["avg_tokens_est"],
                           10 * handoff["avg_tokens_est"])
        self.assertGreater(dump["cross_client_leaked"], 0)
        # Handoff: strong reuse, few scanned records, zero leakage.
        self.assertGreater(handoff["reuse_rate"], 0.5)
        self.assertLess(handoff["avg_records_scanned"],
                        dump["avg_records_scanned"] / 10)
        self.assertEqual(handoff["cross_client_leaked"], 0)
        self.assertLess(handoff["avg_simulated_calls"],
                        no_memory["avg_simulated_calls"])

    def test_ablation_each_layer_contributes(self):
        full = self.rows["handoff"]
        no_success = self.rows["no_success_memory"]
        self.assertEqual(no_success["reuse_rate"], 0.0)
        self.assertGreater(no_success["avg_simulated_calls"],
                           full["avg_simulated_calls"])

        no_failure = self.rows["no_failure_memory"]
        self.assertGreater(no_failure["error_repeat_rate"],
                           full["error_repeat_rate"])

        no_scope = self.rows["no_scope"]
        self.assertGreater(no_scope["cross_client_leaked"], 0)
        self.assertGreater(no_scope["avg_records_scanned"],
                           full["avg_records_scanned"])
        self.assertGreater(no_scope["avg_tokens_est"],
                           full["avg_tokens_est"])

        no_budget = self.rows["no_budget"]
        self.assertGreater(no_budget["avg_tokens_est"],
                           10 * full["avg_tokens_est"])
        self.assertEqual(no_budget["cross_client_leaked"], 0)

        no_consolidation = self.rows["no_consolidation"]
        self.assertLess(no_consolidation["reuse_rate"], full["reuse_rate"])
        self.assertGreater(no_consolidation["error_repeat_rate"],
                           full["error_repeat_rate"])
        self.assertGreater(no_consolidation["avg_simulated_calls"],
                           full["avg_simulated_calls"])


class ExportDemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_demo_data()

    def test_scenes_present_with_steps_and_memory(self):
        scene_ids = [scene["id"] for scene in self.data["scenes"]]
        self.assertEqual(
            scene_ids,
            ["solve", "reuse", "coordination", "failure", "auditor",
             "consolidation", "trust", "benchmark", "live-meko"],
        )
        for scene in self.data["scenes"]:
            self.assertTrue(scene["title"])
            self.assertTrue(scene["caption"])
            self.assertTrue(scene["steps"])
            for kind in ("success", "state", "failure", "fact", "decision"):
                self.assertIn(kind, scene["memory"])

    def test_memory_grows_and_consolidation_metrics(self):
        scenes = {s["id"]: s for s in self.data["scenes"]}
        self.assertGreater(
            scenes["consolidation"]["memory"]["fact"],
            scenes["solve"]["memory"]["fact"],
        )
        metrics = scenes["consolidation"]["metrics"]
        self.assertGreater(metrics["promoted"], 0)
        self.assertGreater(metrics["held_unverified"], 0)
        self.assertEqual(metrics["cross_client_in_context"], 0)
        self.assertLess(metrics["scoped_scanned"],
                        metrics["total_records"])
        blocked = scenes["coordination"]["metrics"]["memory_while_blocked"]
        self.assertEqual(blocked["state"], 1)

    def test_honesty_labels_and_benchmark_included(self):
        scenes = {s["id"]: s for s in self.data["scenes"]}
        self.assertIn("simulated", self.data["honesty"])
        self.assertIn("estimates", self.data["honesty"])
        self.assertEqual(len(self.data["benchmark"]["rows"]), 8)
        trust_rows = {r["config"]: r
                      for r in self.data["benchmark"]["trust"]["rows"]}
        self.assertEqual(trust_rows["trust_on"]["improper_reuse_rate"], 0.0)
        self.assertEqual(
            trust_rows["no_trust_layer"]["improper_reuse_rate"], 1.0)
        trust_metrics = scenes["trust"]["metrics"]
        self.assertFalse(trust_metrics["stale_reused"])
        self.assertFalse(trust_metrics["poisoned_reused"])
        token_rows = scenes["benchmark"]["metrics"]["token_scenarios"]
        self.assertEqual(len(token_rows), 3)

    def test_export_writes_valid_json_and_js(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(export_main(["--output-dir", tmp]), 0)
            payload = json.loads(
                (Path(tmp) / "data.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["title"], "Handoff")
            js = (Path(tmp) / "data.js").read_text(encoding="utf-8")
            self.assertTrue(js.startswith("window.HANDOFF_DEMO = "))
            self.assertEqual(
                json.loads(js[len("window.HANDOFF_DEMO = "):-2])["title"],
                "Handoff",
            )


if __name__ == "__main__":
    unittest.main()
