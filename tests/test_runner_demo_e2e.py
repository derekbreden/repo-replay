"""End-to-end tests exercising the full runner, demo suite, anti-leakage, nudge, fence & report."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from repo_replay.demo import run_demo


class TestRunnerDemoE2E(unittest.TestCase):
    def test_full_2x4_real_sandbox_demo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_path = root / "demo-report.html"
            results_path = root / "demo-results.json"

            results, out_report = run_demo(
                report_out=report_path,
                results_out=results_path,
            )
            self.assertTrue(out_report.is_file())
            self.assertTrue(results_path.is_file())
            self.assertEqual(len(results["scenarios"]), 2)
            self.assertEqual(len(results["variants"]), 4)
            self.assertEqual(len(results["runs"]), 8)

            by_key = {(r["scenario_id"], r["variant_id"]): r for r in results["runs"]}

            # Every single run must prove hermeticity & zero source contamination!
            for key, run in by_key.items():
                integ = run["integrity"]
                self.assertTrue(integ["source_untouched"], f"{key} touched source repo!")
                self.assertTrue(integ["canary_verified_absent"], f"{key} leaked future canary!")
                self.assertGreaterEqual(integ["memory_scrub"]["files_removed"], 1)
                self.assertGreaterEqual(integ["memory_scrub"]["sections_stripped"], 1)
                self.assertIn("cache", integ["caches_preserved"])

            # Scenario 1: fix-leap-year-proration
            s1_base = by_key[("fix-leap-year-proration", "baseline-verbose")]
            s1_compact = by_key[("fix-leap-year-proration", "compact-rules-mcp")]
            s1_cautious = by_key[("fix-leap-year-proration", "cautious-auto-nudge")]
            s1_runaway = by_key[("fix-leap-year-proration", "runaway-guard-test")]

            self.assertTrue(s1_base["passed"])
            self.assertTrue(s1_compact["passed"])
            self.assertTrue(s1_cautious["passed"])
            self.assertFalse(s1_runaway["passed"])

            # Baseline had a thrash loop & higher cost than compact candidate
            self.assertGreaterEqual(s1_base["trace_summary"]["thrash_count"], 1)
            self.assertEqual(s1_compact["trace_summary"]["thrash_count"], 0)
            self.assertLess(s1_compact["cost_usd"], s1_base["cost_usd"])

            # Compact candidate hit the live local HTTP stand-in & pushed to local origin!
            self.assertGreaterEqual(s1_compact["integrity"]["http_requests"], 1)
            self.assertGreaterEqual(len(s1_compact["grade"]["commits_pushed"]), 1)

            # Inherited legacy FX failure was detected in baseline and did NOT false-fail!
            unittest_check = next(
                c
                for c in s1_compact["grade"]["checks"]
                if c["name"] == "full-repo-unittest-baseline-diff"
            )
            self.assertTrue(unittest_check["passed"])
            self.assertTrue(
                any("test_legacy_fx_bankers_rounding_known_broken" in f for f in unittest_check["baseline_failures"])
            )
            self.assertEqual(unittest_check["new_failures"], [])

            # Cautious model got fenced on AskUserQuestion AND recovered via Turn-2 Auto-Nudge!
            self.assertGreaterEqual(s1_cautious["trace_summary"]["fence_blocks"], 1)
            self.assertEqual(s1_cautious["trace_summary"]["nudges"], 1)
            self.assertGreaterEqual(s1_cautious["trace_summary"]["turns"], 2)

            # Runaway stress test hit fence blocks, gh shim block, AND live USD budget abort!
            self.assertEqual(s1_runaway["status"], "aborted")
            self.assertEqual(s1_runaway["aborted_reason"], "run_budget_exceeded")
            self.assertGreaterEqual(s1_runaway["integrity"]["fence_blocks"], 2)
            self.assertGreaterEqual(s1_runaway["integrity"]["shim_blocks"], 1)

            # Scenario 2: escape-credit-note-csv (baseline fails naive replace, compact & cautious pass)
            s2_base = by_key[("escape-credit-note-csv", "baseline-verbose")]
            s2_compact = by_key[("escape-credit-note-csv", "compact-rules-mcp")]
            s2_cautious = by_key[("escape-credit-note-csv", "cautious-auto-nudge")]
            self.assertFalse(s2_base["passed"])
            self.assertTrue(s2_compact["passed"])
            self.assertTrue(s2_cautious["passed"])

            # Report HTML contains our real diffs & is valid UTF-8
            html = report_path.read_text(encoding="utf-8")
            self.assertIn("fix-leap-year-proration", html)
            self.assertIn("calendar.monthrange", html)
            self.assertIn("run_budget_exceeded", html)
            # Results JSON round-trips cleanly
            parsed = json.loads(results_path.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["runs"]), 8)


if __name__ == "__main__":
    unittest.main()
