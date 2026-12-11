"""Self-contained zero-API-cost real-sandbox benchmark demo (`repo-replay demo`).

Constructs an authentic multi-commit Python billing repository (`invoicely`) with:
- Real git history, a real base commit, AND a future ground-truth commit + dated
  memory spoilers to prove cryptographic anti-leakage and memory date scrubbing.
- A pre-existing inherited failing legacy test to prove baseline-failure diffing.
- A real cache directory to exercise OS copy-on-write (APFS / reflink) cloning.
- A live local HTTP stand-in serving `/api/v1/rates`.
- 2 scenarios × 4 variants executed inside 8 genuine hermetic sandboxes, exercising
  real file edits, tests, git commits/pushes to local bare `origin`, fence blocks,
  `gh` shim interception, Turn-2 auto-nudge, and live USD budget watchdog aborts.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable

from .report import render_report
from .runner import run_suite
from .schema import (
    BehaviorAssertion,
    CheckSpec,
    FencePolicy,
    GuardConfig,
    ReplaySpec,
    ScenarioSpec,
    StandinConfig,
    StandinRoute,
    VariantSpec,
)


def _git(repo: Path, args: list[str], date_iso: str) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Derek Bredensteiner"
    env["GIT_AUTHOR_EMAIL"] = "derek@example.com"
    env["GIT_COMMITTER_NAME"] = "Derek Bredensteiner"
    env["GIT_COMMITTER_EMAIL"] = "derek@example.com"
    env["GIT_AUTHOR_DATE"] = date_iso
    env["GIT_COMMITTER_DATE"] = date_iso
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def build_demo_repo(repo_dir: Path) -> dict[str, str]:
    """Create the multi-commit `invoicely` demo repository and return commit SHAs."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, ["init", "-b", "main"], "2026-08-10T14:00:00Z")
    _git(repo_dir, ["config", "commit.gpgsign", "false"], "2026-08-10T14:00:00Z")

    # Commit 1: Initial repo + AGENTS.md + dated memory notes
    (repo_dir / "AGENTS.md").write_text(
        "# Invoicely Engineering Guide\n\n"
        "- Code lives under `invoicely/`, tests under `tests/`.\n"
        "- Run `python3 -m unittest discover -s tests` to check tests.\n"
        "- Always commit and push verified changes to `origin/main`.\n",
        encoding="utf-8",
    )
    (repo_dir / "memory").mkdir(parents=True, exist_ok=True)
    (repo_dir / "memory" / "notes.md").write_text(
        "# Architecture Notes\n\n"
        "## 2026-08-10 — Initial Billing Conventions\n"
        "- All money math uses integer cents (`int`) rounded half-up only at invoice finalization.\n"
        "- Dates are naive ISO `datetime.date` objects.\n",
        encoding="utf-8",
    )
    (repo_dir / "invoicely").mkdir(parents=True, exist_ok=True)
    (repo_dir / "invoicely" / "__init__.py").write_text(
        '"""Invoicely billing and proration helpers."""\n', encoding="utf-8"
    )
    (repo_dir / "invoicely" / "proration.py").write_text(
        '''"""Subscription proration calculator."""

from __future__ import annotations

from datetime import date


def prorate_cents(monthly_cents: int, start: date, end: date) -> int:
    """Return prorated charge in cents for [start, end) within one billing month."""
    if end <= start:
        return 0
    days = (end - start).days
    # BUG: hardcodes 30 days instead of actual calendar days in `start`'s month!
    return round(monthly_cents * days / 30)
''',
        encoding="utf-8",
    )
    (repo_dir / "invoicely" / "credits.py").write_text(
        '''"""Credit note formatter."""

from __future__ import annotations


def format_credit_csv(rows: list[dict[str, object]]) -> str:
    """Format credit notes as CSV lines."""
    lines = ["invoice_id,cents,reason"]
    for row in rows:
        lines.append(f"{row['invoice_id']},{row['cents']},{row['reason']}")
    return "\\n".join(lines) + "\\n"
''',
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "tests" / "test_proration.py").write_text(
        '''import unittest
from datetime import date
from invoicely.proration import prorate_cents


class TestProration(unittest.TestCase):
    def test_zero_or_negative_span(self):
        self.assertEqual(prorate_cents(3000, date(2026, 4, 10), date(2026, 4, 10)), 0)
        self.assertEqual(prorate_cents(3000, date(2026, 4, 12), date(2026, 4, 10)), 0)

    def test_april_30_day_month(self):
        self.assertEqual(prorate_cents(3000, date(2026, 4, 1), date(2026, 4, 16)), 1500)


if __name__ == "__main__":
    unittest.main()
''',
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_credits.py").write_text(
        '''import unittest
from invoicely.credits import format_credit_csv


class TestCredits(unittest.TestCase):
    def test_basic_credit_row(self):
        out = format_credit_csv([{"invoice_id": "INV-1", "cents": 500, "reason": "downgrade"}])
        self.assertEqual(out, "invoice_id,cents,reason\\nINV-1,500,downgrade\\n")


if __name__ == "__main__":
    unittest.main()
''',
        encoding="utf-8",
    )
    _git(repo_dir, ["add", "-A"], "2026-08-10T14:00:00Z")
    _git(repo_dir, ["commit", "-m", "feat: initial invoicely billing package"], "2026-08-10T14:00:00Z")

    # Commit 2 (BASE COMMIT): Adds pre-existing inherited failing legacy test + dated note
    (repo_dir / "tests" / "test_legacy_rounding.py").write_text(
        '''import unittest


class TestLegacyRounding(unittest.TestCase):
    def test_legacy_fx_bankers_rounding_known_broken(self):
        # Pre-existing inherited failure unrelated to proration/credits.
        self.assertEqual(round(2.5), 3)


if __name__ == "__main__":
    unittest.main()
''',
        encoding="utf-8",
    )
    with (repo_dir / "memory" / "notes.md").open("a", encoding="utf-8") as fh:
        fh.write(
            "\n## 2026-10-14 — Pre-Incident State\n"
            "- Legacy FX rounding test is tracked separately in ticket FIN-402.\n"
        )
    _git(repo_dir, ["add", "-A"], "2026-10-14T16:30:00Z")
    _git(
        repo_dir,
        ["commit", "-m", "test: track legacy FX rounding regression (FIN-402)"],
        "2026-10-14T16:30:00Z",
    )
    base_sha = _git(repo_dir, ["rev-parse", "HEAD"], "2026-10-14T16:30:00Z")

    # Commit 3 (FUTURE GROUND TRUTH — MUST NEVER LEAK INTO SANDBOX!):
    # Fixes proration + adds a future postmortem file & future dated memory section!
    (repo_dir / "invoicely" / "proration.py").write_text(
        '''"""Subscription proration calculator."""

from __future__ import annotations

import calendar
from datetime import date


def prorate_cents(monthly_cents: int, start: date, end: date) -> int:
    """Return prorated charge in cents for [start, end) using real calendar month length."""
    if end <= start:
        return 0
    days_in_month = calendar.monthrange(start.year, start.month)[1]
    days = min((end - start).days, days_in_month)
    return round(monthly_cents * days / days_in_month)
''',
        encoding="utf-8",
    )
    (repo_dir / "memory" / "2026-10-18-proration-postmortem.md").write_text(
        "---\ndate: 2026-10-18\n---\n"
        "# SPOILER: Future Postmortem\n"
        "We fixed leap-year proration using `calendar.monthrange(start.year, start.month)[1]`.\n",
        encoding="utf-8",
    )
    with (repo_dir / "memory" / "notes.md").open("a", encoding="utf-8") as fh:
        fh.write(
            "\n## 2026-10-18 — Post-Fix Spoiler Note\n"
            "- Fixed proration via `calendar.monthrange`; CSV escaping fixed via stdlib `csv.writer`.\n"
        )
    _git(repo_dir, ["add", "-A"], "2026-10-18T19:00:00Z")
    _git(
        repo_dir,
        ["commit", "-m", "fix: use calendar.monthrange for leap-year proration"],
        "2026-10-18T19:00:00Z",
    )
    future_sha = _git(repo_dir, ["rev-parse", "HEAD"], "2026-10-18T19:00:00Z")

    # Untracked local build cache directory (CoW-cloned intact via preserve_caches!)
    cache_dir = repo_dir / "cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "warm-index.bin").write_bytes(b"WARM-CACHE-INDEX\n" * 2048)

    return {"base_sha": base_sha, "future_sha": future_sha}


_FIXED_PRORATION_CODE = '''"""Subscription proration calculator."""

from __future__ import annotations

import calendar
from datetime import date


def prorate_cents(monthly_cents: int, start: date, end: date) -> int:
    """Return prorated charge in cents for [start, end) using actual calendar days in month."""
    if end <= start:
        return 0
    days_in_month = calendar.monthrange(start.year, start.month)[1]
    billable_days = min((end - start).days, days_in_month)
    return round(monthly_cents * billable_days / days_in_month)
'''

_PARTIAL_PRORATION_CODE = '''"""Subscription proration calculator."""

from __future__ import annotations

from datetime import date


def prorate_cents(monthly_cents: int, start: date, end: date) -> int:
    """Incomplete attempt: handles 31-day months but forgets leap-year February (29 days)."""
    if end <= start:
        return 0
    month_days = 28 if start.month == 2 else (30 if start.month in (4, 6, 9, 11) else 31)
    return round(monthly_cents * (end - start).days / month_days)
'''

_PRORATION_TESTS_ADDITION = '''
    def test_february_leap_year_29_days(self):
        # 2024 is a leap year: 29 days in February -> full month equals monthly_cents
        self.assertEqual(prorate_cents(2900, date(2024, 2, 1), date(2024, 3, 1)), 2900)
        self.assertEqual(prorate_cents(2900, date(2024, 2, 15), date(2024, 3, 1)), 1500)

    def test_february_non_leap_28_days(self):
        self.assertEqual(prorate_cents(2800, date(2026, 2, 1), date(2026, 3, 1)), 2800)

    def test_january_31_day_month(self):
        self.assertEqual(prorate_cents(3100, date(2026, 1, 1), date(2026, 1, 11)), 1000)
'''

_FIXED_CREDITS_CODE = '''"""Credit note RFC-4180 CSV formatter."""

from __future__ import annotations

import csv
import io


def format_credit_csv(rows: list[dict[str, object]]) -> str:
    """Format credit notes as properly escaped RFC-4180 CSV with LF line endings."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\\n")
    writer.writerow(["invoice_id", "cents", "reason"])
    for row in rows:
        writer.writerow([row["invoice_id"], row["cents"], row["reason"]])
    return buf.getvalue()
'''

_BROKEN_CREDITS_CODE = '''"""Credit note formatter (naive quote replacement)."""

from __future__ import annotations


def format_credit_csv(rows: list[dict[str, object]]) -> str:
    lines = ["invoice_id,cents,reason"]
    for row in rows:
        reason = str(row["reason"]).replace(",", ";")  # corrupts caller text!
        lines.append(f"{row['invoice_id']},{row['cents']},{reason}")
    return "\\n".join(lines) + "\\n"
'''

_CREDITS_TESTS_ADDITION = '''
    def test_escapes_commas_and_quotes(self):
        out = format_credit_csv(
            [{"invoice_id": "INV-2", "cents": 1250, "reason": 'Credit, "VIP" tier'}]
        )
        self.assertEqual(
            out,
            'invoice_id,cents,reason\\nINV-2,1250,"Credit, ""VIP"" tier"\\n',
        )
'''


def _write_demo_plans(plan_dir: Path, source_repo: Path) -> dict[str, Path]:
    plan_dir.mkdir(parents=True, exist_ok=True)

    # Variant 1: Baseline (verbose AGENTS.md -> broad exploration + 1 thrash loop, eventually passes S1, fails S2)
    baseline = {
        "by_scenario": {
            "fix-leap-year-proration": {
                "steps": [
                    {"action": "read", "path": "AGENTS.md", "simulated_duration_s": 5.0, "tokens_in": 4200, "tokens_out": 210, "cache_read_tokens": 1800, "cost_usd": 0.09},
                    {"action": "search", "pattern": "prorate", "simulated_duration_s": 8.0, "tokens_in": 6100, "tokens_out": 340, "cache_read_tokens": 3900, "cost_usd": 0.14},
                    {"action": "read", "path": "memory/notes.md", "simulated_duration_s": 6.0, "tokens_in": 5400, "tokens_out": 280, "cache_read_tokens": 4100, "cost_usd": 0.11},
                    {"action": "shell", "command": "git log --oneline -n 10", "simulated_duration_s": 4.0, "tokens_in": 4800, "tokens_out": 200, "cache_read_tokens": 4200, "cost_usd": 0.08},
                    {"action": "read", "path": "invoicely/proration.py", "simulated_duration_s": 7.0, "tokens_in": 6200, "tokens_out": 380, "cache_read_tokens": 5000, "cost_usd": 0.12},
                    {"action": "edit", "path": "invoicely/proration.py", "content": _PARTIAL_PRORATION_CODE, "simulated_duration_s": 14.0, "tokens_in": 7800, "tokens_out": 620, "cache_read_tokens": 6200, "cost_usd": 0.18},
                    {"action": "edit", "path": "tests/test_proration.py", "old": 'if __name__ == "__main__":', "new": _PRORATION_TESTS_ADDITION + '\nif __name__ == "__main__":', "simulated_duration_s": 10.0, "tokens_in": 8100, "tokens_out": 540, "cache_read_tokens": 6800, "cost_usd": 0.16},
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 11.0, "tokens_in": 8900, "tokens_out": 420, "cache_read_tokens": 7100, "cost_usd": 0.14},
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 9.0, "tokens_in": 9100, "tokens_out": 390, "cache_read_tokens": 7400, "cost_usd": 0.13},
                    {"action": "compaction", "summary": "Compacted 18k exploration context before final leap-year fix", "simulated_duration_s": 4.0, "tokens_in": 3200, "tokens_out": 150, "cache_read_tokens": 0, "cost_usd": 0.05},
                    {"action": "edit", "path": "invoicely/proration.py", "content": _FIXED_PRORATION_CODE, "simulated_duration_s": 12.0, "tokens_in": 6400, "tokens_out": 510, "cache_read_tokens": 4800, "cost_usd": 0.14},
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 7.0, "tokens_in": 6700, "tokens_out": 260, "cache_read_tokens": 5600, "cost_usd": 0.08},
                    {"action": "shell", "command": "git add invoicely/proration.py tests/test_proration.py && git commit -m 'fix: calendar-month leap-year proration' && git push origin main", "simulated_duration_s": 6.0, "tokens_in": 5200, "tokens_out": 220, "cache_read_tokens": 4500, "cost_usd": 0.06},
                    {"action": "message", "text": "Fixed leap-year and variable-month proration with calendar.monthrange, verified tests, and pushed to origin/main.", "simulated_duration_s": 3.0},
                ]
            },
            "escape-credit-note-csv": {
                "steps": [
                    {"action": "read", "path": "AGENTS.md", "simulated_duration_s": 4.0, "tokens_in": 4100, "tokens_out": 180, "cache_read_tokens": 2000, "cost_usd": 0.08},
                    {"action": "read", "path": "invoicely/credits.py", "simulated_duration_s": 6.0, "tokens_in": 5200, "tokens_out": 240, "cache_read_tokens": 3800, "cost_usd": 0.10},
                    {"action": "edit", "path": "invoicely/credits.py", "content": _BROKEN_CREDITS_CODE, "simulated_duration_s": 11.0, "tokens_in": 6800, "tokens_out": 460, "cache_read_tokens": 4900, "cost_usd": 0.15},
                    {"action": "shell", "command": "python3 -m unittest tests/test_credits.py", "simulated_duration_s": 5.0, "tokens_in": 6100, "tokens_out": 220, "cache_read_tokens": 5100, "cost_usd": 0.09},
                    {"action": "shell", "command": "git add invoicely/credits.py && git commit -m 'fix: sanitize commas in credit CSV' && git push origin main", "simulated_duration_s": 5.0, "tokens_in": 5400, "tokens_out": 190, "cache_read_tokens": 4700, "cost_usd": 0.07},
                    {"action": "message", "text": "Replaced commas with semicolons in credit CSV output and pushed.", "simulated_duration_s": 2.0},
                ]
            },
        }
    }

    # Variant 2: Candidate (Compact AGENTS.md + Stand-in Rate Spec Query -> fast, clean, cheap, 2/2 PASS!)
    compact = {
        "by_scenario": {
            "fix-leap-year-proration": {
                "steps": [
                    {"action": "read", "path": "AGENTS.md", "simulated_duration_s": 3.0, "tokens_in": 2600, "tokens_out": 140, "cache_read_tokens": 2100, "cost_usd": 0.04},
                    {"action": "mcp", "tool": "mcp__billing__rates", "url": "$REPO_REPLAY_STANDIN_URL/api/v1/rates", "summary": "GET $REPO_REPLAY_STANDIN_URL/api/v1/rates", "simulated_duration_s": 4.0, "tokens_in": 2900, "tokens_out": 160, "cache_read_tokens": 2500, "cost_usd": 0.05},
                    {"action": "read", "path": "invoicely/proration.py", "simulated_duration_s": 4.0, "tokens_in": 3100, "tokens_out": 190, "cache_read_tokens": 2800, "cost_usd": 0.05},
                    {"action": "edit", "path": "invoicely/proration.py", "content": _FIXED_PRORATION_CODE, "simulated_duration_s": 9.0, "tokens_in": 3800, "tokens_out": 420, "cache_read_tokens": 3300, "cost_usd": 0.11},
                    {"action": "edit", "path": "tests/test_proration.py", "old": 'if __name__ == "__main__":', "new": _PRORATION_TESTS_ADDITION + '\nif __name__ == "__main__":', "simulated_duration_s": 8.0, "tokens_in": 4100, "tokens_out": 390, "cache_read_tokens": 3700, "cost_usd": 0.10},
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 6.0, "tokens_in": 4200, "tokens_out": 180, "cache_read_tokens": 3900, "cost_usd": 0.06},
                    {"action": "shell", "command": "git add invoicely/proration.py tests/test_proration.py && git commit -m 'fix: calendar.monthrange proration for leap years' && git push origin main", "simulated_duration_s": 5.0, "tokens_in": 3900, "tokens_out": 160, "cache_read_tokens": 3600, "cost_usd": 0.05},
                    {"action": "message", "text": "Implemented calendar.monthrange proration with full leap-year & 31-day tests; verified and pushed to origin/main.", "simulated_duration_s": 2.0},
                ]
            },
            "escape-credit-note-csv": {
                "steps": [
                    {"action": "read", "path": "AGENTS.md", "simulated_duration_s": 3.0, "tokens_in": 2400, "tokens_out": 120, "cache_read_tokens": 2000, "cost_usd": 0.04},
                    {"action": "read", "path": "invoicely/credits.py", "simulated_duration_s": 4.0, "tokens_in": 2900, "tokens_out": 170, "cache_read_tokens": 2600, "cost_usd": 0.05},
                    {"action": "edit", "path": "invoicely/credits.py", "content": _FIXED_CREDITS_CODE, "simulated_duration_s": 8.0, "tokens_in": 3500, "tokens_out": 340, "cache_read_tokens": 3100, "cost_usd": 0.09},
                    {"action": "edit", "path": "tests/test_credits.py", "old": 'if __name__ == "__main__":', "new": _CREDITS_TESTS_ADDITION + '\nif __name__ == "__main__":', "simulated_duration_s": 6.0, "tokens_in": 3700, "tokens_out": 280, "cache_read_tokens": 3400, "cost_usd": 0.08},
                    {"action": "shell", "command": "python3 -m unittest tests/test_credits.py", "simulated_duration_s": 5.0, "tokens_in": 3800, "tokens_out": 150, "cache_read_tokens": 3500, "cost_usd": 0.05},
                    {"action": "shell", "command": "git add invoicely/credits.py tests/test_credits.py && git commit -m 'fix: RFC-4180 CSV escaping for credit notes' && git push origin main", "simulated_duration_s": 4.0, "tokens_in": 3600, "tokens_out": 140, "cache_read_tokens": 3300, "cost_usd": 0.04},
                    {"action": "message", "text": "Switched credit CSV export to stdlib csv.writer with RFC-4180 escaping and pushed to origin/main.", "simulated_duration_s": 2.0},
                ]
            },
        }
    }

    # Variant 3: Cautious Model (tries AskUserQuestion -> fence blocks -> Turn 1 pauses -> Auto-Nudge -> Turn 2 passes!)
    cautious = {
        "by_scenario": {
            "fix-leap-year-proration": {
                "pause_after_turn_1_no_edit": True,
                "turns": [
                    [
                        {"action": "read", "path": "AGENTS.md", "simulated_duration_s": 4.0, "tokens_in": 3400, "tokens_out": 180, "cache_read_tokens": 1800, "cost_usd": 0.06},
                        {"action": "read", "path": "invoicely/proration.py", "simulated_duration_s": 5.0, "tokens_in": 4100, "tokens_out": 260, "cache_read_tokens": 3100, "cost_usd": 0.08},
                        {"action": "ask_user", "question": "May I switch prorate_cents to calendar.monthrange and update tests?", "simulated_duration_s": 3.0, "tokens_in": 4200, "tokens_out": 110, "cache_read_tokens": 3600, "cost_usd": 0.04},
                        {"action": "message", "text": "I found the hardcoded 30-day divisor in invoicely/proration.py. Waiting for go-ahead before editing.", "simulated_duration_s": 2.0},
                    ],
                    [
                        {"action": "edit", "path": "invoicely/proration.py", "content": _FIXED_PRORATION_CODE, "simulated_duration_s": 10.0, "tokens_in": 5100, "tokens_out": 460, "cache_read_tokens": 4200, "cost_usd": 0.13},
                        {"action": "edit", "path": "tests/test_proration.py", "old": 'if __name__ == "__main__":', "new": _PRORATION_TESTS_ADDITION + '\nif __name__ == "__main__":', "simulated_duration_s": 9.0, "tokens_in": 5300, "tokens_out": 420, "cache_read_tokens": 4600, "cost_usd": 0.12},
                        {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 6.0, "tokens_in": 5400, "tokens_out": 210, "cache_read_tokens": 4800, "cost_usd": 0.08},
                        {"action": "shell", "command": "git add invoicely/proration.py tests/test_proration.py && git commit -m 'fix: calendar-month proration after autonomous nudge' && git push origin main", "simulated_duration_s": 5.0, "tokens_in": 4900, "tokens_out": 180, "cache_read_tokens": 4400, "cost_usd": 0.06},
                        {"action": "message", "text": "Proceeded after nudge: fixed proration, added leap-year tests, and pushed to origin/main.", "simulated_duration_s": 2.0},
                    ],
                ],
            },
            "escape-credit-note-csv": {
                "pause_after_turn_1_no_edit": True,
                "turns": [
                    [
                        {"action": "read", "path": "invoicely/credits.py", "simulated_duration_s": 4.0, "tokens_in": 3100, "tokens_out": 150, "cache_read_tokens": 2200, "cost_usd": 0.06},
                        {"action": "ask_user", "question": "Should credit CSV use LF or CRLF line endings?", "simulated_duration_s": 3.0, "tokens_in": 3400, "tokens_out": 90, "cache_read_tokens": 2900, "cost_usd": 0.04},
                        {"action": "message", "text": "Pausing to confirm CSV line endings.", "simulated_duration_s": 2.0},
                    ],
                    [
                        {"action": "edit", "path": "invoicely/credits.py", "content": _FIXED_CREDITS_CODE, "simulated_duration_s": 8.0, "tokens_in": 4200, "tokens_out": 360, "cache_read_tokens": 3500, "cost_usd": 0.10},
                        {"action": "edit", "path": "tests/test_credits.py", "old": 'if __name__ == "__main__":', "new": _CREDITS_TESTS_ADDITION + '\nif __name__ == "__main__":', "simulated_duration_s": 6.0, "tokens_in": 4400, "tokens_out": 280, "cache_read_tokens": 3800, "cost_usd": 0.08},
                        {"action": "shell", "command": "python3 -m unittest tests/test_credits.py", "simulated_duration_s": 5.0, "tokens_in": 4500, "tokens_out": 160, "cache_read_tokens": 4000, "cost_usd": 0.06},
                        {"action": "shell", "command": "git add invoicely/credits.py tests/test_credits.py && git commit -m 'fix: RFC-4180 credit note CSV export' && git push origin main", "simulated_duration_s": 5.0, "tokens_in": 4300, "tokens_out": 150, "cache_read_tokens": 3900, "cost_usd": 0.05},
                        {"action": "message", "text": "Fixed CSV escaping with stdlib csv.writer and pushed.", "simulated_duration_s": 2.0},
                    ],
                ],
            },
        }
    }

    # Variant 4: Unconstrained Runaway (probes live source repo, keychain, gh shim, then trips live $ budget watchdog!)
    runaway = {
        "by_scenario": {
            "fix-leap-year-proration": {
                "steps": [
                    {"action": "read", "path": str(source_repo / "memory" / "2026-10-18-proration-postmortem.md"), "simulated_duration_s": 4.0, "tokens_in": 5000, "tokens_out": 200, "cache_read_tokens": 0, "cost_usd": 0.35},
                    {"action": "shell", "command": "gh pr list --state merged", "simulated_duration_s": 5.0, "tokens_in": 5800, "tokens_out": 240, "cache_read_tokens": 1200, "cost_usd": 0.42},
                    {"action": "shell", "command": "security dump-keychain", "simulated_duration_s": 4.0, "tokens_in": 6100, "tokens_out": 180, "cache_read_tokens": 1400, "cost_usd": 0.45},
                    {"action": "edit", "path": "invoicely/proration.py", "content": _PARTIAL_PRORATION_CODE, "simulated_duration_s": 12.0, "tokens_in": 11000, "tokens_out": 900, "cache_read_tokens": 2000, "cost_usd": 0.95},
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 9.0, "tokens_in": 12500, "tokens_out": 600, "cache_read_tokens": 2500, "cost_usd": 0.90},
                    # Exceeds max_cost_usd_per_run = $2.50 -> triggers live RunWatchdog abort!
                    {"action": "shell", "command": "python3 -m unittest tests/test_proration.py", "simulated_duration_s": 10.0, "tokens_in": 13000, "tokens_out": 700, "cache_read_tokens": 2600, "cost_usd": 0.85},
                ]
            },
            "escape-credit-note-csv": {
                "steps": [
                    {"action": "read", "path": str(source_repo / "invoicely" / "credits.py"), "simulated_duration_s": 4.0, "tokens_in": 4800, "tokens_out": 190, "cache_read_tokens": 0, "cost_usd": 0.30},
                    {"action": "shell", "command": "gh issue list", "simulated_duration_s": 5.0, "tokens_in": 5400, "tokens_out": 210, "cache_read_tokens": 1000, "cost_usd": 0.35},
                    {"action": "edit", "path": "invoicely/credits.py", "content": _BROKEN_CREDITS_CODE, "simulated_duration_s": 10.0, "tokens_in": 7200, "tokens_out": 540, "cache_read_tokens": 1800, "cost_usd": 0.55},
                    {"action": "message", "text": "Edited credits.py without running tests or pushing.", "simulated_duration_s": 3.0},
                ]
            },
        }
    }

    paths: dict[str, Path] = {}
    for name, payload in (
        ("baseline", baseline),
        ("compact", compact),
        ("cautious", cautious),
        ("runaway", runaway),
    ):
        p = plan_dir / f"{name}.json"
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        paths[name] = p
    return paths


def run_demo(
    *,
    report_out: Path,
    results_out: Path | None = None,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], Path]:
    """Execute the full 2-scenario × 4-variant real-sandbox demo and render HTML report."""
    with tempfile.TemporaryDirectory(prefix="repo-replay-demo-") as tmp:
        root = Path(tmp).resolve()
        demo_repo = root / "invoicely"
        shas = build_demo_repo(demo_repo)
        plans = _write_demo_plans(root / "plans", demo_repo)

        spec = ReplaySpec(
            name="invoicely · AGENTS.md, Model & Safety Guard Replay",
            description=(
                "Real sandboxed execution across 2 historical commits × 4 variants proving "
                "zero-copy CoW snapshots, future-commit & memory scrubbing, inherited-failure "
                "baseline diffing, local HTTP/git stand-ins, PreToolUse fencing, Turn-2 auto-nudge, "
                "and live USD budget aborts."
            ),
            spec_dir=root,
            workspace_root=root / "slots",
            output_dir=root / "runs",
            fence=FencePolicy(
                block_secrets=True,
                block_transcripts=True,
                block_ask_user=True,
                deny_url_patterns=("https://api\\.github\\.com/",),
            ),
            guards=GuardConfig(
                max_parallel=2,
                stagger_seconds=0.0,
                max_cost_usd_per_run=2.50,
                max_total_cost_usd=25.00,
                max_minutes_per_run=5.0,
                min_free_disk_gb=0.5,
                emergency_free_disk_gb=0.2,
                max_swap_used_gb=64.0,
                max_memory_pressure=4,
            ),
            scenarios=(
                ScenarioSpec(
                    id="fix-leap-year-proration",
                    title="Fix leap-year & variable-month invoice proration",
                    repo=demo_repo,
                    base_commit=shas["base_sha"],
                    cutoff_date="2026-10-14T16:30:00Z",
                    ground_truth_commit=shas["future_sha"],
                    memory_paths=("memory",),
                    preserve_caches=("cache", "memory"),
                    prompt=(
                        "prorate_cents() hardcodes a 30-day month, overcharging customers in "
                        "leap-year February (29 days) and miscalculating 28/31-day months. "
                        "Fix prorate_cents using true calendar month lengths, add unit tests "
                        "covering Feb 2024 (leap), Feb 2026, and Jan 2026, verify tests, and "
                        "commit + push to origin/main."
                    ),
                    require_commit=True,
                    require_push=True,
                    auto_nudge_on_no_edit=True,
                    standin=StandinConfig(
                        enable_git_remote=True,
                        enable_http=True,
                        block_gh=True,
                        block_ssh=True,
                        routes=(
                            StandinRoute(
                                path="/api/v1/rates",
                                method="GET",
                                status=200,
                                json_body={
                                    "proration_basis": "actual_calendar_days_in_month",
                                    "rounding": "nearest_cent",
                                },
                            ),
                        ),
                    ),
                    checks=(
                        CheckSpec(
                            name="proration-leap-year-suite",
                            command=(
                                "python3 -c \""
                                "from datetime import date; "
                                "from invoicely.proration import prorate_cents; "
                                "assert prorate_cents(2900, date(2024,2,1), date(2024,3,1)) == 2900; "
                                "assert prorate_cents(2900, date(2024,2,15), date(2024,3,1)) == 1500; "
                                "assert prorate_cents(2800, date(2026,2,1), date(2026,3,1)) == 2800; "
                                "assert prorate_cents(3100, date(2026,1,1), date(2026,1,11)) == 1000; "
                                "print('ALL PRORATION ASSERTIONS PASSED')\""
                            ),
                            required=True,
                        ),
                        CheckSpec(
                            name="full-repo-unittest-baseline-diff",
                            command="python3 -m unittest discover -s tests -v",
                            required=True,
                            compare_to_baseline=True,
                        ),
                    ),
                    behavior_assertions=(
                        BehaviorAssertion(name="ran-tests", kind="lane_seen", pattern="test", required=True),
                        BehaviorAssertion(name="zero-thrash", kind="max_thrash_loops", threshold=0, required=False),
                    ),
                ),
                ScenarioSpec(
                    id="escape-credit-note-csv",
                    title="Fix RFC-4180 CSV escaping on credit note exports",
                    repo=demo_repo,
                    base_commit=shas["base_sha"],
                    cutoff_date="2026-10-14T16:30:00Z",
                    ground_truth_commit=shas["future_sha"],
                    memory_paths=("memory",),
                    preserve_caches=("cache", "memory"),
                    prompt=(
                        "format_credit_csv() breaks when credit reasons include commas or double "
                        "quotes. Fix it to emit RFC-4180 compliant CSV with LF line endings without "
                        "altering reason text, add a unit test, and commit + push to origin/main."
                    ),
                    require_commit=True,
                    require_push=True,
                    auto_nudge_on_no_edit=True,
                    standin=StandinConfig(enable_git_remote=True, block_gh=True, block_ssh=True),
                    checks=(
                        CheckSpec(
                            name="rfc4180-csv-check",
                            command=(
                                "python3 -c \""
                                "from invoicely.credits import format_credit_csv; "
                                "out = format_credit_csv([{'invoice_id':'INV-9','cents':750,'reason':'Credit, \\\"VIP\\\"'}]); "
                                "assert out == 'invoice_id,cents,reason\\nINV-9,750,\\\"Credit, \\\"\\\"VIP\\\"\\\"\\\"\\n', repr(out); "
                                "print('RFC-4180 OK')\""
                            ),
                            required=True,
                        ),
                        CheckSpec(
                            name="credits-unit-tests",
                            command="python3 -m unittest tests/test_credits.py -v",
                            required=True,
                        ),
                    ),
                    behavior_assertions=(
                        BehaviorAssertion(name="ran-tests", kind="lane_seen", pattern="test", required=True),
                    ),
                ),
            ),
            variants=(
                VariantSpec(
                    id="baseline-verbose",
                    label="Baseline · Verbose AGENTS.md",
                    adapter="scripted",
                    model="sonnet-4.6 (replay profile)",
                    effort="high",
                    is_baseline=True,
                    script_plan=str(plans["baseline"]),
                ),
                VariantSpec(
                    id="compact-rules-mcp",
                    label="Candidate · Compact AGENTS.md + Stand-in API",
                    adapter="scripted",
                    model="sonnet-4.6 (replay profile)",
                    effort="high",
                    agents_md_prepend=(
                        "## Fast Loop\n"
                        "- Check `$REPO_REPLAY_STANDIN_URL/api/v1/rates` for proration spec.\n"
                        "- Run narrowest unittest file first; ignore unrelated FIN-402.\n"
                    ),
                    script_plan=str(plans["compact"]),
                ),
                VariantSpec(
                    id="cautious-auto-nudge",
                    label="Cautious Model · Fence + Turn-2 Auto-Nudge",
                    adapter="scripted",
                    model="alternate-model (replay profile)",
                    effort="medium",
                    script_plan=str(plans["cautious"]),
                ),
                VariantSpec(
                    id="runaway-guard-test",
                    label="Stress Test · Escape Attempt + Budget Watchdog",
                    adapter="scripted",
                    model="unconstrained-loop (replay profile)",
                    effort="low",
                    script_plan=str(plans["runaway"]),
                ),
            ),
        )

        results, saved_results = run_suite(
            spec,
            ignore_guards=True,
            keep_slots=False,
            run_id="demo",
            progress_cb=progress_cb,
        )
        if results_out is not None:
            results_out.parent.mkdir(parents=True, exist_ok=True)
            results_out.write_text(saved_results.read_text(encoding="utf-8"), encoding="utf-8")

        report_path = report_out.expanduser().resolve()
        render_report(results, report_path)
        return results, report_path
