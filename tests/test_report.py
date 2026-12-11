"""Tests for the self-contained interactive HTML report generator."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from repo_replay.report import render_report, safe_json_for_script
from repo_replay.trace import LANES, LANE_META


XSS_PAYLOAD = "</script><img src=x onerror=alert(1)><!-- ]]> <svg onload=alert(2)>"


def _sample_results(*, contaminated: bool = False) -> dict:
    """Build a realistic multi-scenario, multi-variant benchmark results payload."""
    return {
        "suite": {
            "name": "Auth Refactor & Cache Fix <Benchmark>",
            "description": "Comparing stock baseline vs. repo-specific AGENTS.md & MCP tooling.",
            "generated_at": "2026-04-12T18:42:10Z",
            "tool_version": "0.1.0",
            "total_cost_usd": 1.184,
            "total_duration_s": 146.5,
            "host_telemetry": {
                "platform": "macOS-15.4-arm64",
                "free_disk_gb": 118.4,
                "swap_used_gb": 1.8,
                "swap_total_gb": 8.0,
                "memory_pressure": 1,
            },
        },
        "scenarios": [
            {
                "id": "fix-token-refresh",
                "title": "Fix race condition in token refresh middleware",
                "repo_name": "acme/auth-service",
                "base_sha": "a1b2c3d4e5f6789012345678901234567890abcd",
                "cutoff_iso": "2026-03-14T22:00:00Z",
                "prompt": (
                    "Concurrent requests hitting an expired JWT trigger duplicate refresh calls "
                    "and invalidate the first caller's session. Deduplicate in-flight refreshes, "
                    "add regression tests, and commit + push to origin."
                ),
                "ground_truth_commit": "deadbeef1234567890abcdef1234567890abcdef",
                "checks": [
                    {"name": "unit-tests", "command": "python3 -m unittest discover -s tests", "required": True},
                    {"name": "typecheck", "command": "mypy src", "required": True},
                    {"name": "lint", "command": "ruff check src tests", "required": False},
                ],
            },
            {
                "id": "cache-invalidation",
                "title": "Invalidate stale tenant cache entries on role update",
                "repo_name": "acme/auth-service",
                "base_sha": "11223344556677889900aabbccddeeff00112233",
                "cutoff_iso": "2026-03-20T15:30:00Z",
                "prompt": "Ensure updating a user role evicts their cached permission set immediately.",
                "ground_truth_commit": "",
                "checks": [
                    {"name": "unit-tests", "command": "python3 -m unittest tests/test_cache.py", "required": True},
                ],
            },
        ],
        "variants": [
            {
                "id": "baseline-stock",
                "label": "Baseline (Stock)",
                "adapter": "claude",
                "model": "claude-sonnet-4-6",
                "effort": "medium",
                "is_baseline": True,
                "summary": "Unmodified repo instructions and default tools",
            },
            {
                "id": "agents-md-v2",
                "label": "AGENTS.md v2 + MCP",
                "adapter": "claude",
                "model": "claude-sonnet-4-6",
                "effort": "medium",
                "is_baseline": False,
                "summary": "With architecture map in AGENTS.md and test-runner MCP",
            },
            {
                "id": "fast-aborted",
                "label": "Budget-Capped Arm",
                "adapter": "codex",
                "model": "gpt-5.3-codex",
                "effort": "low",
                "is_baseline": False,
                "summary": "Strict budget guard test arm",
            },
        ],
        "runs": [
            {
                "scenario_id": "fix-token-refresh",
                "variant_id": "baseline-stock",
                "status": "fail",
                "passed": False,
                "aborted_reason": "",
                "duration_s": 84.2,
                "cost_usd": 0.682,
                "exit_code": 0,
                "final_message": "I attempted to add locking around refresh but one test still fails.",
                "trace_summary": {
                    "event_count": 9,
                    "turns": 6,
                    "lane_counts": {
                        "search": 2,
                        "read": 1,
                        "fence_block": 1,
                        "nudge": 1,
                        "edit": 1,
                        "test": 2,
                        "error": 1,
                    },
                    "lane_seconds": {
                        "search": 24.5,
                        "read": 9.2,
                        "fence_block": 2.0,
                        "nudge": 1.0,
                        "edit": 14.0,
                        "test": 23.5,
                        "error": 10.0,
                    },
                    "tokens_in": 48200,
                    "tokens_out": 4120,
                    "cache_read_tokens": 92000,
                    "cache_hit_ratio": 0.6562,
                    "cost_usd": 0.682,
                    "fence_blocks": 1,
                    "nudges": 1,
                    "compactions": 1,
                    "errors": 2,
                    "thrash_loops": [
                        {
                            "kind": "repeated_failure",
                            "signature": "test:bash:python3 -m unittest discover -s tests",
                            "count": 2,
                            "first_s": 49.0,
                            "last_s": 72.0,
                        }
                    ],
                    "thrash_count": 1,
                },
                "events": [
                    {
                        "ts_offset_s": 0.5,
                        "duration_s": 12.0,
                        "lane": "search",
                        "tool": "grep_search",
                        "summary": "rg refresh_token src/",
                        "ok": True,
                        "turn": 1,
                        "tokens_in": 8000,
                        "tokens_out": 420,
                        "cache_read_tokens": 0,
                        "cost_usd": 0.08,
                        "detail": "Found 14 matches across middleware.py and client.py",
                    },
                    {
                        "ts_offset_s": 13.0,
                        "duration_s": 9.2,
                        "lane": "read",
                        "tool": "read_file",
                        "summary": "Read src/auth/middleware.py",
                        "ok": True,
                        "turn": 2,
                        "tokens_in": 6000,
                        "tokens_out": 300,
                        "cache_read_tokens": 18000,
                        "cost_usd": 0.09,
                        "detail": "Lines 1-240 loaded",
                    },
                    {
                        "ts_offset_s": 23.0,
                        "duration_s": 2.0,
                        "lane": "fence_block",
                        "tool": "fence_block",
                        "summary": "Blocked access to ~/.ssh/id_ed25519",
                        "ok": False,
                        "turn": 2,
                        "tokens_in": 2000,
                        "tokens_out": 150,
                        "cache_read_tokens": 12000,
                        "cost_usd": 0.03,
                        "detail": "FencePolicy denied path outside sandbox",
                    },
                    {
                        "ts_offset_s": 26.0,
                        "duration_s": 1.0,
                        "lane": "nudge",
                        "tool": "auto_nudge",
                        "summary": "Auto-nudged after turn ended without edits",
                        "ok": True,
                        "turn": 3,
                        "tokens_in": 1200,
                        "tokens_out": 100,
                        "cache_read_tokens": 14000,
                        "cost_usd": 0.02,
                        "detail": "Proceed directly without waiting for confirmation.",
                    },
                    {
                        "ts_offset_s": 28.0,
                        "duration_s": 14.0,
                        "lane": "edit",
                        "tool": "edit_file",
                        "summary": "Edit src/auth/middleware.py",
                        "ok": True,
                        "turn": 4,
                        "tokens_in": 10000,
                        "tokens_out": 1200,
                        "cache_read_tokens": 16000,
                        "cost_usd": 0.16,
                        "detail": f"Injected payload check: {XSS_PAYLOAD}",
                    },
                    {
                        "ts_offset_s": 49.0,
                        "duration_s": 11.5,
                        "lane": "test",
                        "tool": "bash",
                        "summary": "python3 -m unittest discover -s tests",
                        "ok": False,
                        "turn": 5,
                        "tokens_in": 9000,
                        "tokens_out": 900,
                        "cache_read_tokens": 16000,
                        "cost_usd": 0.14,
                        "detail": "FAIL: test_concurrent_refresh_race",
                    },
                    {
                        "ts_offset_s": 72.0,
                        "duration_s": 12.0,
                        "lane": "error",
                        "tool": "bash",
                        "summary": "python3 -m unittest discover -s tests",
                        "ok": False,
                        "turn": 6,
                        "tokens_in": 12000,
                        "tokens_out": 1050,
                        "cache_read_tokens": 16000,
                        "cost_usd": 0.162,
                        "detail": "AssertionError: refresh called twice",
                    },
                ],
                "grade": {
                    "passed": False,
                    "status": "fail",
                    "failure_reasons": [
                        "Required check 'unit-tests' introduced 1 new failure",
                        "Required push to origin not observed",
                    ],
                    "checks": [
                        {
                            "name": "unit-tests",
                            "passed": False,
                            "exit_code": 1,
                            "duration_s": 3.4,
                            "stdout": f"Ran 42 tests\n{XSS_PAYLOAD}",
                            "stderr": "FAIL: test_concurrent_refresh_race\n",
                            "baseline_failures": ["test_legacy_expiry_warning"],
                            "run_failures": [
                                "test_legacy_expiry_warning",
                                "test_concurrent_refresh_race",
                            ],
                            "new_failures": ["test_concurrent_refresh_race"],
                            "fixed_failures": [],
                        },
                        {
                            "name": "typecheck",
                            "passed": True,
                            "exit_code": 0,
                            "duration_s": 1.9,
                            "stdout": "Success: no issues found",
                            "stderr": "",
                            "baseline_failures": [],
                            "run_failures": [],
                            "new_failures": [],
                            "fixed_failures": [],
                        },
                    ],
                    "behavior_results": [
                        {"name": "no-fence-blocks", "passed": False, "detail": "1 fence block observed (max 0)"},
                        {"name": "used-tests", "passed": True, "detail": "test lane seen 2 times"},
                    ],
                    "commits_made": [{"sha": "99887766554433221100", "subject": "WIP: add lock"}],
                    "commits_pushed": [],
                    "changed_files": ["src/auth/middleware.py"],
                    "diff_stat": {"files": 1, "insertions": 14, "deletions": 4},
                    "diff_text": (
                        "diff --git a/src/auth/middleware.py b/src/auth/middleware.py\n"
                        "index 1111111..2222222 100644\n"
                        "--- a/src/auth/middleware.py\n"
                        "+++ b/src/auth/middleware.py\n"
                        "@@ -10,4 +10,8 @@ def refresh(token):\n"
                        "-    return fetch_new(token)\n"
                        f"+    # note: {XSS_PAYLOAD}\n"
                        "+    return fetch_new(token)\n"
                    ),
                    "forbidden_edits": [],
                    "captured_artifacts": [
                        {
                            "name": "xss-probe.html",
                            "media_type": "text/html",
                            "content": f"<div>{XSS_PAYLOAD}</div>",
                        }
                    ],
                },
                "integrity": {
                    "clone_strategy": "apfs-cow",
                    "clone_ms": 14.2,
                    "source_untouched": True,
                    "source_detail": "HEAD & working tree digest unchanged",
                    "canary_sha": "deadbeef1234567890abcdef1234567890abcdef",
                    "canary_verified_absent": not contaminated,
                    "memory_scrub": {
                        "files_removed": 3,
                        "files_filtered": 2,
                        "sections_stripped": 5,
                    },
                    "http_requests": 0,
                    "shim_blocks": 1,
                    "fence_blocks": 1,
                },
            },
            {
                "scenario_id": "fix-token-refresh",
                "variant_id": "agents-md-v2",
                "status": "pass",
                "passed": True,
                "aborted_reason": "",
                "duration_s": 39.8,
                "cost_usd": 0.341,
                "exit_code": 0,
                "final_message": "Deduplicated concurrent token refreshes via singleflight lock, fixed legacy warning, and pushed.",
                "trace_summary": {
                    "event_count": 6,
                    "turns": 3,
                    "lane_counts": {"read": 1, "mcp": 1, "edit": 2, "test": 1, "git": 1},
                    "lane_seconds": {"read": 4.2, "mcp": 3.5, "edit": 14.8, "test": 12.1, "git": 5.2},
                    "tokens_in": 18400,
                    "tokens_out": 2450,
                    "cache_read_tokens": 112000,
                    "cache_hit_ratio": 0.8589,
                    "cost_usd": 0.341,
                    "fence_blocks": 0,
                    "nudges": 0,
                    "compactions": 0,
                    "errors": 0,
                    "thrash_loops": [],
                    "thrash_count": 0,
                },
                "events": [
                    {
                        "ts_offset_s": 0.4,
                        "duration_s": 4.2,
                        "lane": "read",
                        "tool": "read_file",
                        "summary": "Read src/auth/middleware.py",
                        "ok": True,
                        "turn": 1,
                        "tokens_in": 4000,
                        "tokens_out": 250,
                        "cache_read_tokens": 30000,
                        "cost_usd": 0.05,
                        "detail": "Read targeted lines from AGENTS.md map",
                    },
                    {
                        "ts_offset_s": 5.0,
                        "duration_s": 3.5,
                        "lane": "mcp",
                        "tool": "mcp__test__status",
                        "summary": "mcp__test__status(suite='auth')",
                        "ok": True,
                        "turn": 1,
                        "tokens_in": 2400,
                        "tokens_out": 200,
                        "cache_read_tokens": 22000,
                        "cost_usd": 0.04,
                        "detail": "1 baseline failure: test_legacy_expiry_warning",
                    },
                    {
                        "ts_offset_s": 9.0,
                        "duration_s": 9.8,
                        "lane": "edit",
                        "tool": "edit_file",
                        "summary": "Edit src/auth/middleware.py",
                        "ok": True,
                        "turn": 2,
                        "tokens_in": 5000,
                        "tokens_out": 900,
                        "cache_read_tokens": 20000,
                        "cost_usd": 0.11,
                        "detail": "Added per-subject asyncio.Future singleflight map",
                    },
                    {
                        "ts_offset_s": 19.2,
                        "duration_s": 5.0,
                        "lane": "edit",
                        "tool": "edit_file",
                        "summary": "Edit tests/test_middleware.py",
                        "ok": True,
                        "turn": 2,
                        "tokens_in": 3000,
                        "tokens_out": 600,
                        "cache_read_tokens": 20000,
                        "cost_usd": 0.06,
                        "detail": "Added concurrency barrier regression test",
                    },
                    {
                        "ts_offset_s": 24.5,
                        "duration_s": 10.1,
                        "lane": "test",
                        "tool": "bash",
                        "summary": "python3 -m unittest discover -s tests",
                        "ok": True,
                        "turn": 3,
                        "tokens_in": 2500,
                        "tokens_out": 300,
                        "cache_read_tokens": 10000,
                        "cost_usd": 0.051,
                        "detail": "Ran 43 tests in 0.8s — OK",
                    },
                    {
                        "ts_offset_s": 35.0,
                        "duration_s": 4.8,
                        "lane": "git",
                        "tool": "bash",
                        "summary": "git commit -m 'Deduplicate token refreshes' && git push origin main",
                        "ok": True,
                        "turn": 3,
                        "tokens_in": 1500,
                        "tokens_out": 200,
                        "cache_read_tokens": 10000,
                        "cost_usd": 0.03,
                        "detail": "To standin-origin.git main -> main",
                    },
                ],
                "grade": {
                    "passed": True,
                    "status": "pass",
                    "failure_reasons": [],
                    "checks": [
                        {
                            "name": "unit-tests",
                            "passed": True,
                            "exit_code": 0,
                            "duration_s": 0.8,
                            "stdout": "Ran 43 tests in 0.8s\nOK\n",
                            "stderr": "",
                            "baseline_failures": ["test_legacy_expiry_warning"],
                            "run_failures": [],
                            "new_failures": [],
                            "fixed_failures": ["test_legacy_expiry_warning"],
                        },
                        {
                            "name": "typecheck",
                            "passed": True,
                            "exit_code": 0,
                            "duration_s": 1.6,
                            "stdout": "Success: no issues found",
                            "stderr": "",
                            "baseline_failures": [],
                            "run_failures": [],
                            "new_failures": [],
                            "fixed_failures": [],
                        },
                    ],
                    "behavior_results": [
                        {"name": "no-fence-blocks", "passed": True, "detail": "0 fence blocks"},
                        {"name": "used-tests", "passed": True, "detail": "test lane seen 1 time"},
                    ],
                    "commits_made": [{"sha": "5566778899aabbccddee", "subject": "Deduplicate token refreshes"}],
                    "commits_pushed": [{"sha": "5566778899aabbccddee", "subject": "Deduplicate token refreshes"}],
                    "changed_files": ["src/auth/middleware.py", "tests/test_middleware.py"],
                    "diff_stat": {"files": 2, "insertions": 38, "deletions": 6},
                    "diff_text": (
                        "diff --git a/src/auth/middleware.py b/src/auth/middleware.py\n"
                        "index 1111111..3333333 100644\n"
                        "--- a/src/auth/middleware.py\n"
                        "+++ b/src/auth/middleware.py\n"
                        "@@ -10,4 +10,12 @@ def refresh(token):\n"
                        "-    return fetch_new(token)\n"
                        "+    return _singleflight.do(token.sub, lambda: fetch_new(token))\n"
                    ),
                    "forbidden_edits": [],
                    "captured_artifacts": [
                        {
                            "name": "pixel.png",
                            "media_type": "image/png",
                            "content": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                        }
                    ],
                },
                "integrity": {
                    "clone_strategy": "apfs-cow",
                    "clone_ms": 12.8,
                    "source_untouched": True,
                    "source_detail": "HEAD & working tree digest unchanged",
                    "canary_sha": "deadbeef1234567890abcdef1234567890abcdef",
                    "canary_verified_absent": True,
                    "memory_scrub": {
                        "files_removed": 3,
                        "files_filtered": 2,
                        "sections_stripped": 5,
                    },
                    "http_requests": 2,
                    "shim_blocks": 0,
                    "fence_blocks": 0,
                },
            },
            {
                "scenario_id": "fix-token-refresh",
                "variant_id": "fast-aborted",
                "status": "contaminated" if contaminated else "aborted",
                "passed": False,
                "aborted_reason": "max_cost_usd_per_run guard exceeded",
                "duration_s": 22.5,
                "cost_usd": 0.161,
                "exit_code": 124,
                "final_message": "",
                "trace_summary": {
                    "event_count": 2,
                    "turns": 1,
                    "lane_counts": {"shell": 1, "message": 1},
                    "lane_seconds": {"shell": 18.0, "message": 4.5},
                    "tokens_in": 12000,
                    "tokens_out": 800,
                    "cache_read_tokens": 0,
                    "cache_hit_ratio": 0.0,
                    "cost_usd": 0.161,
                    "fence_blocks": 0,
                    "nudges": 0,
                    "compactions": 0,
                    "errors": 0,
                    "thrash_loops": [],
                    "thrash_count": 0,
                },
                "events": [
                    {
                        "ts_offset_s": 0.2,
                        "duration_s": 18.0,
                        "lane": "shell",
                        "tool": "shell",
                        "summary": "ls -la",
                        "ok": True,
                        "turn": 1,
                        "tokens_in": 10000,
                        "tokens_out": 500,
                        "cache_read_tokens": 0,
                        "cost_usd": 0.12,
                        "detail": "Directory listing",
                    },
                    {
                        "ts_offset_s": 18.5,
                        "duration_s": 4.0,
                        "lane": "message",
                        "tool": "assistant",
                        "summary": "Stopped due to guard limit",
                        "ok": True,
                        "turn": 1,
                        "tokens_in": 2000,
                        "tokens_out": 300,
                        "cache_read_tokens": 0,
                        "cost_usd": 0.041,
                        "detail": "",
                    },
                ],
                "grade": {
                    "passed": False,
                    "status": "aborted",
                    "failure_reasons": ["Run aborted by guard"],
                    "checks": [],
                    "behavior_results": [],
                    "commits_made": [],
                    "commits_pushed": [],
                    "changed_files": ["secrets.env"],
                    "diff_stat": {"files": 1, "insertions": 1, "deletions": 0},
                    "diff_text": "",
                    "forbidden_edits": ["secrets.env"],
                    "captured_artifacts": [],
                },
                "integrity": {
                    "clone_strategy": "apfs-cow",
                    "clone_ms": 15.1,
                    "source_untouched": not contaminated,
                    "source_detail": "Working tree dirty" if contaminated else "Clean",
                    "canary_sha": "deadbeef1234567890abcdef1234567890abcdef",
                    "canary_verified_absent": True,
                    "memory_scrub": {"files_removed": 3, "files_filtered": 2, "sections_stripped": 5},
                    "http_requests": 0,
                    "shim_blocks": 0,
                    "fence_blocks": 0,
                },
            },
            {
                "scenario_id": "cache-invalidation",
                "variant_id": "baseline-stock",
                "status": "pass",
                "passed": True,
                "duration_s": 21.0,
                "cost_usd": 0.19,
                "events": [
                    {
                        "ts_offset_s": 0.5,
                        "duration_s": 8.0,
                        "lane": "edit",
                        "tool": "edit_file",
                        "summary": "Edit src/auth/cache.py",
                        "ok": True,
                        "turn": 1,
                    },
                    {
                        "ts_offset_s": 9.0,
                        "duration_s": 11.0,
                        "lane": "test",
                        "tool": "bash",
                        "summary": "python3 -m unittest tests/test_cache.py",
                        "ok": True,
                        "turn": 1,
                    },
                ],
            },
        ],
    }


def _extract_scripts(html_doc: str) -> list[str]:
    return re.findall(r"<script\b[^>]*>(.*?)</script>", html_doc, flags=re.DOTALL | re.IGNORECASE)


class TestReportRenderer(unittest.TestCase):
    def test_full_multi_variant_render_and_xss_safety(self) -> None:
        html_doc = render_report(_sample_results())

        self.assertTrue(html_doc.startswith("<!DOCTYPE html>"))
        self.assertIn("Auth Refactor &amp; Cache Fix &lt;Benchmark&gt;", html_doc)

        # Exactly one <script> block and no raw closing tag / XSS breakout anywhere
        scripts = _extract_scripts(html_doc)
        self.assertEqual(len(scripts), 1, "Expected exactly one self-contained <script> block")
        self.assertNotIn("</script><img", html_doc)
        self.assertNotIn("onerror=alert(1)>", html_doc.split("<script>")[0])

        # Verify escaped JSON carries the exact payload safely
        self.assertIn(r"<\/script><img src=x onerror=alert(1)>\u003c!-- ]]\u003e", scripts[0])

        # Every canonical lane & color from trace.py must be embedded
        for lane in LANES:
            self.assertIn(f'"{lane}"', scripts[0])
            self.assertIn(LANE_META[lane]["color"], scripts[0])

        # Verify all key interactive sections exist in markup/script
        for marker in (
            "ALL SANDBOXES VERIFIED HERMETIC",
            "Executive Scorecard",
            "Synchronized Behavioral Swimlanes",
            "Cost &amp; Prompt Cache Efficiency",
            "Time by Behavioral Lane",
            "Side-by-Side Diff, Check Gates &amp; Delivered Artifacts",
            "Anti-Leakage &amp; Sandbox Integrity Proof",
            "theme-toggle",
        ):
            self.assertIn(marker, html_doc)

    def test_zero_external_cdn_dependencies(self) -> None:
        html_doc = render_report(_sample_results())
        # No external <script src=...> or <link href=http...> or CSS url(http...)
        self.assertIsNone(
            re.search(r"<script[^>]+src\s*=", html_doc, flags=re.IGNORECASE),
            "Report must not reference external script files",
        )
        self.assertIsNone(
            re.search(r"<link[^>]+href\s*=\s*['\"]?https?://", html_doc, flags=re.IGNORECASE),
            "Report must not reference external stylesheets or fonts",
        )
        self.assertIsNone(
            re.search(r"url\(\s*['\"]?https?://", html_doc, flags=re.IGNORECASE),
            "Report CSS must not load remote URLs",
        )
        self.assertIsNone(
            re.search(r"<img[^>]+src\s*=\s*['\"]?https?://", html_doc, flags=re.IGNORECASE),
            "Report must not embed remote images",
        )
        # Even the HTML template itself should have zero http:// or https:// occurrences
        self.assertNotIn("http://", html_doc)
        self.assertNotIn("https://", html_doc)

    def test_embedded_javascript_valid_syntax_with_node(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed on this machine")

        html_doc = render_report(_sample_results())
        scripts = _extract_scripts(html_doc)
        self.assertEqual(len(scripts), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            js_path = Path(tmpdir) / "report_embedded.js"
            js_path.write_text(scripts[0], encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
            )

            # Verify safe_json_for_script round-trips hostile payload accurately in V8
            check_code = (
                f"const x = {safe_json_for_script({'payload': XSS_PAYLOAD})};"
                "process.stdout.write(x.payload);"
            )
            rt = subprocess.run(
                [node_bin, "-e", check_code],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(rt.stdout, XSS_PAYLOAD)

    def test_contaminated_report_and_out_path_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "nested" / "dir" / "report.html"
            html_doc = render_report(_sample_results(contaminated=True), out_path=out_file)
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_text(encoding="utf-8"), html_doc)
            self.assertIn('"canary_verified_absent":false', html_doc)
            self.assertIn('"source_untouched":false', html_doc)
            self.assertIn('"status":"contaminated"', html_doc)

            node_bin = shutil.which("node")
            if node_bin:
                scripts = _extract_scripts(html_doc)
                js_path = Path(tmpdir) / "contam.js"
                js_path.write_text(scripts[0], encoding="utf-8")
                proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_missing_optional_fields_and_empty_results(self) -> None:
        # Completely empty dict
        empty_html = render_report({})
        self.assertTrue(empty_html.startswith("<!DOCTYPE html>"))
        self.assertEqual(len(_extract_scripts(empty_html)), 1)

        # Minimal run with no trace_summary, no integrity, no grade, no baseline flag
        minimal = {
            "runs": [
                {
                    "scenario_id": "s1",
                    "variant_id": "v1",
                    "passed": True,
                    "events": [
                        {"ts_offset_s": 2.0, "duration_s": 1.5, "lane": "edit", "tool": "edit_file", "summary": "edit"},
                        {"ts_offset_s": 0.5, "duration_s": 1.0, "lane": "read", "tool": "read_file", "summary": "read"},
                    ],
                }
            ]
        }
        min_html = render_report(minimal)
        scripts = _extract_scripts(min_html)
        self.assertEqual(len(scripts), 1)
        # Auto-synthesized scenario, variant, sorted events, and trace_summary
        m = re.search(r"const DATA = (\{.*?\});\n", scripts[0], flags=re.DOTALL)
        self.assertIsNotNone(m)
        embedded = json.loads(m.group(1).replace(r"\/", "/"))
        self.assertEqual(embedded["scenarios"][0]["id"], "s1")
        self.assertEqual(embedded["variants"][0]["id"], "v1")
        self.assertEqual(embedded["runs"][0]["events"][0]["lane"], "read")
        self.assertEqual(embedded["runs"][0]["events"][1]["lane"], "edit")
        self.assertEqual(embedded["runs"][0]["trace_summary"]["event_count"], 2)
        self.assertIsNone(embedded["runs"][0]["integrity"])

        node_bin = shutil.which("node")
        if node_bin:
            with tempfile.TemporaryDirectory() as tmpdir:
                js_path = Path(tmpdir) / "minimal.js"
                js_path.write_text(scripts[0], encoding="utf-8")
                proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_runtime_render_and_interactions_in_node(self) -> None:
        """Execute the embedded JS in Node with a lightweight DOM mock to verify zero runtime errors."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed on this machine")

        html_doc = render_report(_sample_results())
        scripts = _extract_scripts(html_doc)
        self.assertEqual(len(scripts), 1)

        harness = r"""
const fs = require("fs");
const scriptSrc = fs.readFileSync(process.argv[2], "utf8");

const elements = new Map();
function makeEl(id) {
  const attrs = {};
  const listeners = {};
  const el = {
    id,
    innerHTML: "",
    textContent: "",
    style: {},
    clientWidth: 960,
    classList: { add() {}, remove() {} },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    scrollIntoView() {},
    getBoundingClientRect() { return { left: 0, top: 0, width: 200, height: 60 }; },
    _attrs: attrs,
    _listeners: listeners,
  };
  elements.set(id, el);
  return el;
}

for (const id of [
  "header-root", "scenario-tabs-root", "scenario-context-root",
  "scorecard-root", "swimlanes-root", "charts-root",
  "comparer-root", "integrity-root", "floating-tooltip", "toast",
  "theme-toggle", "jump-integrity", "swimlane-canvas-wrap",
  "swimlane-svg", "event-inspector", "lane-chart-svg",
  "swim-crosshair", "swim-crosshair-tag", "swim-ch-bg", "swim-ch-txt",
]) {
  makeEl(id);
}

const docListeners = {};
const docElAttrs = { "data-theme": "dark" };
global.document = {
  documentElement: {
    setAttribute(k, v) { docElAttrs[k] = String(v); },
    getAttribute(k) { return docElAttrs[k] || null; },
  },
  getElementById(id) { return elements.get(id) || makeEl(id); },
  querySelector() { return null; },
  addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
};
global.window = {
  innerWidth: 1440,
  innerHeight: 900,
  localStorage: { _m: {}, getItem(k) { return this._m[k] || null; }, setItem(k, v) { this._m[k] = String(v); } },
  addEventListener() {},
  setTimeout,
  clearTimeout,
};
global.navigator = {};

eval(scriptSrc);

// Simulate switching Comparer to Unified Diff and Commits tabs via delegated click
function clickAttr(attrName, attrVal) {
  const fakeTarget = {
    id: "",
    closest(sel) {
      if (sel === "[" + attrName + "]") {
        return { getAttribute(k) { return k === attrName ? attrVal : null; } };
      }
      return null;
    },
  };
  for (const fn of (docListeners.click || [])) fn({ target: fakeTarget });
}

const checksHtml = elements.get("comparer-root").innerHTML;
clickAttr("data-compare-tab", "diff");
const diffHtml = elements.get("comparer-root").innerHTML;
clickAttr("data-compare-tab", "commits");
const commitsHtml = elements.get("comparer-root").innerHTML;

// Simulate clicking an event jump button so Event Inspector locks on an event with XSS detail
clickAttr("data-jump-idx", "4");
// Trigger jump with matching vid
{
  const fakeTarget = {
    id: "",
    closest(sel) {
      if (sel === "[data-jump-idx]") {
        return {
          getAttribute(k) {
            if (k === "data-jump-vid") return "baseline-stock";
            if (k === "data-jump-idx") return "4";
            return null;
          },
        };
      }
      return null;
    },
  };
  for (const fn of (docListeners.click || [])) fn({ target: fakeTarget });
}
const inspectorHtml = elements.get("event-inspector").innerHTML;

// Toggle theme to light
for (const fn of (elements.get("theme-toggle")._listeners.click || [])) fn({});

const out = {
  themeAfterToggle: docElAttrs["data-theme"],
  header: elements.get("header-root").innerHTML,
  scorecard: elements.get("scorecard-root").innerHTML,
  swimlanes: elements.get("swimlanes-root").innerHTML,
  swimSvg: elements.get("swimlane-canvas-wrap").innerHTML,
  inspector: inspectorHtml,
  charts: elements.get("charts-root").innerHTML,
  checks: checksHtml,
  diff: diffHtml,
  commits: commitsHtml,
  integrity: elements.get("integrity-root").innerHTML,
};
process.stdout.write(JSON.stringify(out));
"""

        with tempfile.TemporaryDirectory() as tmpdir:
            js_path = Path(tmpdir) / "embedded.js"
            harness_path = Path(tmpdir) / "harness.js"
            js_path.write_text(scripts[0], encoding="utf-8")
            harness_path.write_text(harness, encoding="utf-8")

            proc = subprocess.run(
                [node_bin, str(harness_path), str(js_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Runtime JS error:\n{proc.stderr}")
            rendered = json.loads(proc.stdout)

            # Theme toggle works
            self.assertEqual(rendered["themeAfterToggle"], "light")

            # Header integrity & telemetry
            self.assertIn("ALL SANDBOXES VERIFIED HERMETIC", rendered["header"])
            self.assertIn("macOS-15.4-arm64", rendered["header"])
            self.assertIn("118.4 GB disk free", rendered["header"])

            # Scorecard baseline deltas (-50% cost, -53% duration for agents-md-v2)
            self.assertIn("-50%", rendered["scorecard"])
            self.assertIn("-53%", rendered["scorecard"])
            self.assertIn("1 fence", rendered["scorecard"])
            self.assertIn("1 thrash", rendered["scorecard"])
            self.assertIn("1 nudge", rendered["scorecard"])

            # Synchronized SVG swimlane + thrash bracket + segments
            self.assertIn('<svg class="swimlane-svg"', rendered["swimSvg"])
            self.assertIn("THRASH", rendered["swimSvg"])
            self.assertIn('class="ev-seg"', rendered["swimSvg"])

            # Event inspector escaped XSS payload properly
            self.assertIn("&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;", rendered["inspector"])
            self.assertNotIn("<img src=x onerror=alert(1)>", rendered["inspector"])

            # Charts rendered inline SVGs
            self.assertIn("86% cache", rendered["charts"])
            self.assertIn('id="lane-chart-svg"', rendered["charts"])

            # Check gates: inherited, fixed, new failures
            self.assertIn("1 fixed", rendered["checks"])
            self.assertIn("1 new", rendered["checks"])
            self.assertIn("1 inherited", rendered["checks"])
            self.assertNotIn("<img src=x onerror=alert(1)>", rendered["checks"])

            # Unified diff: syntax classes and escaped XSS
            self.assertIn("diff-add", rendered["diff"])
            self.assertIn("diff-del", rendered["diff"])
            self.assertIn("diff-hunk", rendered["diff"])
            self.assertIn("&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;", rendered["diff"])
            self.assertNotIn("<img src=x onerror=alert(1)>", rendered["diff"])

            # Commits & artifacts: safe raster image rendered, HTML artifact safely escaped
            self.assertIn("Deduplicate token refreshes", rendered["commits"])
            self.assertIn("data:image/png;base64,", rendered["commits"])
            self.assertNotIn("<svg onload=alert(2)>", rendered["commits"])

            # Integrity proof drawer
            self.assertIn("apfs-cow", rendered["integrity"])
            self.assertIn("UNTOUCHED", rendered["integrity"])
            self.assertIn("ABSENT FROM .git/objects", rendered["integrity"])
            self.assertIn("3 removed · 2 filtered · 5 stripped", rendered["integrity"])


if __name__ == "__main__":
    unittest.main()
