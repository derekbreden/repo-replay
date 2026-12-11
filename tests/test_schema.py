"""Tests for `replay.toml` / JSON schema parsing and validation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from repo_replay.schema import SpecError, load_spec


class TestSchema(unittest.TestCase):
    def test_load_valid_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "replay.toml"
            p.write_text(
                """
[suite]
name = "My Suite"
description = "Compare AGENTS.md"

[guards]
max_parallel = 3
max_cost_usd_per_run = 2.5

[fence]
block_secrets = true
deny_url_patterns = ["https://prod\\\\.example\\\\.com/"]

[[scenarios]]
id = "s1"
repo = "."
base_commit = "HEAD~1"
prompt = "Fix bug"
memory_paths = ["memory"]
preserve_caches = ["target"]

[[scenarios.checks]]
name = "pytest"
command = "python3 -m unittest"
compare_to_baseline = true

[[scenarios.behavior_assertions]]
name = "ran-tests"
kind = "lane_seen"
pattern = "test"
required = true

[[variants]]
id = "v1"
adapter = "claude"
model = "sonnet"
is_baseline = true
""",
                encoding="utf-8",
            )
            spec = load_spec(p)
            self.assertEqual(spec.name, "My Suite")
            self.assertEqual(spec.guards.max_parallel, 3)
            self.assertEqual(spec.guards.max_cost_usd_per_run, 2.5)
            self.assertEqual(len(spec.scenarios), 1)
            self.assertTrue(spec.scenarios[0].checks[0].compare_to_baseline)
            self.assertEqual(spec.variants[0].adapter, "claude")

    def test_load_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "replay.json"
            p.write_text(
                json.dumps(
                    {
                        "name": "JSON Suite",
                        "scenarios": [
                            {"id": "s1", "repo": ".", "base_commit": "abc", "prompt": "Fix it"}
                        ],
                        "variants": [
                            {"id": "v1", "adapter": "generic", "command": ["echo", "{prompt}"]}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            spec = load_spec(p)
            self.assertEqual(spec.name, "JSON Suite")
            self.assertEqual(spec.variants[0].command, ("echo", "{prompt}"))

    def test_rejects_invalid_adapter_and_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_adapter = Path(tmp) / "bad.toml"
            bad_adapter.write_text(
                """
[[scenarios]]
id = "s1"
repo = "."
base_commit = "HEAD"
prompt = "Hi"

[[variants]]
id = "v1"
adapter = "not-real"
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecError):
                load_spec(bad_adapter)

            dup = Path(tmp) / "dup.toml"
            dup.write_text(
                """
[[scenarios]]
id = "same"
repo = "."
base_commit = "HEAD"
prompt = "One"

[[scenarios]]
id = "same"
repo = "."
base_commit = "HEAD"
prompt = "Two"

[[variants]]
id = "v1"
adapter = "scripted"
""",
                encoding="utf-8",
            )
            with self.assertRaises(SpecError):
                load_spec(dup)


if __name__ == "__main__":
    unittest.main()
