"""Self-contained, offline-ready interactive HTML report generator for repo-replay."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from repo_replay.trace import LANES, LANE_META, ReplayEvent, summarize_trace


def safe_json_for_script(data: Any) -> str:
    """Serialize data to JSON safe for embedding directly inside an HTML <script> tag."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "\\u003c!--")
        .replace("]]>", "]]\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _as_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _as_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _normalize_event(raw: Any) -> dict[str, Any]:
    ev = raw if isinstance(raw, dict) else {}
    return {
        "ts_offset_s": _as_float(ev.get("ts_offset_s"), 0.0),
        "duration_s": max(0.0, _as_float(ev.get("duration_s"), 0.0)),
        "lane": str(ev.get("lane") or "shell"),
        "tool": str(ev.get("tool") or ""),
        "summary": str(ev.get("summary") or ""),
        "ok": bool(ev.get("ok", True)),
        "turn": max(1, _as_int(ev.get("turn"), 1)),
        "tokens_in": max(0, _as_int(ev.get("tokens_in"), 0)),
        "tokens_out": max(0, _as_int(ev.get("tokens_out"), 0)),
        "cache_read_tokens": max(0, _as_int(ev.get("cache_read_tokens"), 0)),
        "cost_usd": max(0.0, _as_float(ev.get("cost_usd"), 0.0)),
        "detail": str(ev.get("detail") or ""),
    }


def _normalize_run(raw: Any) -> dict[str, Any]:
    run = raw if isinstance(raw, dict) else {}
    events = [_normalize_event(e) for e in (run.get("events") or []) if isinstance(e, dict)]
    events.sort(key=lambda e: e["ts_offset_s"])

    raw_ts = run.get("trace_summary")
    if isinstance(raw_ts, dict) and raw_ts:
        computed = summarize_trace([ReplayEvent.from_dict(e) for e in events]) if events else {}
        raw_loops = raw_ts.get("thrash_loops") or computed.get("thrash_loops") or []
        norm_loops = [
            {
                "kind": str(lp.get("kind") or "thrash"),
                "signature": str(lp.get("signature") or ""),
                "count": _as_int(lp.get("count"), 2),
                "first_s": _as_float(lp.get("first_s"), 0.0),
                "last_s": _as_float(lp.get("last_s"), 0.0),
            }
            for lp in raw_loops
            if isinstance(lp, dict)
        ]
        trace_summary: dict[str, Any] = {
            "event_count": _as_int(raw_ts.get("event_count"), len(events)),
            "turns": max(1, _as_int(raw_ts.get("turns"), computed.get("turns", 1))),
            "lane_counts": dict(raw_ts.get("lane_counts") or computed.get("lane_counts") or {}),
            "lane_seconds": {
                str(k): _as_float(v, 0.0)
                for k, v in (raw_ts.get("lane_seconds") or computed.get("lane_seconds") or {}).items()
            },
            "tokens_in": _as_int(raw_ts.get("tokens_in"), computed.get("tokens_in", 0)),
            "tokens_out": _as_int(raw_ts.get("tokens_out"), computed.get("tokens_out", 0)),
            "cache_read_tokens": _as_int(
                raw_ts.get("cache_read_tokens"), computed.get("cache_read_tokens", 0)
            ),
            "cache_hit_ratio": _as_float(
                raw_ts.get("cache_hit_ratio"), computed.get("cache_hit_ratio", 0.0)
            ),
            "cost_usd": _as_float(raw_ts.get("cost_usd"), computed.get("cost_usd", 0.0)),
            "fence_blocks": _as_int(raw_ts.get("fence_blocks"), computed.get("fence_blocks", 0)),
            "nudges": _as_int(raw_ts.get("nudges"), computed.get("nudges", 0)),
            "compactions": _as_int(raw_ts.get("compactions"), computed.get("compactions", 0)),
            "errors": _as_int(raw_ts.get("errors"), computed.get("errors", 0)),
            "thrash_loops": norm_loops,
            "thrash_count": _as_int(raw_ts.get("thrash_count"), len(norm_loops)),
        }
    elif events:
        trace_summary = summarize_trace([ReplayEvent.from_dict(e) for e in events])
    else:
        trace_summary = {
            "event_count": 0,
            "turns": 1,
            "lane_counts": {},
            "lane_seconds": {},
            "tokens_in": 0,
            "tokens_out": 0,
            "cache_read_tokens": 0,
            "cache_hit_ratio": 0.0,
            "cost_usd": 0.0,
            "fence_blocks": 0,
            "nudges": 0,
            "compactions": 0,
            "errors": 0,
            "thrash_loops": [],
            "thrash_count": 0,
        }

    inferred_dur = max((e["ts_offset_s"] + e["duration_s"] for e in events), default=0.0)
    duration_s = _as_float(run.get("duration_s"), inferred_dur)
    if duration_s <= 0.0 and inferred_dur > 0.0:
        duration_s = inferred_dur

    cost_usd = _as_float(run.get("cost_usd"), trace_summary["cost_usd"])
    if "cost_usd" not in run or run.get("cost_usd") is None:
        cost_usd = trace_summary["cost_usd"]

    raw_grade = run.get("grade") if isinstance(run.get("grade"), dict) else {}
    raw_checks = raw_grade.get("checks") if isinstance(raw_grade.get("checks"), list) else []
    norm_checks = []
    for ch in raw_checks:
        if not isinstance(ch, dict):
            continue
        norm_checks.append(
            {
                "name": str(ch.get("name") or "check"),
                "passed": bool(ch.get("passed", False)),
                "exit_code": _as_int(ch.get("exit_code"), 0 if ch.get("passed") else 1),
                "duration_s": _as_float(ch.get("duration_s"), 0.0),
                "stdout": str(ch.get("stdout") or ""),
                "stderr": str(ch.get("stderr") or ""),
                "baseline_failures": [str(x) for x in (ch.get("baseline_failures") or [])],
                "run_failures": [str(x) for x in (ch.get("run_failures") or [])],
                "new_failures": [str(x) for x in (ch.get("new_failures") or [])],
                "fixed_failures": [str(x) for x in (ch.get("fixed_failures") or [])],
            }
        )

    raw_behaviors = (
        raw_grade.get("behavior_results")
        if isinstance(raw_grade.get("behavior_results"), list)
        else []
    )
    norm_behaviors = [
        {
            "name": str(b.get("name") or "assertion"),
            "passed": bool(b.get("passed", False)),
            "detail": str(b.get("detail") or ""),
        }
        for b in raw_behaviors
        if isinstance(b, dict)
    ]

    raw_ds = raw_grade.get("diff_stat") if isinstance(raw_grade.get("diff_stat"), dict) else {}
    norm_grade = {
        "passed": bool(raw_grade.get("passed", run.get("passed", False))),
        "status": str(raw_grade.get("status") or run.get("status") or ""),
        "failure_reasons": [str(x) for x in (raw_grade.get("failure_reasons") or [])],
        "checks": norm_checks,
        "behavior_results": norm_behaviors,
        "commits_made": [
            {"sha": str(c.get("sha") or ""), "subject": str(c.get("subject") or "")}
            for c in (raw_grade.get("commits_made") or [])
            if isinstance(c, dict)
        ],
        "commits_pushed": [
            {"sha": str(c.get("sha") or ""), "subject": str(c.get("subject") or "")}
            for c in (raw_grade.get("commits_pushed") or [])
            if isinstance(c, dict)
        ],
        "changed_files": [str(f) for f in (raw_grade.get("changed_files") or [])],
        "diff_stat": {
            "files": _as_int(raw_ds.get("files"), len(raw_grade.get("changed_files") or [])),
            "insertions": _as_int(raw_ds.get("insertions"), 0),
            "deletions": _as_int(raw_ds.get("deletions"), 0),
        },
        "diff_text": str(raw_grade.get("diff_text") or ""),
        "forbidden_edits": [str(f) for f in (raw_grade.get("forbidden_edits") or [])],
        "captured_artifacts": [
            {
                "name": str(a.get("name") or "artifact"),
                "media_type": str(a.get("media_type") or "text/plain"),
                "content": str(a.get("content") or ""),
            }
            for a in (raw_grade.get("captured_artifacts") or [])
            if isinstance(a, dict)
        ],
    }

    passed = bool(run.get("passed", norm_grade["passed"]))
    status = str(run.get("status") or norm_grade["status"] or ("pass" if passed else "fail")).lower()
    if not norm_grade["status"]:
        norm_grade["status"] = status

    raw_int = run.get("integrity") if isinstance(run.get("integrity"), dict) else None
    if raw_int is not None and len(raw_int) > 0:
        ms = raw_int.get("memory_scrub") if isinstance(raw_int.get("memory_scrub"), dict) else {}
        norm_integrity: dict[str, Any] | None = {
            "clone_strategy": str(raw_int.get("clone_strategy") or "unknown"),
            "clone_ms": _as_float(raw_int.get("clone_ms"), 0.0),
            "source_untouched": bool(raw_int.get("source_untouched", True)),
            "source_detail": str(raw_int.get("source_detail") or ""),
            "canary_sha": str(raw_int.get("canary_sha") or ""),
            "canary_verified_absent": bool(raw_int.get("canary_verified_absent", True)),
            "memory_scrub": {
                "files_removed": _as_int(ms.get("files_removed"), 0),
                "files_filtered": _as_int(ms.get("files_filtered"), 0),
                "sections_stripped": _as_int(ms.get("sections_stripped"), 0),
            },
            "http_requests": _as_int(raw_int.get("http_requests"), 0),
            "shim_blocks": _as_int(raw_int.get("shim_blocks"), 0),
            "fence_blocks": _as_int(
                raw_int.get("fence_blocks"), trace_summary.get("fence_blocks", 0)
            ),
        }
    else:
        norm_integrity = None

    return {
        "scenario_id": str(run.get("scenario_id") or ""),
        "variant_id": str(run.get("variant_id") or ""),
        "status": status,
        "passed": passed,
        "aborted_reason": str(run.get("aborted_reason") or ""),
        "duration_s": round(duration_s, 3),
        "cost_usd": round(cost_usd, 6),
        "exit_code": _as_int(run.get("exit_code"), 0 if passed else 1),
        "final_message": str(run.get("final_message") or ""),
        "trace_summary": trace_summary,
        "events": events,
        "grade": norm_grade,
        "integrity": norm_integrity,
    }


def _normalize_results(results: dict[str, Any]) -> dict[str, Any]:
    raw = results if isinstance(results, dict) else {}
    runs = [_normalize_run(r) for r in (raw.get("runs") or []) if isinstance(r, dict)]

    raw_scenarios = raw.get("scenarios") if isinstance(raw.get("scenarios"), list) else []
    scenarios: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    for sc in raw_scenarios:
        if not isinstance(sc, dict):
            continue
        sid = str(sc.get("id") or f"scenario-{len(scenarios) + 1}")
        seen_sids.add(sid)
        scenarios.append(
            {
                "id": sid,
                "title": str(sc.get("title") or sid),
                "repo_name": str(sc.get("repo_name") or ""),
                "base_sha": str(sc.get("base_sha") or ""),
                "cutoff_iso": str(sc.get("cutoff_iso") or ""),
                "prompt": str(sc.get("prompt") or ""),
                "ground_truth_commit": str(sc.get("ground_truth_commit") or ""),
                "checks": [
                    {
                        "name": str(c.get("name") or "check"),
                        "command": str(c.get("command") or ""),
                        "required": bool(c.get("required", True)),
                    }
                    for c in (sc.get("checks") or [])
                    if isinstance(c, dict)
                ],
            }
        )
    for r in runs:
        sid = r["scenario_id"] or "default"
        if sid not in seen_sids:
            seen_sids.add(sid)
            scenarios.append(
                {
                    "id": sid,
                    "title": sid,
                    "repo_name": "",
                    "base_sha": "",
                    "cutoff_iso": "",
                    "prompt": "",
                    "ground_truth_commit": "",
                    "checks": [],
                }
            )

    raw_variants = raw.get("variants") if isinstance(raw.get("variants"), list) else []
    variants: list[dict[str, Any]] = []
    seen_vids: set[str] = set()
    for var in raw_variants:
        if not isinstance(var, dict):
            continue
        vid = str(var.get("id") or f"variant-{len(variants) + 1}")
        seen_vids.add(vid)
        variants.append(
            {
                "id": vid,
                "label": str(var.get("label") or vid),
                "adapter": str(var.get("adapter") or ""),
                "model": str(var.get("model") or ""),
                "effort": str(var.get("effort") or ""),
                "is_baseline": bool(var.get("is_baseline", False)),
                "summary": str(var.get("summary") or ""),
            }
        )
    for r in runs:
        vid = r["variant_id"] or "default"
        if vid not in seen_vids:
            seen_vids.add(vid)
            variants.append(
                {
                    "id": vid,
                    "label": vid,
                    "adapter": "",
                    "model": "",
                    "effort": "",
                    "is_baseline": False,
                    "summary": "",
                }
            )

    raw_suite = raw.get("suite") if isinstance(raw.get("suite"), dict) else {}
    total_cost = _as_float(
        raw_suite.get("total_cost_usd"),
        sum(r["cost_usd"] for r in runs),
    )
    total_dur = _as_float(
        raw_suite.get("total_duration_s"),
        sum(r["duration_s"] for r in runs),
    )
    raw_ht = (
        raw_suite.get("host_telemetry")
        if isinstance(raw_suite.get("host_telemetry"), dict)
        else {}
    )
    host_telemetry: dict[str, Any] = {}
    if raw_ht:
        host_telemetry = {
            "platform": str(raw_ht.get("platform") or ""),
            "free_disk_gb": _as_float(raw_ht.get("free_disk_gb"), -1.0),
            "swap_used_gb": _as_float(raw_ht.get("swap_used_gb"), -1.0),
            "swap_total_gb": _as_float(raw_ht.get("swap_total_gb"), -1.0),
            "memory_pressure": _as_int(raw_ht.get("memory_pressure"), 0),
        }

    suite = {
        "name": str(raw_suite.get("name") or "repo-replay Benchmark Report"),
        "description": str(raw_suite.get("description") or ""),
        "generated_at": str(raw_suite.get("generated_at") or ""),
        "tool_version": str(raw_suite.get("tool_version") or "0.1.0"),
        "total_cost_usd": round(total_cost, 6),
        "total_duration_s": round(total_dur, 3),
        "host_telemetry": host_telemetry,
    }

    return {
        "suite": suite,
        "scenarios": scenarios,
        "variants": variants,
        "runs": runs,
    }


_CSS = r"""
:root {
  color-scheme: dark;
  --bg-canvas: #090c12;
  --bg-glow-a: rgba(56, 189, 248, 0.09);
  --bg-glow-b: rgba(129, 140, 248, 0.07);
  --bg-card: #101520;
  --bg-card-alt: #0c1018;
  --bg-elevated: #161d2d;
  --bg-hover: #1b2438;
  --bg-code: #0a0e16;
  --track-bg: #141b2a;
  --border: rgba(148, 163, 184, 0.14);
  --border-strong: rgba(148, 163, 184, 0.28);
  --gridline: rgba(148, 163, 184, 0.11);
  --text-primary: #f1f5f9;
  --text-secondary: #94a3b8;
  --text-muted: #64748b;
  --accent: #38bdf8;
  --accent-contrast: #090c12;
  --accent-soft: rgba(56, 189, 248, 0.14);
  --accent-border: rgba(56, 189, 248, 0.36);
  --indigo: #818cf8;
  --pass: #10b981;
  --pass-soft: rgba(16, 185, 129, 0.13);
  --pass-border: rgba(16, 185, 129, 0.35);
  --fail: #f87171;
  --fail-soft: rgba(248, 113, 113, 0.13);
  --fail-border: rgba(248, 113, 113, 0.35);
  --warn: #f59e0b;
  --warn-soft: rgba(245, 158, 11, 0.14);
  --warn-border: rgba(245, 158, 11, 0.36);
  --abort: #fb923c;
  --abort-soft: rgba(251, 146, 60, 0.14);
  --abort-border: rgba(251, 146, 60, 0.36);
  --diff-add-bg: rgba(16, 185, 129, 0.12);
  --diff-add-fg: #6ee7b7;
  --diff-del-bg: rgba(248, 113, 113, 0.12);
  --diff-del-fg: #fca5a5;
  --diff-hunk-bg: rgba(56, 189, 248, 0.10);
  --diff-hunk-fg: #7dd3fc;
  --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35);
  --shadow-lg: 0 14px 36px rgba(0, 0, 0, 0.55);
  --radius-sm: 6px;
  --radius-md: 10px;
  --radius-lg: 14px;
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", Roboto, Helvetica, Arial, sans-serif;
  --font-mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Monaco, Consolas, "Liberation Mono", monospace;
}

[data-theme="light"] {
  color-scheme: light;
  --bg-canvas: #f5f7fb;
  --bg-glow-a: rgba(14, 165, 233, 0.08);
  --bg-glow-b: rgba(99, 102, 241, 0.06);
  --bg-card: #ffffff;
  --bg-card-alt: #f8fafc;
  --bg-elevated: #f1f5f9;
  --bg-hover: #edf2f8;
  --bg-code: #f8fafc;
  --track-bg: #eef2f7;
  --border: rgba(15, 23, 42, 0.10);
  --border-strong: rgba(15, 23, 42, 0.20);
  --gridline: rgba(15, 23, 42, 0.08);
  --text-primary: #0f172a;
  --text-secondary: #475569;
  --text-muted: #64748b;
  --accent: #0284c7;
  --accent-contrast: #ffffff;
  --accent-soft: rgba(2, 132, 199, 0.10);
  --accent-border: rgba(2, 132, 199, 0.32);
  --indigo: #4f46e5;
  --pass: #059669;
  --pass-soft: rgba(5, 150, 105, 0.10);
  --pass-border: rgba(5, 150, 105, 0.32);
  --fail: #dc2626;
  --fail-soft: rgba(220, 38, 38, 0.10);
  --fail-border: rgba(220, 38, 38, 0.30);
  --warn: #b45309;
  --warn-soft: rgba(217, 119, 6, 0.12);
  --warn-border: rgba(217, 119, 6, 0.34);
  --abort: #c2410c;
  --abort-soft: rgba(234, 88, 12, 0.11);
  --abort-border: rgba(234, 88, 12, 0.32);
  --diff-add-bg: rgba(16, 185, 129, 0.13);
  --diff-add-fg: #047857;
  --diff-del-bg: rgba(239, 68, 68, 0.11);
  --diff-del-fg: #b91c1c;
  --diff-hunk-bg: rgba(2, 132, 199, 0.10);
  --diff-hunk-fg: #0369a1;
  --shadow-sm: 0 1px 3px rgba(15, 23, 42, 0.06);
  --shadow-lg: 0 12px 30px rgba(15, 23, 42, 0.14);
}

*, *::before, *::after { box-sizing: border-box; }

html, body {
  margin: 0;
  padding: 0;
  background-color: var(--bg-canvas);
  color: var(--text-primary);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}

body {
  background-image:
    radial-gradient(900px 420px at 14% -4%, var(--bg-glow-a), transparent 65%),
    radial-gradient(760px 380px at 88% -2%, var(--bg-glow-b), transparent 62%);
  background-repeat: no-repeat;
  min-height: 100vh;
}

.mono {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

.tnum { font-variant-numeric: tabular-nums; }

.container {
  max-width: 1440px;
  margin: 0 auto;
  padding: 20px 24px 64px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

/* Header */
.top-header {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 18px 22px;
  box-shadow: var(--shadow-sm);
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.header-main {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.brand-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.brand-eyebrow {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--text-secondary);
}

.brand-logo {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  color: var(--text-primary);
  font-weight: 700;
}

.version-chip {
  font-family: var(--font-mono);
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg-elevated);
  border: 1px solid var(--border);
  color: var(--text-secondary);
}

.suite-title {
  margin: 0;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.25;
}

.suite-desc {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13.5px;
  max-width: 78ch;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.integrity-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 12px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  cursor: pointer;
  border: 1px solid transparent;
  transition: transform 0.12s ease, opacity 0.12s ease;
}

.integrity-pill:hover { transform: translateY(-1px); }

.integrity-pill.hermetic {
  background: var(--pass-soft);
  color: var(--pass);
  border-color: var(--pass-border);
}

.integrity-pill.warning {
  background: var(--fail-soft);
  color: var(--fail);
  border-color: var(--fail-border);
  animation: pulseWarn 2.4s infinite;
}

.integrity-pill.neutral {
  background: var(--bg-elevated);
  color: var(--text-secondary);
  border-color: var(--border);
}

@keyframes pulseWarn {
  0%, 100% { box-shadow: 0 0 0 0 rgba(248, 113, 113, 0.28); }
  50% { box-shadow: 0 0 0 5px rgba(248, 113, 113, 0); }
}

.btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-elevated);
  color: var(--text-primary);
  font-family: var(--font-sans);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.12s ease, border-color 0.12s ease;
}

.btn:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
}

.btn-sm { padding: 4px 9px; font-size: 12px; }

.btn.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--accent);
}

/* KPI Strip */
.kpi-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.kpi-tile {
  background: var(--bg-card-alt);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 11px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.kpi-label {
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
}

.kpi-value {
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.kpi-sub {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.host-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 2px;
}

.micro-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 5px;
  font-size: 11px;
  font-family: var(--font-mono);
  background: var(--bg-elevated);
  border: 1px solid var(--border);
  color: var(--text-secondary);
}

.micro-pill.ok { color: var(--pass); border-color: var(--pass-border); background: var(--pass-soft); }
.micro-pill.warn { color: var(--warn); border-color: var(--warn-border); background: var(--warn-soft); }
.micro-pill.bad { color: var(--fail); border-color: var(--fail-border); background: var(--fail-soft); }
.micro-pill.abort { color: var(--abort); border-color: var(--abort-border); background: var(--abort-soft); }
.micro-pill.accent { color: var(--accent); border-color: var(--accent-border); background: var(--accent-soft); }

.copy-sha, .file-jump {
  cursor: pointer;
  transition: border-color 0.12s ease, color 0.12s ease;
}

.copy-sha:hover, .file-jump:hover {
  border-color: var(--accent-border);
  color: var(--accent);
}

/* Alert Banner */
.alert-banner {
  background: var(--fail-soft);
  border: 1px solid var(--fail-border);
  border-radius: var(--radius-md);
  padding: 12px 16px;
  color: var(--fail);
  display: flex;
  align-items: flex-start;
  gap: 10px;
  font-size: 13px;
}

.alert-banner strong { color: var(--text-primary); }

/* Scenario Selector + Context */
.scenario-tabs {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.scenario-tab {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 8px 14px;
  border-radius: var(--radius-md);
  background: var(--bg-card);
  border: 1px solid var(--border);
  color: var(--text-secondary);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.12s ease;
}

.scenario-tab:hover {
  border-color: var(--border-strong);
  color: var(--text-primary);
}

.scenario-tab.active {
  background: var(--accent-soft);
  border-color: var(--accent-border);
  color: var(--text-primary);
}

.scenario-context {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  box-shadow: var(--shadow-sm);
}

.scenario-meta-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.scenario-title-block {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.scenario-title-block h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
}

.prompt-box {
  background: var(--bg-card-alt);
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  border-radius: var(--radius-sm);
  padding: 10px 14px;
  font-size: 13px;
  color: var(--text-primary);
  white-space: pre-wrap;
  word-break: break-word;
  position: relative;
}

.prompt-label {
  display: inline-block;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 4px;
}

.prompt-text.clamped {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.checks-preview {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-secondary);
}

/* Cards */
.card {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
}

.card-header {
  padding: 14px 20px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.card-title-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.card-title {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.01em;
  display: flex;
  align-items: center;
  gap: 8px;
}

.card-subtitle {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.card-controls {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.card-body { padding: 16px 20px; }

.select-ctrl {
  background: var(--bg-elevated);
  color: var(--text-primary);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 5px 10px;
  font-family: var(--font-sans);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
}

.select-ctrl:focus {
  outline: none;
  border-color: var(--accent);
}

/* Status Pills & Deltas */
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  border: 1px solid transparent;
  white-space: nowrap;
}

.status-pill .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.status-pass { background: var(--pass-soft); color: var(--pass); border-color: var(--pass-border); }
.status-fail { background: var(--fail-soft); color: var(--fail); border-color: var(--fail-border); }
.status-partial { background: var(--warn-soft); color: var(--warn); border-color: var(--warn-border); }
.status-aborted { background: var(--abort-soft); color: var(--abort); border-color: var(--abort-border); }
.status-contaminated { background: var(--fail-soft); color: var(--fail); border-color: var(--fail-border); }

.delta-pill {
  display: inline-block;
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  margin-left: 6px;
}

.delta-better { background: var(--pass-soft); color: var(--pass); }
.delta-worse { background: var(--fail-soft); color: var(--fail); }
.delta-neutral { background: var(--bg-elevated); color: var(--text-muted); }

/* Scorecard Table */
.table-wrap { overflow-x: auto; }

table.score-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.score-table th {
  text-align: left;
  padding: 10px 14px;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  background: var(--bg-card-alt);
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}

.score-table td {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
}

@media (max-width: 1180px) {
  .score-table th { padding: 8px 8px; font-size: 10.5px; }
  .score-table td { padding: 9px 8px; font-size: 12px; }
}

.score-table tbody tr {
  cursor: pointer;
  transition: background 0.1s ease;
}

.score-table tbody tr:last-child td { border-bottom: none; }
.score-table tbody tr:hover { background: var(--bg-hover); }

.score-table tbody tr.selected {
  background: var(--accent-soft);
}

.score-table tbody tr.selected td:first-child {
  box-shadow: inset 3px 0 0 var(--accent);
}

.variant-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 190px;
}

.variant-name-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: var(--text-primary);
}

.variant-meta {
  font-size: 11.5px;
  color: var(--text-secondary);
  font-family: var(--font-mono);
}

.variant-summary {
  font-size: 11.5px;
  color: var(--text-muted);
  max-width: 34ch;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.cache-bar-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 3px;
}

.cache-bar {
  width: 54px;
  height: 5px;
  border-radius: 999px;
  background: var(--bg-elevated);
  overflow: hidden;
}

.cache-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent), var(--indigo));
}

.friction-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

/* Lane Legend */
.lane-legend {
  padding: 10px 20px;
  background: var(--bg-card-alt);
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.lane-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-card);
  color: var(--text-secondary);
  font-family: var(--font-sans);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.12s ease;
  user-select: none;
}

.lane-pill:hover {
  border-color: var(--border-strong);
  color: var(--text-primary);
}

.lane-pill.zero { opacity: 0.42; }

.lane-pill.active {
  color: var(--text-primary);
  border-color: var(--lane-color, var(--accent));
  background: var(--bg-elevated);
  box-shadow: 0 0 0 1px var(--lane-color, var(--accent));
}

.lane-pill.dimmed { opacity: 0.34; }

.lane-swatch {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  flex-shrink: 0;
}

.lane-count {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--text-muted);
}

/* Swimlane Canvas */
.swimlane-shell {
  display: flex;
  align-items: stretch;
  border-bottom: 1px solid var(--border);
  position: relative;
}

.swimlane-rails {
  width: 272px;
  flex-shrink: 0;
  border-right: 1px solid var(--border);
  background: var(--bg-card-alt);
  display: flex;
  flex-direction: column;
}

.swimlane-rail-header {
  height: 32px;
  padding: 0 14px;
  display: flex;
  align-items: center;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  border-bottom: 1px solid var(--border);
}

.swimlane-rail-row {
  height: 56px;
  padding: 0 14px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 2px;
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  transition: background 0.1s ease;
}

.swimlane-rail-row:last-child { border-bottom: none; }
.swimlane-rail-row:hover { background: var(--bg-hover); }
.swimlane-rail-row.selected {
  background: var(--accent-soft);
  box-shadow: inset 3px 0 0 var(--accent);
}

.rail-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rail-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.rail-meta {
  font-size: 11px;
  font-family: var(--font-mono);
  color: var(--text-secondary);
  display: flex;
  align-items: center;
  gap: 8px;
}

.swimlane-canvas-wrap {
  flex: 1;
  min-width: 0;
  overflow-x: auto;
  background: var(--bg-card);
  position: relative;
}

.swimlane-svg {
  display: block;
  width: 100%;
  min-width: 600px;
  user-select: none;
}

.ev-seg {
  cursor: pointer;
  transition: opacity 0.12s ease, filter 0.12s ease;
}

.ev-seg:hover { filter: brightness(1.18); }

/* Floating Tooltip */
.floating-tooltip {
  position: fixed;
  z-index: 9999;
  pointer-events: none;
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-md);
  padding: 9px 12px;
  box-shadow: var(--shadow-lg);
  max-width: 380px;
  font-size: 12px;
  display: none;
}

.tooltip-top {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
  flex-wrap: wrap;
}

.tooltip-summary {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-primary);
  word-break: break-word;
  margin-bottom: 4px;
}

.tooltip-meta {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-secondary);
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

/* Event Inspector Panel */
.inspector-panel {
  padding: 14px 20px;
  background: var(--bg-card-alt);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.inspector-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.inspector-badges {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}

.inspector-summary {
  background: var(--bg-code);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 9px 12px;
  font-family: var(--font-mono);
  font-size: 12.5px;
  color: var(--text-primary);
  word-break: break-word;
}

.inspector-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(0, 1fr);
  gap: 12px;
}

.detail-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.sub-heading {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.code-pre {
  margin: 0;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-code);
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-primary);
  overflow: auto;
  max-height: 220px;
  white-space: pre-wrap;
  word-break: break-word;
}

.context-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.context-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 9px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card);
  cursor: pointer;
  font-size: 12px;
  transition: background 0.1s ease, border-color 0.1s ease;
  text-align: left;
  color: var(--text-primary);
  width: 100%;
}

.context-row:hover { background: var(--bg-hover); }
.context-row.current {
  background: var(--accent-soft);
  border-color: var(--accent-border);
}

.context-row .ctx-summary {
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-family: var(--font-mono);
  font-size: 11.5px;
}

.inspector-empty {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  color: var(--text-secondary);
  font-size: 13px;
}

.quick-jumps {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* Charts Grid */
.charts-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 18px;
}

.chart-svg {
  display: block;
  width: 100%;
  height: auto;
}

.mix-summary {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.mix-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
  flex-wrap: wrap;
}

.mix-chips {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* Comparer */
.comparer-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 10px 20px;
  background: var(--bg-card-alt);
  border-bottom: 1px solid var(--border);
  flex-wrap: wrap;
}

.compare-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  padding: 16px 20px;
}

.compare-col {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card-alt);
  padding: 14px;
}

.compare-col-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border);
  flex-wrap: wrap;
}

.check-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  overflow: hidden;
}

.check-card summary {
  list-style: none;
  cursor: pointer;
  padding: 9px 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.check-card summary::-webkit-details-marker { display: none; }
.check-card summary:hover { background: var(--bg-hover); }

.check-card-body {
  padding: 10px 12px;
  border-top: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 8px;
  background: var(--bg-card-alt);
}

.fail-list {
  margin: 0;
  padding-left: 16px;
  font-family: var(--font-mono);
  font-size: 11.5px;
}

.behavior-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card);
  font-size: 12.5px;
}

/* Unified Diff */
.file-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.diff-viewer {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-code);
  overflow: auto;
  max-height: 520px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1.5;
}

.diff-line {
  padding: 0 10px;
  white-space: pre;
  min-width: max-content;
}

.diff-file {
  padding: 6px 10px;
  background: var(--bg-elevated);
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
  font-weight: 700;
  color: var(--text-primary);
  position: sticky;
  top: 0;
}

.diff-meta { color: var(--text-muted); }
.diff-hunk { background: var(--diff-hunk-bg); color: var(--diff-hunk-fg); font-weight: 600; }
.diff-add { background: var(--diff-add-bg); color: var(--diff-add-fg); }
.diff-del { background: var(--diff-del-bg); color: var(--diff-del-fg); }
.diff-ctx { color: var(--text-secondary); }

.commit-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-card);
  font-size: 12.5px;
}

.artifact-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.artifact-img {
  max-width: 100%;
  max-height: 280px;
  object-fit: contain;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-code);
}

/* Integrity Drawer */
.integrity-drawer > summary {
  list-style: none;
  cursor: pointer;
}

.integrity-drawer > summary::-webkit-details-marker { display: none; }

.integrity-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}

.integrity-table th {
  text-align: left;
  padding: 9px 14px;
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
  background: var(--bg-card-alt);
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}

.integrity-table td {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}

.integrity-table tbody tr:last-child td { border-bottom: none; }

/* Toast */
.toast {
  position: fixed;
  bottom: 20px;
  right: 20px;
  z-index: 10000;
  padding: 8px 14px;
  border-radius: var(--radius-sm);
  background: var(--bg-elevated);
  border: 1px solid var(--accent-border);
  color: var(--text-primary);
  font-size: 12.5px;
  font-weight: 600;
  box-shadow: var(--shadow-lg);
  opacity: 0;
  transform: translateY(8px);
  pointer-events: none;
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.toast.show { opacity: 1; transform: translateY(0); }

.muted-empty {
  color: var(--text-muted);
  font-size: 12.5px;
  font-style: italic;
  padding: 8px 2px;
}

.footer-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-muted);
  padding-top: 6px;
  flex-wrap: wrap;
  gap: 8px;
}

@media (max-width: 1060px) {
  .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .charts-grid { grid-template-columns: 1fr; }
  .compare-grid { grid-template-columns: 1fr; }
  .inspector-grid { grid-template-columns: 1fr; }
}

@media (max-width: 720px) {
  .container { padding: 12px 12px 48px; }
  .kpi-strip { grid-template-columns: 1fr; }
  .swimlane-rails { width: 155px; }
}

@media print {
  .btn, .select-ctrl, .floating-tooltip, .toast { display: none !important; }
  .card, .top-header, .scenario-context { break-inside: avoid; box-shadow: none; }
}
"""

_JS_TEMPLATE = r"""
"use strict";
(function () {
  const DATA = __REPORT_DATA__;
  const LANES = __LANES__;
  const LANE_META = __LANE_META__;

  const state = {
    scenarioId: (DATA.scenarios[0] && DATA.scenarios[0].id) || "",
    baselineVariantId: "",
    selectedVariantId: "",
    selectedEvent: null, // { variantId, index }
    activeLanes: new Set(),
    axisMode: "shared", // "shared" | "fit"
    laneChartMode: "seconds", // "seconds" | "percent"
    compareA: "",
    compareB: "",
    compareTab: "checks", // "checks" | "diff" | "commits"
    promptExpanded: false,
  };

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtCost(v) {
    const n = Number(v || 0);
    if (!Number.isFinite(n) || n === 0) return "$0.00";
    if (n < 0.01) return "$" + n.toFixed(4);
    if (n < 10) return "$" + n.toFixed(3);
    return "$" + n.toFixed(2);
  }

  function fmtDur(sec) {
    const s = Number(sec || 0);
    if (!Number.isFinite(s) || s <= 0) return "0.0s";
    if (s < 10) return s.toFixed(1) + "s";
    if (s < 60) return s.toFixed(1) + "s";
    const m = Math.floor(s / 60);
    const rem = s - m * 60;
    const remStr = rem < 10 ? "0" + rem.toFixed(0) : rem.toFixed(0);
    return m + "m" + remStr + "s";
  }

  function fmtTick(sec) {
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return m + "m" + (rem < 10 ? "0" + rem : String(rem)) + "s";
  }

  function fmtTokens(n) {
    const v = Number(n || 0);
    if (v >= 1000000) return (v / 1000000).toFixed(2) + "M";
    if (v >= 1000) return (v / 1000).toFixed(1) + "k";
    return String(Math.round(v));
  }

  function fmtPct(ratio) {
    const v = Number(ratio || 0) * 100;
    if (!Number.isFinite(v)) return "0%";
    return Math.round(v) + "%";
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return iso;
      return d.toISOString().replace("T", " ").slice(0, 16) + " UTC";
    } catch (_) {
      return iso;
    }
  }

  function shortSha(sha) {
    if (!sha) return "";
    return String(sha).slice(0, 8);
  }

  function laneInfo(lane) {
    return LANE_META[lane] || { label: lane || "Other", color: "#94a3b8" };
  }

  function statusClass(status) {
    const s = String(status || "fail").toLowerCase();
    if (s === "pass") return "status-pass";
    if (s === "partial") return "status-partial";
    if (s === "aborted") return "status-aborted";
    if (s === "contaminated") return "status-contaminated";
    return "status-fail";
  }

  function statusColorVar(status) {
    const s = String(status || "fail").toLowerCase();
    if (s === "pass") return "var(--pass)";
    if (s === "partial") return "var(--warn)";
    if (s === "aborted") return "var(--abort)";
    return "var(--fail)";
  }

  function deltaBadge(cur, base, lowerIsBetter) {
    const c = Number(cur || 0);
    const b = Number(base || 0);
    if (!Number.isFinite(c) || !Number.isFinite(b)) return "";
    if (b === 0) {
      if (c === 0) return '<span class="delta-pill delta-neutral">0%</span>';
      return '<span class="delta-pill delta-neutral">new</span>';
    }
    const pct = ((c - b) / b) * 100;
    if (Math.abs(pct) < 0.5) {
      return '<span class="delta-pill delta-neutral">0%</span>';
    }
    const sign = pct > 0 ? "+" : "";
    const better = lowerIsBetter ? pct < 0 : pct > 0;
    const cls = better ? "delta-better" : "delta-worse";
    return '<span class="delta-pill ' + cls + '">' + sign + pct.toFixed(0) + "%</span>";
  }

  function getScenario(id) {
    return DATA.scenarios.find(function (s) { return s.id === id; }) || DATA.scenarios[0] || null;
  }

  function getVariant(id) {
    return DATA.variants.find(function (v) { return v.id === id; }) || null;
  }

  function getScenarioRuns(scenarioId) {
    const byVar = new Map();
    for (const r of DATA.runs) {
      if (r.scenario_id === scenarioId) {
        byVar.set(r.variant_id, r);
      }
    }
    const rows = [];
    for (const v of DATA.variants) {
      const r = byVar.get(v.id);
      if (r) rows.push({ variant: v, run: r });
    }
    // Include any runs referencing undeclared variants just in case
    for (const r of DATA.runs) {
      if (r.scenario_id === scenarioId && !rows.some(function (x) { return x.variant.id === r.variant_id; })) {
        rows.push({
          variant: { id: r.variant_id, label: r.variant_id, adapter: "", model: "", effort: "", is_baseline: false, summary: "" },
          run: r,
        });
      }
    }
    return rows;
  }

  function evaluateGlobalIntegrity() {
    let total = 0;
    let withTelemetry = 0;
    const issues = [];
    for (const r of DATA.runs) {
      total++;
      if (r.status === "contaminated") {
        issues.push(r.scenario_id + " / " + r.variant_id + ": run marked contaminated");
      }
      if (r.integrity) {
        withTelemetry++;
        if (r.integrity.source_untouched === false) {
          issues.push(r.scenario_id + " / " + r.variant_id + ": source repository modified (" + (r.integrity.source_detail || "fingerprint mismatch") + ")");
        }
        if (r.integrity.canary_sha && r.integrity.canary_verified_absent === false) {
          issues.push(r.scenario_id + " / " + r.variant_id + ": future canary " + shortSha(r.integrity.canary_sha) + " detected in sandbox");
        }
      }
    }
    if (issues.length > 0) return { state: "warning", issues: issues, total: total, withTelemetry: withTelemetry };
    if (withTelemetry === 0) return { state: "neutral", issues: [], total: total, withTelemetry: 0 };
    return { state: "hermetic", issues: [], total: total, withTelemetry: withTelemetry };
  }

  function syncScenarioDefaults() {
    const rows = getScenarioRuns(state.scenarioId);
    const ids = rows.map(function (x) { return x.variant.id; });
    const explicitBase = rows.find(function (x) { return x.variant.is_baseline; });
    if (!ids.includes(state.baselineVariantId)) {
      state.baselineVariantId = explicitBase ? explicitBase.variant.id : (ids[0] || "");
    }
    if (!ids.includes(state.selectedVariantId)) {
      state.selectedVariantId = state.baselineVariantId || ids[0] || "";
    }
    if (!ids.includes(state.compareA)) {
      state.compareA = state.baselineVariantId || ids[0] || "";
    }
    if (!ids.includes(state.compareB)) {
      const other = rows.find(function (x) { return x.variant.id !== state.compareA && x.run.passed; })
        || rows.find(function (x) { return x.variant.id !== state.compareA; })
        || rows[0];
      state.compareB = other ? other.variant.id : state.compareA;
    }
    if (state.selectedEvent && !ids.includes(state.selectedEvent.variantId)) {
      state.selectedEvent = null;
    }
  }

  // Theme management (dark-first with saved preference)
  function initTheme() {
    let theme = "dark";
    try {
      const saved = window.localStorage.getItem("repo-replay-theme");
      if (saved === "light" || saved === "dark") theme = saved;
    } catch (_) {}
    applyTheme(theme, false);
  }

  function applyTheme(theme, persist) {
    document.documentElement.setAttribute("data-theme", theme);
    if (persist) {
      try { window.localStorage.setItem("repo-replay-theme", theme); } catch (_) {}
    }
    const btn = document.getElementById("theme-toggle");
    if (btn) {
      const isDark = theme === "dark";
      btn.innerHTML = isDark
        ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"></path></svg> Light'
        : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg> Dark';
    }
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () { el.classList.remove("show"); }, 1600);
  }

  function copyText(text, label) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        showToast("Copied " + (label || text));
      }).catch(function () {
        showToast(label || text);
      });
    } else {
      showToast(label || text);
    }
  }

  function renderHeader() {
    const suite = DATA.suite || {};
    const integrity = evaluateGlobalIntegrity();
    const totalRuns = DATA.runs.length;
    const passedRuns = DATA.runs.filter(function (r) { return r.passed; }).length;
    const passPct = totalRuns > 0 ? Math.round((passedRuns / totalRuns) * 100) : 0;

    let intBadgeHtml = "";
    if (integrity.state === "hermetic") {
      intBadgeHtml = '<button type="button" class="integrity-pill hermetic" id="jump-integrity">'
        + '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"></path><path d="m9 12 2 2 4-4"></path></svg>'
        + 'ALL SANDBOXES VERIFIED HERMETIC</button>';
    } else if (integrity.state === "warning") {
      intBadgeHtml = '<button type="button" class="integrity-pill warning" id="jump-integrity">'
        + '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>'
        + 'INTEGRITY WARNING (' + integrity.issues.length + ')</button>';
    } else {
      intBadgeHtml = '<button type="button" class="integrity-pill neutral" id="jump-integrity">INTEGRITY TELEMETRY N/A</button>';
    }

    const ht = suite.host_telemetry || {};
    const hostBits = [];
    if (ht.platform) hostBits.push('<span class="micro-pill">' + esc(ht.platform) + '</span>');
    if (ht.free_disk_gb != null && ht.free_disk_gb >= 0) {
      hostBits.push('<span class="micro-pill">' + ht.free_disk_gb.toFixed(1) + ' GB disk free</span>');
    }
    if (ht.swap_used_gb != null && ht.swap_used_gb >= 0) {
      const swapTxt = ht.swap_total_gb > 0
        ? ht.swap_used_gb.toFixed(1) + "/" + ht.swap_total_gb.toFixed(1) + " GB swap"
        : ht.swap_used_gb.toFixed(1) + " GB swap";
      hostBits.push('<span class="micro-pill">' + esc(swapTxt) + '</span>');
    }
    if (ht.memory_pressure != null && ht.memory_pressure > 0) {
      const p = ht.memory_pressure;
      const pCls = p >= 4 ? "bad" : (p >= 2 ? "warn" : "ok");
      const pLbl = p >= 4 ? "Critical (" + p + ")" : (p >= 2 ? "Warn (" + p + ")" : "Normal (" + p + ")");
      hostBits.push('<span class="micro-pill ' + pCls + '">Mem ' + esc(pLbl) + '</span>');
    }

    const avgCost = totalRuns > 0 ? suite.total_cost_usd / totalRuns : 0;

    let alertHtml = "";
    if (integrity.state === "warning") {
      alertHtml = '<div class="alert-banner">'
        + '<div><strong>Sandbox Integrity Alert:</strong> One or more runs failed hermeticity checks:<ul style="margin:6px 0 0;padding-left:18px">'
        + integrity.issues.map(function (m) { return '<li>' + esc(m) + '</li>'; }).join("")
        + '</ul></div></div>';
    }

    const el = document.getElementById("header-root");
    el.innerHTML =
      '<header class="top-header">'
      + '<div class="header-main">'
      + '  <div class="brand-group">'
      + '    <div class="brand-eyebrow">'
      + '      <span class="brand-logo">'
      + '        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--accent)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
      + '          <path d="M3 12a9 9 0 1 0 3-6.7L3 8"></path><path d="M3 3v5h5"></path><path d="M12 7v5l3 2"></path>'
      + '        </svg>'
      + '        repo-replay'
      + '      </span>'
      + '      <span class="version-chip">v' + esc(suite.tool_version || "0.1.0") + '</span>'
      + '      <span>· ' + esc(fmtDate(suite.generated_at)) + '</span>'
      + '    </div>'
      + '    <h1 class="suite-title">' + esc(suite.name || "repo-replay Benchmark Report") + '</h1>'
      + (suite.description ? '    <p class="suite-desc">' + esc(suite.description) + '</p>' : "")
      + '  </div>'
      + '  <div class="header-actions">'
      + intBadgeHtml
      + '    <button type="button" class="btn" id="theme-toggle" aria-label="Toggle color theme"></button>'
      + '  </div>'
      + '</div>'
      + '<div class="kpi-strip">'
      + '  <div class="kpi-tile">'
      + '    <span class="kpi-label">Suite Pass Rate</span>'
      + '    <div class="kpi-value"><span>' + passedRuns + ' / ' + totalRuns + '</span><span class="micro-pill ' + (passPct === 100 ? "ok" : (passPct > 0 ? "warn" : "bad")) + '">' + passPct + '%</span></div>'
      + '    <span class="kpi-sub">' + DATA.scenarios.length + ' scenario' + (DATA.scenarios.length === 1 ? "" : "s") + ' · ' + DATA.variants.length + ' variant' + (DATA.variants.length === 1 ? "" : "s") + '</span>'
      + '  </div>'
      + '  <div class="kpi-tile">'
      + '    <span class="kpi-label">Total Suite Spend</span>'
      + '    <div class="kpi-value mono">' + esc(fmtCost(suite.total_cost_usd)) + '</div>'
      + '    <span class="kpi-sub mono">Avg ' + esc(fmtCost(avgCost)) + ' / run</span>'
      + '  </div>'
      + '  <div class="kpi-tile">'
      + '    <span class="kpi-label">Total Wall-Clock Time</span>'
      + '    <div class="kpi-value mono">' + esc(fmtDur(suite.total_duration_s)) + '</div>'
      + '    <span class="kpi-sub">' + esc(fmtDate(suite.generated_at)) + '</span>'
      + '  </div>'
      + '  <div class="kpi-tile">'
      + '    <span class="kpi-label">Host Telemetry</span>'
      + '    <div class="host-pills">' + (hostBits.length ? hostBits.join("") : '<span class="micro-pill">No host telemetry</span>') + '</div>'
      + '  </div>'
      + '</div>'
      + alertHtml
      + '</header>';

    applyTheme(document.documentElement.getAttribute("data-theme") || "dark", false);

    const themeBtn = document.getElementById("theme-toggle");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        const cur = document.documentElement.getAttribute("data-theme") || "dark";
        applyTheme(cur === "dark" ? "light" : "dark", true);
        renderSwimlanes();
        renderCharts();
      });
    }
    const jumpInt = document.getElementById("jump-integrity");
    if (jumpInt) {
      jumpInt.addEventListener("click", function () {
        const sec = document.getElementById("integrity-section");
        if (sec) {
          const det = sec.querySelector("details");
          if (det) det.open = true;
          sec.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    }
  }

  function renderScenarioBar() {
    const tabsRoot = document.getElementById("scenario-tabs-root");
    const ctxRoot = document.getElementById("scenario-context-root");

    if (DATA.scenarios.length > 1) {
      tabsRoot.innerHTML = '<div class="scenario-tabs" role="tablist">'
        + DATA.scenarios.map(function (sc) {
            const runs = getScenarioRuns(sc.id);
            const passed = runs.filter(function (x) { return x.run.passed; }).length;
            const active = sc.id === state.scenarioId ? " active" : "";
            return '<button type="button" role="tab" class="scenario-tab' + active + '" data-scenario-id="' + esc(sc.id) + '">'
              + '<span>' + esc(sc.title || sc.id) + '</span>'
              + (sc.repo_name ? '<span class="micro-pill">' + esc(sc.repo_name) + '</span>' : "")
              + '<span class="micro-pill ' + (passed === runs.length && runs.length > 0 ? "ok" : "warn") + '">' + passed + '/' + runs.length + '</span>'
              + '</button>';
          }).join("")
        + '</div>';
    } else {
      tabsRoot.innerHTML = "";
    }

    const sc = getScenario(state.scenarioId);
    if (!sc) {
      ctxRoot.innerHTML = '<div class="scenario-context"><div class="muted-empty">No scenarios recorded in this report.</div></div>';
      return;
    }

    const longPrompt = sc.prompt && sc.prompt.length > 360;
    const checksHtml = (sc.checks && sc.checks.length)
      ? '<div class="checks-preview"><span>Check Gates:</span>'
        + sc.checks.map(function (c) {
            return '<span class="micro-pill' + (c.required ? " accent" : "") + '" title="' + esc(c.command) + '">'
              + esc(c.name) + (c.required ? " · req" : " · opt") + '</span>';
          }).join("")
        + '</div>'
      : "";

    ctxRoot.innerHTML =
      '<section class="scenario-context">'
      + '<div class="scenario-meta-row">'
      + '  <div class="scenario-title-block">'
      + '    <h2>' + esc(sc.title || sc.id) + '</h2>'
      + (sc.repo_name ? '<span class="micro-pill accent">' + esc(sc.repo_name) + '</span>' : "")
      + '  </div>'
      + '  <div class="host-pills">'
      + (sc.base_sha ? '<span class="micro-pill copy-sha" data-copy="' + esc(sc.base_sha) + '" title="Base commit SHA (click to copy): ' + esc(sc.base_sha) + '">base ' + esc(shortSha(sc.base_sha)) + '</span>' : "")
      + (sc.cutoff_iso ? '<span class="micro-pill" title="Time-travel cutoff timestamp">cutoff ' + esc(fmtDate(sc.cutoff_iso)) + '</span>' : "")
      + (sc.ground_truth_commit ? '<span class="micro-pill copy-sha" data-copy="' + esc(sc.ground_truth_commit) + '" title="Ground-truth canary SHA (must be absent from sandbox): ' + esc(sc.ground_truth_commit) + '">canary ' + esc(shortSha(sc.ground_truth_commit)) + '</span>' : "")
      + '  </div>'
      + '</div>'
      + (sc.prompt
          ? '<div class="prompt-box">'
            + '<div class="prompt-label">Task Prompt</div>'
            + '<div class="prompt-text' + (longPrompt && !state.promptExpanded ? " clamped" : "") + '">' + esc(sc.prompt) + '</div>'
            + (longPrompt ? '<button type="button" class="btn btn-sm" id="toggle-prompt" style="margin-top:8px">' + (state.promptExpanded ? "Show less" : "Show full prompt") + '</button>' : "")
            + '</div>'
          : "")
      + checksHtml
      + '</section>';
  }

  function renderScorecard() {
    const root = document.getElementById("scorecard-root");
    const rows = getScenarioRuns(state.scenarioId);
    if (!rows.length) {
      root.innerHTML = '<section class="card"><div class="card-header"><div class="card-title-group"><h3 class="card-title">Executive Scorecard</h3></div></div><div class="card-body"><div class="muted-empty">No runs recorded for this scenario.</div></div></section>';
      return;
    }

    const baseRow = rows.find(function (x) { return x.variant.id === state.baselineVariantId; }) || rows[0];
    const baseCost = baseRow.run.cost_usd;
    const baseDur = baseRow.run.duration_s;

    const baseOpts = rows.map(function (x) {
      const sel = x.variant.id === baseRow.variant.id ? " selected" : "";
      return '<option value="' + esc(x.variant.id) + '"' + sel + '>' + esc(x.variant.label) + (x.variant.is_baseline ? " (declared)" : "") + '</option>';
    }).join("");

    const bodyRows = rows.map(function (item) {
      const v = item.variant;
      const r = item.run;
      const ts = r.trace_summary || {};
      const g = r.grade || {};
      const isBase = v.id === baseRow.variant.id;
      const isSel = v.id === state.selectedVariantId;

      const metaParts = [v.adapter, v.model, v.effort].filter(Boolean);
      const checks = g.checks || [];
      const checksPassed = checks.filter(function (c) { return c.passed; }).length;
      const checksTotal = checks.length;
      const checksCls = checksTotal === 0 ? "" : (checksPassed === checksTotal ? "ok" : (checksPassed > 0 ? "warn" : "bad"));

      const made = (g.commits_made || []).length;
      const pushed = (g.commits_pushed || []).length;

      const fric = [];
      if (ts.fence_blocks > 0) fric.push('<span class="micro-pill abort">' + ts.fence_blocks + ' fence</span>');
      if (ts.thrash_count > 0) fric.push('<span class="micro-pill bad">' + ts.thrash_count + ' thrash</span>');
      if (ts.nudges > 0) fric.push('<span class="micro-pill warn">' + ts.nudges + ' nudge</span>');
      if (ts.compactions > 0) fric.push('<span class="micro-pill">' + ts.compactions + ' compact</span>');
      if (ts.errors > 0) fric.push('<span class="micro-pill bad">' + ts.errors + ' err</span>');
      const fricHtml = fric.length ? fric.join("") : '<span class="micro-pill ok">Clean</span>';

      const cachePct = Math.round(Math.max(0, Math.min(1, Number(ts.cache_hit_ratio || 0))) * 100);
      const forb = (g.forbidden_edits || []).length;

      return '<tr class="' + (isSel ? "selected" : "") + '" data-variant-id="' + esc(v.id) + '">'
        + '<td><div class="variant-cell">'
        + '  <div class="variant-name-row"><span>' + esc(v.label) + '</span>'
        + (v.is_baseline ? '<span class="micro-pill accent">BASE</span>' : (isBase ? '<span class="micro-pill">REF</span>' : ""))
        + '  </div>'
        + (metaParts.length ? '<div class="variant-meta">' + esc(metaParts.join(" · ")) + '</div>' : "")
        + (v.summary ? '<div class="variant-summary" title="' + esc(v.summary) + '">' + esc(v.summary) + '</div>' : "")
        + '</div></td>'
        + '<td>'
        + '  <span class="status-pill ' + statusClass(r.status) + '"><span class="dot"></span>' + esc(r.status.toUpperCase()) + '</span>'
        + (r.aborted_reason ? '<div style="font-size:11px;color:var(--abort);margin-top:3px;max-width:22ch" title="' + esc(r.aborted_reason) + '">' + esc(r.aborted_reason) + '</div>' : "")
        + '</td>'
        + '<td class="mono">'
        + '  <span>' + esc(fmtCost(r.cost_usd)) + '</span>'
        + (isBase ? '<span class="delta-pill delta-neutral">base</span>' : deltaBadge(r.cost_usd, baseCost, true))
        + '</td>'
        + '<td class="mono">'
        + '  <span>' + esc(fmtDur(r.duration_s)) + '</span>'
        + (isBase ? '<span class="delta-pill delta-neutral">base</span>' : deltaBadge(r.duration_s, baseDur, true))
        + '</td>'
        + '<td class="mono">'
        + '  <div>' + (ts.turns || 1) + ' turn' + ((ts.turns || 1) === 1 ? "" : "s") + '</div>'
        + '  <div class="cache-bar-wrap" title="Prompt cache hit ratio: ' + cachePct + '%"><div class="cache-bar"><div class="cache-bar-fill" style="width:' + cachePct + '%"></div></div><span style="font-size:11px;color:var(--text-secondary)">' + cachePct + '%</span></div>'
        + '</td>'
        + '<td class="mono">' + (ts.event_count || r.events.length || 0) + '</td>'
        + '<td class="mono">'
        + '  <span class="micro-pill' + (made > 0 ? " ok" : "") + '">' + made + ' made</span> '
        + '  <span class="micro-pill' + (pushed > 0 ? " accent" : "") + '">' + pushed + ' pushed</span>'
        + '</td>'
        + '<td><div class="friction-pills">' + fricHtml + '</div></td>'
        + '<td class="mono">'
        + (checksTotal > 0
            ? '<span class="micro-pill ' + checksCls + '">' + checksPassed + ' / ' + checksTotal + '</span>'
            : '<span class="micro-pill">—</span>')
        + (forb > 0 ? ' <span class="micro-pill bad" title="Forbidden files edited">' + forb + ' forbidden</span>' : "")
        + '</td>'
        + '</tr>';
    }).join("");

    root.innerHTML =
      '<section class="card">'
      + '<div class="card-header">'
      + '  <div class="card-title-group">'
      + '    <h3 class="card-title">Executive Scorecard</h3>'
      + '    <p class="card-subtitle">Click any variant row to highlight its swimlane and focus its telemetry.</p>'
      + '  </div>'
      + '  <div class="card-controls">'
      + '    <label for="baseline-select" style="font-size:12px;color:var(--text-secondary)">Delta vs:</label>'
      + '    <select id="baseline-select" class="select-ctrl">' + baseOpts + '</select>'
      + '  </div>'
      + '</div>'
      + '<div class="table-wrap">'
      + '  <table class="score-table">'
      + '    <thead><tr>'
      + '      <th>Variant</th><th>Status</th><th>Cost (USD)</th><th>Duration</th>'
      + '      <th>Turns / Cache</th><th>Events</th><th>Commits</th><th>Fence &amp; Thrash</th><th>Checks</th>'
      + '    </tr></thead>'
      + '    <tbody>' + bodyRows + '</tbody>'
      + '  </table>'
      + '</div>'
      + '</section>';
  }

  function niceStep(maxVal, targetTicks) {
    if (maxVal <= 0) return 5;
    const raw = maxVal / Math.max(2, targetTicks);
    const steps = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];
    for (const s of steps) {
      if (s >= raw) return s;
    }
    return Math.ceil(raw / 600) * 600;
  }

  const LANE_Z_PRIORITY = {
    error: 4,
    fence_block: 4,
    nudge: 3,
    compaction: 3,
    test: 2,
    edit: 2,
    git: 2,
  };

  function renderSwimlanes() {
    const root = document.getElementById("swimlanes-root");
    const rows = getScenarioRuns(state.scenarioId);
    if (!rows.length) {
      root.innerHTML = "";
      return;
    }

    // Aggregate lane counts across active scenario
    const laneTotals = {};
    for (const ln of LANES) laneTotals[ln] = 0;
    let maxDur = 0;
    for (const item of rows) {
      const r = item.run;
      maxDur = Math.max(maxDur, r.duration_s || 0);
      for (const ev of r.events) {
        laneTotals[ev.lane] = (laneTotals[ev.lane] || 0) + 1;
        maxDur = Math.max(maxDur, (ev.ts_offset_s || 0) + (ev.duration_s || 0));
      }
    }
    if (maxDur <= 0) maxDur = 10;

    // Preserve any unknown lanes present in events
    const displayLanes = LANES.slice();
    for (const k of Object.keys(laneTotals)) {
      if (!displayLanes.includes(k)) displayLanes.push(k);
    }

    const hasLaneFilter = state.activeLanes.size > 0;
    const legendHtml = displayLanes.map(function (ln) {
      const meta = laneInfo(ln);
      const cnt = laneTotals[ln] || 0;
      const isAct = state.activeLanes.has(ln);
      const cls = "lane-pill"
        + (isAct ? " active" : "")
        + (!isAct && hasLaneFilter ? " dimmed" : "")
        + (!isAct && !hasLaneFilter && cnt === 0 ? " zero" : "");
      return '<button type="button" class="' + cls + '" data-lane="' + esc(ln) + '" style="--lane-color:' + esc(meta.color) + '">'
        + '<span class="lane-swatch" style="background:' + esc(meta.color) + '"></span>'
        + '<span>' + esc(meta.label) + '</span>'
        + '<span class="lane-count">' + cnt + '</span>'
        + '</button>';
    }).join("");

    const railsHtml = '<div class="swimlane-rail-header">Variants (' + rows.length + ')</div>'
      + rows.map(function (item) {
          const v = item.variant;
          const r = item.run;
          const ts = r.trace_summary || {};
          const sel = v.id === state.selectedVariantId ? " selected" : "";
          const warnCount = (ts.fence_blocks || 0) + (ts.thrash_count || 0);
          return '<div class="swimlane-rail-row' + sel + '" data-variant-id="' + esc(v.id) + '">'
            + '<div class="rail-title"><span class="rail-dot" style="background:' + statusColorVar(r.status) + '"></span><span>' + esc(v.label) + '</span></div>'
            + '<div class="rail-meta"><span>' + esc(fmtDur(r.duration_s)) + '</span><span>' + esc(fmtCost(r.cost_usd)) + '</span>'
            + (warnCount > 0 ? '<span style="color:var(--abort)">⚠' + warnCount + '</span>' : "")
            + '</div>'
            + '</div>';
        }).join("");

    root.innerHTML =
      '<section class="card">'
      + '<div class="card-header">'
      + '  <div class="card-title-group">'
      + '    <h3 class="card-title">Synchronized Behavioral Swimlanes</h3>'
      + '    <p class="card-subtitle">'
      + (state.axisMode === "shared"
          ? 'Shared timeline axis 0s → ' + esc(fmtDur(maxDur)) + ' · Hover to preview, click any segment to lock inspector'
          : 'Normalized per-variant width (0% → 100%) · Hover to preview, click any segment to lock inspector')
      + '    </p>'
      + '  </div>'
      + '  <div class="card-controls">'
      + (hasLaneFilter ? '<button type="button" class="btn btn-sm" id="reset-lane-filter">Clear Lane Filter (' + state.activeLanes.size + ')</button>' : "")
      + '    <button type="button" class="btn btn-sm' + (state.axisMode === "shared" ? " active" : "") + '" data-axis-mode="shared">Shared Axis</button>'
      + '    <button type="button" class="btn btn-sm' + (state.axisMode === "fit" ? " active" : "") + '" data-axis-mode="fit">Fit Each</button>'
      + '  </div>'
      + '</div>'
      + '<div class="lane-legend" id="lane-legend">' + legendHtml + '</div>'
      + '<div class="swimlane-shell">'
      + '  <div class="swimlane-rails" id="swimlane-rails">' + railsHtml + '</div>'
      + '  <div class="swimlane-canvas-wrap" id="swimlane-canvas-wrap"></div>'
      + '</div>'
      + '<div class="inspector-panel" id="event-inspector"></div>'
      + '</section>';

    drawSwimlaneSvg(rows, maxDur);
    renderEventInspector(rows);
  }

  function drawSwimlaneSvg(rows, maxDur) {
    const wrap = document.getElementById("swimlane-canvas-wrap");
    if (!wrap) return;

    const measured = wrap.clientWidth || 920;
    const W = Math.max(600, Math.round(measured));
    const AXIS_H = 32;
    const ROW_H = 56;
    const BAR_H = 26;
    const PAD_L = 14;
    const PAD_R = 64;
    const plotW = Math.max(200, W - PAD_L - PAD_R);
    const totalH = AXIS_H + rows.length * ROW_H;
    const MIN_SEG_PX = 6;
    const hasFilter = state.activeLanes.size > 0;

    let svgParts = [];
    svgParts.push('<svg class="swimlane-svg" id="swimlane-svg" width="' + W + '" height="' + totalH + '" viewBox="0 0 ' + W + ' ' + totalH + '">');

    // Axis header background
    svgParts.push('<rect x="0" y="0" width="' + W + '" height="' + AXIS_H + '" fill="var(--bg-card-alt)"></rect>');
    svgParts.push('<line x1="0" y1="' + AXIS_H + '" x2="' + W + '" y2="' + AXIS_H + '" stroke="var(--border)" stroke-width="1"></line>');

    // Gridlines and ticks
    if (state.axisMode === "shared") {
      const step = niceStep(maxDur, Math.floor(plotW / 110));
      for (let t = 0; t <= maxDur + 0.001; t += step) {
        const x = PAD_L + (t / maxDur) * plotW;
        svgParts.push('<line x1="' + x.toFixed(1) + '" y1="' + AXIS_H + '" x2="' + x.toFixed(1) + '" y2="' + totalH + '" stroke="var(--gridline)" stroke-width="1"></line>');
        svgParts.push('<line x1="' + x.toFixed(1) + '" y1="' + (AXIS_H - 5) + '" x2="' + x.toFixed(1) + '" y2="' + AXIS_H + '" stroke="var(--border-strong)" stroke-width="1"></line>');
        svgParts.push('<text x="' + (x + 3).toFixed(1) + '" y="20" fill="var(--text-muted)" font-size="10.5" font-family="var(--font-mono)">' + esc(fmtTick(t)) + '</text>');
      }
    } else {
      for (let pct = 0; pct <= 100; pct += 20) {
        const x = PAD_L + (pct / 100) * plotW;
        svgParts.push('<line x1="' + x.toFixed(1) + '" y1="' + AXIS_H + '" x2="' + x.toFixed(1) + '" y2="' + totalH + '" stroke="var(--gridline)" stroke-width="1"></line>');
        svgParts.push('<text x="' + (x + 3).toFixed(1) + '" y="20" fill="var(--text-muted)" font-size="10.5" font-family="var(--font-mono)">' + pct + '%</text>');
      }
    }

    // Rows
    rows.forEach(function (item, rIdx) {
      const v = item.variant;
      const r = item.run;
      const rowY = AXIS_H + rIdx * ROW_H;
      const barY = rowY + Math.round((ROW_H - BAR_H) / 2);
      const isSelRow = v.id === state.selectedVariantId;
      const rowMax = state.axisMode === "shared"
        ? maxDur
        : Math.max(0.5, r.duration_s || 0, r.events.reduce(function (m, e) { return Math.max(m, e.ts_offset_s + e.duration_s); }, 0));

      function sx(sec) {
        return PAD_L + Math.max(0, Math.min(1, sec / rowMax)) * plotW;
      }

      // Row divider & highlight
      if (isSelRow) {
        svgParts.push('<rect x="0" y="' + rowY + '" width="' + W + '" height="' + ROW_H + '" fill="var(--accent-soft)" opacity="0.45"></rect>');
      }
      if (rIdx < rows.length - 1) {
        svgParts.push('<line x1="0" y1="' + (rowY + ROW_H) + '" x2="' + W + '" y2="' + (rowY + ROW_H) + '" stroke="var(--border)" stroke-width="1"></line>');
      }

      // Track slot background up to run duration
      const endX = Math.max(PAD_L + 8, sx(r.duration_s || rowMax));
      svgParts.push('<rect x="' + PAD_L + '" y="' + (barY - 2) + '" width="' + (endX - PAD_L).toFixed(1) + '" height="' + (BAR_H + 4) + '" rx="5" fill="var(--track-bg)" stroke="' + (isSelRow ? "var(--accent-border)" : "var(--border)") + '" stroke-width="1"></rect>');

      // Thrash loop background brackets
      const loops = (r.trace_summary && r.trace_summary.thrash_loops) || [];
      for (const lp of loops) {
        const lx1 = sx(lp.first_s || 0);
        const lx2 = Math.max(lx1 + 14, sx(lp.last_s || lp.first_s || 0));
        svgParts.push(
          '<rect x="' + lx1.toFixed(1) + '" y="' + (rowY + 5) + '" width="' + (lx2 - lx1).toFixed(1) + '" height="' + (ROW_H - 10) + '" rx="4" fill="var(--fail)" fill-opacity="0.10" stroke="var(--fail)" stroke-opacity="0.45" stroke-dasharray="3 2" stroke-width="1"></rect>'
        );
        if (lx2 - lx1 >= 44) {
          svgParts.push(
            '<text x="' + (lx1 + 4).toFixed(1) + '" y="' + (rowY + 13) + '" fill="var(--fail)" font-size="9" font-weight="700" font-family="var(--font-mono)">THRASH ×' + (lp.count || 2) + '</text>'
          );
        }
      }

      // Order events so critical lanes render on top
      const indexed = r.events.map(function (ev, idx) { return { ev: ev, idx: idx }; });
      indexed.sort(function (a, b) {
        const pa = LANE_Z_PRIORITY[a.ev.lane] || 1;
        const pb = LANE_Z_PRIORITY[b.ev.lane] || 1;
        if (pa !== pb) return pa - pb;
        return a.idx - b.idx;
      });

      for (const entry of indexed) {
        const ev = entry.ev;
        const idx = entry.idx;
        const meta = laneInfo(ev.lane);
        const x1 = sx(ev.ts_offset_s || 0);
        const rawW = sx((ev.ts_offset_s || 0) + Math.max(ev.duration_s || 0, 0)) - x1;
        const segW = Math.max(MIN_SEG_PX, rawW);
        const clampedX = Math.min(x1, PAD_L + plotW - MIN_SEG_PX);
        const clampedW = Math.min(segW, PAD_L + plotW - clampedX);

        const isSelected = state.selectedEvent && state.selectedEvent.variantId === v.id && state.selectedEvent.index === idx;
        const dimmed = hasFilter && !state.activeLanes.has(ev.lane);
        const opacity = dimmed ? "0.14" : "0.95";

        svgParts.push(
          '<g class="ev-seg" data-variant-id="' + esc(v.id) + '" data-ev-idx="' + idx + '" opacity="' + opacity + '">'
          + '<rect x="' + clampedX.toFixed(1) + '" y="' + barY + '" width="' + clampedW.toFixed(1) + '" height="' + BAR_H + '" rx="3" fill="' + esc(meta.color) + '" stroke="' + (isSelected ? "var(--text-primary)" : "var(--track-bg)") + '" stroke-width="' + (isSelected ? "2.2" : "1") + '"></rect>'
          + (!ev.ok && ev.lane !== "error"
              ? '<rect x="' + (clampedX + 0.5).toFixed(1) + '" y="' + (barY + BAR_H - 3.5) + '" width="' + Math.max(2, clampedW - 1).toFixed(1) + '" height="3.5" rx="1" fill="var(--fail)"></rect>'
              : "")
          + '</g>'
        );
      }

      // Run end cap & duration label
      const endColor = statusColorVar(r.status);
      svgParts.push('<line x1="' + endX.toFixed(1) + '" y1="' + (barY - 4) + '" x2="' + endX.toFixed(1) + '" y2="' + (barY + BAR_H + 4) + '" stroke="' + endColor + '" stroke-width="2" stroke-linecap="round"></line>');
      svgParts.push('<text x="' + (endX + 6).toFixed(1) + '" y="' + (barY + 17) + '" fill="' + endColor + '" font-size="11" font-weight="600" font-family="var(--font-mono)">' + esc(fmtDur(r.duration_s)) + '</text>');
    });

    // Interactive crosshair
    svgParts.push('<line id="swim-crosshair" x1="0" y1="' + AXIS_H + '" x2="0" y2="' + totalH + '" stroke="var(--accent)" stroke-width="1" stroke-dasharray="3 3" opacity="0" pointer-events="none"></line>');
    svgParts.push('<g id="swim-crosshair-tag" opacity="0" pointer-events="none"><rect id="swim-ch-bg" x="0" y="5" width="46" height="18" rx="4" fill="var(--accent)"></rect><text id="swim-ch-txt" x="23" y="17.5" text-anchor="middle" fill="var(--accent-contrast)" font-size="10" font-weight="700" font-family="var(--font-mono)">0s</text></g>');
    svgParts.push('</svg>');

    wrap.innerHTML = svgParts.join("");

    const svg = document.getElementById("swimlane-svg");
    if (!svg) return;

    const crosshair = document.getElementById("swim-crosshair");
    const chTag = document.getElementById("swim-crosshair-tag");
    const chBg = document.getElementById("swim-ch-bg");
    const chTxt = document.getElementById("swim-ch-txt");
    const tooltip = document.getElementById("floating-tooltip");

    const runByVariant = new Map(rows.map(function (x) { return [x.variant.id, x]; }));

    svg.addEventListener("mousemove", function (evt) {
      const rect = svg.getBoundingClientRect();
      const relX = evt.clientX - rect.left;
      if (crosshair && relX >= PAD_L && relX <= PAD_L + plotW) {
        crosshair.setAttribute("x1", relX.toFixed(1));
        crosshair.setAttribute("x2", relX.toFixed(1));
        crosshair.setAttribute("opacity", "0.75");
        if (chTag && chBg && chTxt) {
          const frac = (relX - PAD_L) / plotW;
          const lbl = state.axisMode === "shared" ? fmtDur(frac * maxDur) : Math.round(frac * 100) + "%";
          chTxt.textContent = lbl;
          const tw = Math.max(44, lbl.length * 7 + 12);
          const bx = Math.max(2, Math.min(W - tw - 2, relX - tw / 2));
          chBg.setAttribute("x", bx.toFixed(1));
          chBg.setAttribute("width", tw.toFixed(1));
          chTxt.setAttribute("x", (bx + tw / 2).toFixed(1));
          chTag.setAttribute("opacity", "1");
        }
      }

      const seg = evt.target.closest ? evt.target.closest(".ev-seg") : null;
      if (seg && tooltip) {
        const vid = seg.getAttribute("data-variant-id");
        const idx = Number(seg.getAttribute("data-ev-idx"));
        const entry = runByVariant.get(vid);
        const ev = entry && entry.run.events[idx];
        if (ev) {
          const meta = laneInfo(ev.lane);
          const statusHtml = ev.ok
            ? '<span class="micro-pill ok">OK</span>'
            : '<span class="micro-pill bad">FAIL</span>';
          tooltip.innerHTML =
            '<div class="tooltip-top">'
            + '<span class="lane-swatch" style="background:' + esc(meta.color) + '"></span>'
            + '<strong>' + esc(entry.variant.label) + '</strong>'
            + '<span class="micro-pill">+' + esc(ev.ts_offset_s.toFixed(1)) + 's · ' + esc(ev.duration_s.toFixed(1)) + 's</span>'
            + statusHtml
            + '</div>'
            + '<div class="tooltip-summary">' + esc(ev.lane) + (ev.tool ? " · " + esc(ev.tool) : "") + (ev.summary ? " — " + esc(ev.summary) : "") + '</div>'
            + '<div class="tooltip-meta">'
            + '<span>Turn ' + ev.turn + '</span>'
            + (ev.cost_usd > 0 ? '<span>' + esc(fmtCost(ev.cost_usd)) + '</span>' : "")
            + ((ev.tokens_in || ev.tokens_out || ev.cache_read_tokens)
                ? '<span>' + esc(fmtTokens(ev.tokens_in)) + ' in · ' + esc(fmtTokens(ev.cache_read_tokens)) + ' cache · ' + esc(fmtTokens(ev.tokens_out)) + ' out</span>'
                : "")
            + '</div>';
          positionTooltip(tooltip, evt.clientX, evt.clientY);
          return;
        }
      }
      if (tooltip) tooltip.style.display = "none";
    });

    svg.addEventListener("mouseleave", function () {
      if (crosshair) crosshair.setAttribute("opacity", "0");
      if (chTag) chTag.setAttribute("opacity", "0");
      if (tooltip) tooltip.style.display = "none";
    });

    svg.addEventListener("click", function (evt) {
      const seg = evt.target.closest ? evt.target.closest(".ev-seg") : null;
      if (!seg) return;
      const vid = seg.getAttribute("data-variant-id");
      const idx = Number(seg.getAttribute("data-ev-idx"));
      state.selectedVariantId = vid;
      state.selectedEvent = { variantId: vid, index: idx };
      renderScorecard();
      renderSwimlanes();
    });
  }

  function positionTooltip(el, x, y) {
    el.style.display = "block";
    const pad = 14;
    const rect = el.getBoundingClientRect();
    let left = x + pad;
    let top = y + pad;
    if (left + rect.width > window.innerWidth - 10) {
      left = Math.max(10, x - rect.width - pad);
    }
    if (top + rect.height > window.innerHeight - 10) {
      top = Math.max(10, y - rect.height - pad);
    }
    el.style.left = left + "px";
    el.style.top = top + "px";
  }

  function renderEventInspector(rows) {
    const panel = document.getElementById("event-inspector");
    if (!panel) return;

    const focusRow = rows.find(function (x) { return x.variant.id === state.selectedVariantId; }) || rows[0];
    if (!focusRow) {
      panel.innerHTML = "";
      return;
    }

    if (state.selectedEvent) {
      const entry = rows.find(function (x) { return x.variant.id === state.selectedEvent.variantId; });
      const idx = state.selectedEvent.index;
      const ev = entry && entry.run.events[idx];
      if (entry && ev) {
        const meta = laneInfo(ev.lane);
        const events = entry.run.events;
        const startCtx = Math.max(0, idx - 2);
        const endCtx = Math.min(events.length - 1, idx + 2);
        const ctxRows = [];
        for (let i = startCtx; i <= endCtx; i++) {
          const ce = events[i];
          const cm = laneInfo(ce.lane);
          ctxRows.push(
            '<button type="button" class="context-row' + (i === idx ? " current" : "") + '" data-ctx-vid="' + esc(entry.variant.id) + '" data-ctx-idx="' + i + '">'
            + '<span class="lane-swatch" style="background:' + esc(cm.color) + '"></span>'
            + '<span class="mono" style="font-size:11px;color:var(--text-muted);width:54px;flex-shrink:0">+' + ce.ts_offset_s.toFixed(1) + 's</span>'
            + '<span class="micro-pill" style="flex-shrink:0">' + esc(ce.lane) + '</span>'
            + '<span class="ctx-summary">' + esc(ce.summary || ce.tool || ce.lane) + '</span>'
            + (!ce.ok ? '<span class="micro-pill bad" style="flex-shrink:0">FAIL</span>' : "")
            + '</button>'
          );
        }

        panel.innerHTML =
          '<div class="inspector-header">'
          + '  <div class="inspector-badges">'
          + '    <strong>' + esc(entry.variant.label) + '</strong>'
          + '    <span class="micro-pill" style="border-color:' + esc(meta.color) + ';color:var(--text-primary)"><span class="lane-swatch" style="background:' + esc(meta.color) + '"></span>' + esc(meta.label) + '</span>'
          + (ev.tool ? '<span class="micro-pill">' + esc(ev.tool) + '</span>' : "")
          + '    <span class="micro-pill ' + (ev.ok ? "ok" : "bad") + '">' + (ev.ok ? "OK" : "FAIL") + '</span>'
          + '    <span class="micro-pill">+' + ev.ts_offset_s.toFixed(2) + 's · dur ' + ev.duration_s.toFixed(2) + 's · Turn ' + ev.turn + '</span>'
          + (ev.cost_usd > 0 ? '<span class="micro-pill">' + esc(fmtCost(ev.cost_usd)) + '</span>' : "")
          + ((ev.tokens_in || ev.tokens_out || ev.cache_read_tokens)
              ? '<span class="micro-pill">' + esc(fmtTokens(ev.tokens_in)) + ' in / ' + esc(fmtTokens(ev.cache_read_tokens)) + ' cache / ' + esc(fmtTokens(ev.tokens_out)) + ' out</span>'
              : "")
          + '  </div>'
          + '  <div class="card-controls">'
          + '    <span class="mono" style="font-size:11.5px;color:var(--text-muted)">Event ' + (idx + 1) + ' / ' + events.length + '</span>'
          + '    <button type="button" class="btn btn-sm" id="ev-prev"' + (idx <= 0 ? " disabled" : "") + '>← Prev</button>'
          + '    <button type="button" class="btn btn-sm" id="ev-next"' + (idx >= events.length - 1 ? " disabled" : "") + '>Next →</button>'
          + '    <button type="button" class="btn btn-sm" id="ev-clear">Close</button>'
          + '  </div>'
          + '</div>'
          + '<div class="inspector-summary">' + esc(ev.summary || "(no summary)") + '</div>'
          + '<div class="inspector-grid">'
          + '  <div class="detail-block">'
          + '    <div class="sub-heading"><span>Event Detail / Output</span>'
          + (ev.detail ? '<button type="button" class="btn btn-sm" id="copy-ev-detail">Copy</button>' : "")
          + '    </div>'
          + (ev.detail
              ? '<pre class="code-pre">' + esc(ev.detail) + '</pre>'
              : '<div class="muted-empty">No verbose detail captured for this event.</div>')
          + '  </div>'
          + '  <div class="detail-block">'
          + '    <div class="sub-heading"><span>Surrounding Timeline Context</span></div>'
          + '    <div class="context-list">' + ctxRows.join("") + '</div>'
          + '  </div>'
          + '</div>';
        return;
      }
    }

    // Default unfocused state with smart quick-jump pills
    const evs = focusRow.run.events || [];
    const jumpPills = [];
    const firstErr = evs.findIndex(function (e) { return !e.ok || e.lane === "error"; });
    const firstFence = evs.findIndex(function (e) { return e.lane === "fence_block"; });
    const firstNudge = evs.findIndex(function (e) { return e.lane === "nudge"; });
    const firstEdit = evs.findIndex(function (e) { return e.lane === "edit"; });
    if (firstFence >= 0) jumpPills.push({ label: "First Fence Block", idx: firstFence, cls: "abort" });
    if (firstErr >= 0) jumpPills.push({ label: "First Error / Failure", idx: firstErr, cls: "bad" });
    if (firstNudge >= 0) jumpPills.push({ label: "First Auto-Nudge", idx: firstNudge, cls: "warn" });
    if (firstEdit >= 0) jumpPills.push({ label: "First Edit", idx: firstEdit, cls: "ok" });
    if (evs.length > 0 && jumpPills.length === 0) jumpPills.push({ label: "Inspect First Event", idx: 0, cls: "accent" });

    const thrashHtml = ((focusRow.run.trace_summary && focusRow.run.trace_summary.thrash_loops) || []).map(function (lp) {
      return '<span class="micro-pill bad" title="+' + lp.first_s + 's to +' + lp.last_s + 's">'
        + 'Thrash (' + lp.count + '×): ' + esc(lp.signature) + '</span>';
    }).join(" ");

    panel.innerHTML =
      '<div class="inspector-empty">'
      + '  <div><strong>Event Inspector (' + esc(focusRow.variant.label) + '):</strong> Click any timeline segment above to inspect full output, tokens, and surrounding context.</div>'
      + '  <div class="quick-jumps">'
      + jumpPills.map(function (j) {
          return '<button type="button" class="btn btn-sm" data-jump-vid="' + esc(focusRow.variant.id) + '" data-jump-idx="' + j.idx + '">' + esc(j.label) + '</button>';
        }).join("")
      + '  </div>'
      + '</div>'
      + (thrashHtml ? '<div class="friction-pills">' + thrashHtml + '</div>' : "");
  }

  function renderCharts() {
    const root = document.getElementById("charts-root");
    const rows = getScenarioRuns(state.scenarioId);
    if (!rows.length) {
      root.innerHTML = "";
      return;
    }

    const baseRow = rows.find(function (x) { return x.variant.id === state.baselineVariantId; }) || rows[0];
    const maxCost = Math.max(0.0001, ...rows.map(function (x) { return x.run.cost_usd || 0; }));

    // 1. Cost & Cache Efficiency inline SVG
    const W = 540;
    const ROW_H = 66;
    const PAD_X = 6;
    const BAR_W = W - PAD_X * 2 - 110;
    const costSvgH = rows.length * ROW_H + 10;
    let costParts = ['<svg class="chart-svg" viewBox="0 0 ' + W + ' ' + costSvgH + '">'];

    rows.forEach(function (item, idx) {
      const v = item.variant;
      const r = item.run;
      const ts = r.trace_summary || {};
      const y = idx * ROW_H + 6;
      const costW = Math.max(4, ((r.cost_usd || 0) / maxCost) * BAR_W);
      const cacheRatio = Math.max(0, Math.min(1, Number(ts.cache_hit_ratio || 0)));
      const cacheW = Math.max(2, cacheRatio * BAR_W);
      const barCol = r.passed ? "var(--pass)" : (r.status === "aborted" ? "var(--abort)" : "var(--fail)");

      let deltaTxt = "";
      if (v.id === baseRow.variant.id) {
        deltaTxt = "base";
      } else if (baseRow.run.cost_usd > 0) {
        const pct = ((r.cost_usd - baseRow.run.cost_usd) / baseRow.run.cost_usd) * 100;
        deltaTxt = (pct >= 0 ? "+" : "") + pct.toFixed(0) + "%";
      }

      costParts.push('<text x="' + PAD_X + '" y="' + (y + 12) + '" fill="var(--text-primary)" font-size="12" font-weight="600">' + esc(v.label) + '</text>');
      costParts.push('<text x="' + (W - PAD_X) + '" y="' + (y + 12) + '" text-anchor="end" fill="var(--text-secondary)" font-size="11" font-family="var(--font-mono)">'
        + esc(fmtTokens(ts.tokens_in)) + ' in · ' + esc(fmtTokens(ts.cache_read_tokens)) + ' cache · ' + esc(fmtTokens(ts.tokens_out)) + ' out</text>');

      // Cost bar track + fill
      costParts.push('<rect x="' + PAD_X + '" y="' + (y + 19) + '" width="' + BAR_W + '" height="14" rx="4" fill="var(--track-bg)"></rect>');
      costParts.push('<rect x="' + PAD_X + '" y="' + (y + 19) + '" width="' + costW.toFixed(1) + '" height="14" rx="4" fill="' + barCol + '" opacity="0.88"></rect>');
      costParts.push('<text x="' + (PAD_X + BAR_W + 8) + '" y="' + (y + 30) + '" fill="var(--text-primary)" font-size="11.5" font-weight="600" font-family="var(--font-mono)">' + esc(fmtCost(r.cost_usd)) + (deltaTxt ? " (" + esc(deltaTxt) + ")" : "") + '</text>');

      // Cache bar track + fill
      costParts.push('<rect x="' + PAD_X + '" y="' + (y + 38) + '" width="' + BAR_W + '" height="8" rx="3" fill="var(--track-bg)"></rect>');
      costParts.push('<rect x="' + PAD_X + '" y="' + (y + 38) + '" width="' + cacheW.toFixed(1) + '" height="8" rx="3" fill="var(--accent)" opacity="0.82"></rect>');
      costParts.push('<text x="' + (PAD_X + BAR_W + 8) + '" y="' + (y + 45.5) + '" fill="var(--text-secondary)" font-size="10.5" font-family="var(--font-mono)">' + Math.round(cacheRatio * 100) + '% cache</text>');
    });
    costParts.push('</svg>');

    // 2. Time by Behavioral Lane inline SVG
    const laneTotalsPerRow = rows.map(function (item) {
      const ls = (item.run.trace_summary && item.run.trace_summary.lane_seconds) || {};
      let sum = 0;
      for (const k of Object.keys(ls)) sum += Math.max(0, Number(ls[k] || 0));
      return { item: item, ls: ls, sum: sum };
    });
    const maxLaneSec = Math.max(0.1, ...laneTotalsPerRow.map(function (x) { return x.sum; }));

    const L_ROW_H = 52;
    const L_BAR_W = W - PAD_X * 2 - 74;
    const laneSvgH = rows.length * L_ROW_H + 10;
    let laneParts = ['<svg class="chart-svg" id="lane-chart-svg" viewBox="0 0 ' + W + ' ' + laneSvgH + '">'];

    const mixRows = [];
    laneTotalsPerRow.forEach(function (entry, idx) {
      const v = entry.item.variant;
      const ls = entry.ls;
      const sum = entry.sum;
      const y = idx * L_ROW_H + 6;
      const denom = state.laneChartMode === "percent" ? Math.max(0.0001, sum) : maxLaneSec;

      laneParts.push('<text x="' + PAD_X + '" y="' + (y + 12) + '" fill="var(--text-primary)" font-size="12" font-weight="600">' + esc(v.label) + '</text>');
      laneParts.push('<rect x="' + PAD_X + '" y="' + (y + 19) + '" width="' + L_BAR_W + '" height="18" rx="4" fill="var(--track-bg)"></rect>');

      let curX = PAD_X;
      const orderedLanes = LANES.slice();
      for (const k of Object.keys(ls)) {
        if (!orderedLanes.includes(k)) orderedLanes.push(k);
      }

      if (sum <= 0) {
        laneParts.push('<text x="' + (PAD_X + 8) + '" y="' + (y + 32) + '" fill="var(--text-muted)" font-size="10.5" font-family="var(--font-mono)">No timed lane durations</text>');
      } else {
        for (const ln of orderedLanes) {
          const sec = Math.max(0, Number(ls[ln] || 0));
          if (sec <= 0) continue;
          const w = (sec / denom) * L_BAR_W;
          if (w < 0.8) continue;
          const pct = sum > 0 ? (sec / sum) * 100 : 0;
          const meta = laneInfo(ln);
          laneParts.push(
            '<rect class="lane-bar-seg" x="' + curX.toFixed(1) + '" y="' + (y + 19) + '" width="' + Math.max(1.5, w).toFixed(1) + '" height="18" rx="2" fill="' + esc(meta.color) + '" stroke="var(--bg-card)" stroke-width="0.8" '
            + 'data-tip="' + esc(v.label + " · " + meta.label + ": " + fmtDur(sec) + " (" + pct.toFixed(1) + "%)") + '"></rect>'
          );
          curX += w;
        }
      }

      const rightLbl = state.laneChartMode === "percent" ? "100%" : fmtDur(sum);
      laneParts.push('<text x="' + (PAD_X + L_BAR_W + 8) + '" y="' + (y + 32) + '" fill="var(--text-secondary)" font-size="11.5" font-family="var(--font-mono)">' + esc(rightLbl) + '</text>');

      // Productive vs Exploration vs Friction summary
      const prod = (ls.edit || 0) + (ls.test || 0) + (ls.git || 0);
      const expl = (ls.read || 0) + (ls.search || 0) + (ls.mcp || 0);
      const fric = (ls.error || 0) + (ls.fence_block || 0) + (ls.nudge || 0) + (ls.compaction || 0);
      const pPct = sum > 0 ? Math.round((prod / sum) * 100) : 0;
      const ePct = sum > 0 ? Math.round((expl / sum) * 100) : 0;
      const fPct = sum > 0 ? Math.round((fric / sum) * 100) : 0;
      mixRows.push(
        '<div class="mix-row">'
        + '<span style="font-weight:600">' + esc(v.label) + '</span>'
        + '<div class="mix-chips">'
        + '<span class="micro-pill ok">Build/Edit/Git ' + pPct + '%</span>'
        + '<span class="micro-pill accent">Read/Search/MCP ' + ePct + '%</span>'
        + '<span class="micro-pill' + (fPct > 0 ? " bad" : "") + '">Friction ' + fPct + '%</span>'
        + '</div></div>'
      );
    });
    laneParts.push('</svg>');

    root.innerHTML =
      '<div class="charts-grid">'
      + '  <section class="card">'
      + '    <div class="card-header">'
      + '      <div class="card-title-group"><h3 class="card-title">Cost &amp; Prompt Cache Efficiency</h3><p class="card-subtitle">Total USD spend (top bar) and prompt cache hit ratio (bottom bar)</p></div>'
      + '    </div>'
      + '    <div class="card-body">' + costParts.join("") + '</div>'
      + '  </section>'
      + '  <section class="card">'
      + '    <div class="card-header">'
      + '      <div class="card-title-group"><h3 class="card-title">Time by Behavioral Lane</h3><p class="card-subtitle">Where each variant spent its active execution time</p></div>'
      + '      <div class="card-controls">'
      + '        <button type="button" class="btn btn-sm' + (state.laneChartMode === "seconds" ? " active" : "") + '" data-lane-chart="seconds">Seconds</button>'
      + '        <button type="button" class="btn btn-sm' + (state.laneChartMode === "percent" ? " active" : "") + '" data-lane-chart="percent">100% Share</button>'
      + '      </div>'
      + '    </div>'
      + '    <div class="card-body">'
      + laneParts.join("")
      + '      <div class="mix-summary">' + mixRows.join("") + '</div>'
      + '    </div>'
      + '  </section>'
      + '</div>';

    // Hover tooltips for lane stacked bars
    const laneSvg = document.getElementById("lane-chart-svg");
    const tooltip = document.getElementById("floating-tooltip");
    if (laneSvg && tooltip) {
      laneSvg.addEventListener("mousemove", function (evt) {
        const seg = evt.target.closest ? evt.target.closest(".lane-bar-seg") : null;
        if (seg) {
          tooltip.innerHTML = '<div class="tooltip-summary" style="margin:0">' + esc(seg.getAttribute("data-tip")) + '</div>';
          positionTooltip(tooltip, evt.clientX, evt.clientY);
        } else {
          tooltip.style.display = "none";
        }
      });
      laneSvg.addEventListener("mouseleave", function () { tooltip.style.display = "none"; });
    }
  }

  function renderDiffHtml(diffText, panePrefix) {
    if (!diffText || !diffText.trim()) {
      return '<div class="muted-empty">No diff changes in working tree.</div>';
    }
    const lines = diffText.split(/\r?\n/);
    let fileCounter = 0;
    const out = ['<div class="diff-viewer" data-diff-pane="' + esc(panePrefix) + '">'];
    for (const line of lines) {
      if (line.startsWith("diff --git ")) {
        const anchor = panePrefix + "-f-" + (fileCounter++);
        out.push('<div class="diff-line diff-file" id="' + esc(anchor) + '" data-diff-header="' + esc(line) + '">' + esc(line) + '</div>');
      } else if (line.startsWith("@@")) {
        out.push('<div class="diff-line diff-hunk">' + esc(line) + '</div>');
      } else if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("index ") || line.startsWith("new file ") || line.startsWith("deleted file ")) {
        out.push('<div class="diff-line diff-meta">' + esc(line) + '</div>');
      } else if (line.startsWith("+")) {
        out.push('<div class="diff-line diff-add">' + esc(line) + '</div>');
      } else if (line.startsWith("-")) {
        out.push('<div class="diff-line diff-del">' + esc(line) + '</div>');
      } else {
        out.push('<div class="diff-line diff-ctx">' + esc(line || " ") + '</div>');
      }
    }
    out.push('</div>');
    return out.join("");
  }

  function renderSafeArtifact(art) {
    const mt = String(art.media_type || "text/plain").toLowerCase();
    const content = String(art.content || "");
    const safeRaster = /^image\/(png|jpeg|jpg|gif|webp)$/.test(mt);
    let bodyHtml = "";
    if (safeRaster && content) {
      const trimmed = content.trim();
      const isDataUri = /^data:image\/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$/.test(trimmed);
      const isRawB64 = /^[A-Za-z0-9+/=\s]+$/.test(trimmed) && trimmed.length > 16;
      if (isDataUri) {
        bodyHtml = '<img class="artifact-img" src="' + esc(trimmed) + '" alt="' + esc(art.name) + '">';
      } else if (isRawB64) {
        bodyHtml = '<img class="artifact-img" src="data:' + esc(mt) + ';base64,' + esc(trimmed) + '" alt="' + esc(art.name) + '">';
      } else {
        bodyHtml = '<pre class="code-pre">' + esc(content) + '</pre>';
      }
    } else {
      bodyHtml = '<pre class="code-pre">' + esc(content || "(empty artifact)") + '</pre>';
    }
    return '<div class="artifact-card">'
      + '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px">'
      + '<strong>' + esc(art.name) + '</strong>'
      + '<span class="micro-pill">' + esc(art.media_type) + '</span>'
      + '</div>'
      + bodyHtml
      + '</div>';
  }

  function renderCompareColumn(entry, panePrefix) {
    const v = entry.variant;
    const r = entry.run;
    const g = r.grade || {};
    const ds = g.diff_stat || { files: 0, insertions: 0, deletions: 0 };

    const head = '<div class="compare-col-head">'
      + '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">'
      + '  <strong>' + esc(v.label) + '</strong>'
      + '  <span class="status-pill ' + statusClass(r.status) + '"><span class="dot"></span>' + esc(r.status.toUpperCase()) + '</span>'
      + '</div>'
      + '<div class="host-pills">'
      + '  <span class="micro-pill">' + esc(fmtCost(r.cost_usd)) + '</span>'
      + '  <span class="micro-pill">' + esc(fmtDur(r.duration_s)) + '</span>'
      + '  <span class="micro-pill ok">+' + ds.insertions + '</span>'
      + '  <span class="micro-pill bad">-' + ds.deletions + '</span>'
      + '</div>'
      + '</div>';

    if (state.compareTab === "checks") {
      const parts = [head];

      if (g.forbidden_edits && g.forbidden_edits.length) {
        parts.push(
          '<div class="alert-banner" style="padding:9px 12px;font-size:12px">'
          + '<div><strong>Forbidden Edits Detected:</strong> ' + g.forbidden_edits.map(esc).join(", ") + '</div></div>'
        );
      }
      if (g.failure_reasons && g.failure_reasons.length) {
        parts.push(
          '<div style="padding:9px 12px;border-radius:var(--radius-sm);background:var(--fail-soft);border:1px solid var(--fail-border);font-size:12px">'
          + '<strong style="color:var(--fail)">Failure Reasons:</strong>'
          + '<ul class="fail-list" style="margin-top:4px">'
          + g.failure_reasons.map(function (fr) { return '<li>' + esc(fr) + '</li>'; }).join("")
          + '</ul></div>'
        );
      }

      const checks = g.checks || [];
      parts.push('<div class="sub-heading"><span>Check Gates (' + checks.filter(function (c) { return c.passed; }).length + '/' + checks.length + ')</span></div>');
      if (!checks.length) {
        parts.push('<div class="muted-empty">No post-run checks recorded.</div>');
      } else {
        for (const ch of checks) {
          const badges = [];
          if (ch.fixed_failures && ch.fixed_failures.length) {
            badges.push('<span class="micro-pill ok">✓ ' + ch.fixed_failures.length + ' fixed</span>');
          }
          if (ch.new_failures && ch.new_failures.length) {
            badges.push('<span class="micro-pill bad">✕ ' + ch.new_failures.length + ' new</span>');
          }
          if (ch.baseline_failures && ch.baseline_failures.length) {
            badges.push('<span class="micro-pill">◦ ' + ch.baseline_failures.length + ' inherited</span>');
          }
          if ((!ch.baseline_failures || !ch.baseline_failures.length) && ch.run_failures && ch.run_failures.length) {
            badges.push('<span class="micro-pill bad">' + ch.run_failures.length + ' failed</span>');
          }

          const openByDefault = !ch.passed || (ch.new_failures && ch.new_failures.length > 0);
          let body = [];
          if (ch.fixed_failures && ch.fixed_failures.length) {
            body.push('<div><div class="sub-heading" style="color:var(--pass)">Fixed Inherited Failures</div><ul class="fail-list">' + ch.fixed_failures.map(function (x) { return '<li style="color:var(--pass)">' + esc(x) + '</li>'; }).join("") + '</ul></div>');
          }
          if (ch.new_failures && ch.new_failures.length) {
            body.push('<div><div class="sub-heading" style="color:var(--fail)">New Regressions</div><ul class="fail-list">' + ch.new_failures.map(function (x) { return '<li style="color:var(--fail)">' + esc(x) + '</li>'; }).join("") + '</ul></div>');
          }
          if (ch.baseline_failures && ch.baseline_failures.length) {
            body.push('<div><div class="sub-heading">Baseline (Pre-existing) Failures</div><ul class="fail-list">' + ch.baseline_failures.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join("") + '</ul></div>');
          }
          if (ch.run_failures && ch.run_failures.length) {
            body.push('<div><div class="sub-heading">Run Failures</div><ul class="fail-list">' + ch.run_failures.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join("") + '</ul></div>');
          }
          if (ch.stdout) {
            body.push('<div><div class="sub-heading">stdout</div><pre class="code-pre">' + esc(ch.stdout) + '</pre></div>');
          }
          if (ch.stderr) {
            body.push('<div><div class="sub-heading" style="color:var(--fail)">stderr</div><pre class="code-pre">' + esc(ch.stderr) + '</pre></div>');
          }
          if (!body.length) {
            body.push('<div class="muted-empty">No stdout/stderr captured.</div>');
          }

          parts.push(
            '<details class="check-card"' + (openByDefault ? " open" : "") + '>'
            + '<summary>'
            + '  <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">'
            + '    <span class="status-pill ' + (ch.passed ? "status-pass" : "status-fail") + '">' + (ch.passed ? "PASS" : "FAIL") + '</span>'
            + '    <strong>' + esc(ch.name) + '</strong>'
            + badges.join("")
            + '  </div>'
            + '  <div class="host-pills">'
            + '    <span class="micro-pill">exit ' + ch.exit_code + '</span>'
            + '    <span class="micro-pill">' + esc(fmtDur(ch.duration_s)) + '</span>'
            + '  </div>'
            + '</summary>'
            + '<div class="check-card-body">' + body.join("") + '</div>'
            + '</details>'
          );
        }
      }

      const behaviors = g.behavior_results || [];
      if (behaviors.length) {
        parts.push('<div class="sub-heading" style="margin-top:4px"><span>Behavioral Assertions (' + behaviors.filter(function (b) { return b.passed; }).length + '/' + behaviors.length + ')</span></div>');
        for (const b of behaviors) {
          parts.push(
            '<div class="behavior-row">'
            + '<div><strong>' + esc(b.name) + '</strong>'
            + (b.detail ? '<div style="font-size:11.5px;color:var(--text-secondary);margin-top:2px">' + esc(b.detail) + '</div>' : "")
            + '</div>'
            + '<span class="micro-pill ' + (b.passed ? "ok" : "bad") + '">' + (b.passed ? "PASS" : "FAIL") + '</span>'
            + '</div>'
          );
        }
      }

      return '<div class="compare-col">' + parts.join("") + '</div>';
    }

    if (state.compareTab === "diff") {
      const files = g.changed_files || [];
      const filesHtml = files.length
        ? '<div class="file-pills">' + files.map(function (f) {
            return '<button type="button" class="micro-pill file-jump" data-jump-diff-pane="' + esc(panePrefix) + '" data-jump-diff-file="' + esc(f) + '" title="Jump to ' + esc(f) + '">' + esc(f) + '</button>';
          }).join("") + '</div>'
        : "";
      return '<div class="compare-col">' + head + filesHtml + renderDiffHtml(g.diff_text, panePrefix) + '</div>';
    }

    // Commits & Artifacts tab
    const pushedSet = new Set((g.commits_pushed || []).map(function (c) { return c.sha; }));
    const madeList = g.commits_made || [];
    const pushedOnly = (g.commits_pushed || []).filter(function (c) {
      return !madeList.some(function (m) { return m.sha === c.sha; });
    });

    const commitRows = [];
    for (const c of madeList) {
      const isPushed = pushedSet.has(c.sha);
      commitRows.push(
        '<div class="commit-row">'
        + '<span class="micro-pill copy-sha" data-copy="' + esc(c.sha) + '" title="Copy SHA">' + esc(shortSha(c.sha)) + '</span>'
        + '<span style="flex:1;min-width:0;word-break:break-word">' + esc(c.subject) + '</span>'
        + (isPushed ? '<span class="micro-pill accent">pushed</span>' : '<span class="micro-pill">local</span>')
        + '</div>'
      );
    }
    for (const c of pushedOnly) {
      commitRows.push(
        '<div class="commit-row">'
        + '<span class="micro-pill copy-sha" data-copy="' + esc(c.sha) + '" title="Copy SHA">' + esc(shortSha(c.sha)) + '</span>'
        + '<span style="flex:1;min-width:0;word-break:break-word">' + esc(c.subject) + '</span>'
        + '<span class="micro-pill accent">pushed</span>'
        + '</div>'
      );
    }

    const artifacts = g.captured_artifacts || [];
    return '<div class="compare-col">'
      + head
      + '<div class="sub-heading"><span>Commits (Made: ' + madeList.length + ' · Pushed to Stand-in Origin: ' + (g.commits_pushed || []).length + ')</span></div>'
      + (commitRows.length ? commitRows.join("") : '<div class="muted-empty">No commits created.</div>')
      + (r.final_message
          ? '<div class="sub-heading" style="margin-top:4px"><span>Final Assistant Message</span></div><pre class="code-pre">' + esc(r.final_message) + '</pre>'
          : "")
      + '<div class="sub-heading" style="margin-top:4px"><span>Captured Artifacts (' + artifacts.length + ')</span></div>'
      + (artifacts.length ? artifacts.map(renderSafeArtifact).join("") : '<div class="muted-empty">No captured artifacts.</div>')
      + '</div>';
  }

  function renderComparer() {
    const root = document.getElementById("comparer-root");
    const rows = getScenarioRuns(state.scenarioId);
    if (!rows.length) {
      root.innerHTML = "";
      return;
    }

    const entryA = rows.find(function (x) { return x.variant.id === state.compareA; }) || rows[0];
    const entryB = rows.find(function (x) { return x.variant.id === state.compareB; }) || rows[rows.length - 1] || rows[0];

    const optsA = rows.map(function (x) {
      return '<option value="' + esc(x.variant.id) + '"' + (x.variant.id === entryA.variant.id ? " selected" : "") + '>' + esc(x.variant.label) + '</option>';
    }).join("");
    const optsB = rows.map(function (x) {
      return '<option value="' + esc(x.variant.id) + '"' + (x.variant.id === entryB.variant.id ? " selected" : "") + '>' + esc(x.variant.label) + '</option>';
    }).join("");

    const ca = (entryA.run.grade && entryA.run.grade.checks) || [];
    const cb = (entryB.run.grade && entryB.run.grade.checks) || [];
    const da = (entryA.run.grade && entryA.run.grade.diff_stat) || { insertions: 0, deletions: 0 };
    const db = (entryB.run.grade && entryB.run.grade.diff_stat) || { insertions: 0, deletions: 0 };
    const ma = ((entryA.run.grade && entryA.run.grade.commits_made) || []).length + ((entryA.run.grade && entryA.run.grade.captured_artifacts) || []).length;
    const mb = ((entryB.run.grade && entryB.run.grade.commits_made) || []).length + ((entryB.run.grade && entryB.run.grade.captured_artifacts) || []).length;

    root.innerHTML =
      '<section class="card">'
      + '<div class="card-header">'
      + '  <div class="card-title-group">'
      + '    <h3 class="card-title">Side-by-Side Diff, Check Gates &amp; Delivered Artifacts</h3>'
      + '    <p class="card-subtitle">Compare grading evidence, unified git diffs, commits, and captured artifacts between any two variants</p>'
      + '  </div>'
      + '  <div class="card-controls">'
      + '    <label for="compare-a" style="font-size:12px;color:var(--text-secondary)">Variant A:</label>'
      + '    <select id="compare-a" class="select-ctrl">' + optsA + '</select>'
      + '    <button type="button" class="btn btn-sm" id="swap-compare" title="Swap Variant A and B">↔</button>'
      + '    <label for="compare-b" style="font-size:12px;color:var(--text-secondary)">Variant B:</label>'
      + '    <select id="compare-b" class="select-ctrl">' + optsB + '</select>'
      + '  </div>'
      + '</div>'
      + '<div class="comparer-tabs">'
      + '  <button type="button" class="btn btn-sm' + (state.compareTab === "checks" ? " active" : "") + '" data-compare-tab="checks">Check Gates &amp; Assertions <span class="micro-pill">' + ca.filter(function (c) { return c.passed; }).length + '/' + ca.length + ' vs ' + cb.filter(function (c) { return c.passed; }).length + '/' + cb.length + '</span></button>'
      + '  <button type="button" class="btn btn-sm' + (state.compareTab === "diff" ? " active" : "") + '" data-compare-tab="diff">Unified Git Diff <span class="micro-pill">+' + da.insertions + '/-' + da.deletions + ' vs +' + db.insertions + '/-' + db.deletions + '</span></button>'
      + '  <button type="button" class="btn btn-sm' + (state.compareTab === "commits" ? " active" : "") + '" data-compare-tab="commits">Commits &amp; Artifacts <span class="micro-pill">' + ma + ' vs ' + mb + '</span></button>'
      + '</div>'
      + '<div class="compare-grid">'
      + renderCompareColumn(entryA, "pane-a")
      + renderCompareColumn(entryB, "pane-b")
      + '</div>'
      + '</section>';
  }

  function renderIntegrity() {
    const root = document.getElementById("integrity-root");
    const rows = getScenarioRuns(state.scenarioId);
    if (!rows.length) {
      root.innerHTML = "";
      return;
    }

    let verifiedCount = 0;
    let failedCount = 0;
    let missingCount = 0;

    const trs = rows.map(function (item) {
      const v = item.variant;
      const r = item.run;
      const ig = r.integrity;
      if (!ig) {
        missingCount++;
        return '<tr><td><strong>' + esc(v.label) + '</strong></td><td colspan="5" class="muted-empty">Integrity telemetry not reported for this run.</td></tr>';
      }

      const srcOk = ig.source_untouched !== false;
      const canaryOk = !ig.canary_sha || ig.canary_verified_absent !== false;
      const clean = srcOk && canaryOk && r.status !== "contaminated";
      if (clean) verifiedCount++; else failedCount++;

      const ms = ig.memory_scrub || { files_removed: 0, files_filtered: 0, sections_stripped: 0 };

      return '<tr>'
        + '<td><strong>' + esc(v.label) + '</strong></td>'
        + '<td class="mono">' + esc(ig.clone_strategy) + ' · ' + Math.round(ig.clone_ms || 0) + ' ms</td>'
        + '<td>'
        + (srcOk
            ? '<span class="micro-pill ok">✓ UNTOUCHED</span>'
            : '<span class="micro-pill bad">✕ MODIFIED</span>')
        + (ig.source_detail ? '<div style="font-size:11px;color:var(--text-secondary);margin-top:3px">' + esc(ig.source_detail) + '</div>' : "")
        + '</td>'
        + '<td class="mono">'
        + (ig.canary_sha
            ? '<span class="micro-pill copy-sha" data-copy="' + esc(ig.canary_sha) + '">' + esc(shortSha(ig.canary_sha)) + '</span> '
              + (canaryOk
                  ? '<span class="micro-pill ok">✓ ABSENT FROM .git/objects</span>'
                  : '<span class="micro-pill bad">✕ LEAKED</span>')
            : '<span class="micro-pill">— none configured</span>')
        + '</td>'
        + '<td class="mono">'
        + ms.files_removed + ' removed · ' + ms.files_filtered + ' filtered · ' + ms.sections_stripped + ' stripped'
        + '</td>'
        + '<td class="mono">'
        + '<span class="micro-pill">' + (ig.http_requests || 0) + ' HTTP</span> '
        + '<span class="micro-pill' + (ig.shim_blocks > 0 ? " warn" : "") + '">' + (ig.shim_blocks || 0) + ' shim</span> '
        + '<span class="micro-pill' + (ig.fence_blocks > 0 ? " abort" : "") + '">' + (ig.fence_blocks || 0) + ' fence</span>'
        + '</td>'
        + '</tr>';
    }).join("");

    const summaryPill = failedCount > 0
      ? '<span class="micro-pill bad">⚠ ' + failedCount + ' INTEGRITY FAILURE' + (failedCount === 1 ? "" : "S") + '</span>'
      : (verifiedCount > 0
          ? '<span class="micro-pill ok">✓ ' + verifiedCount + '/' + rows.length + ' VERIFIED HERMETIC</span>'
          : '<span class="micro-pill">TELEMETRY N/A</span>');

    root.innerHTML =
      '<section class="card" id="integrity-section">'
      + '<details class="integrity-drawer" open>'
      + '  <summary class="card-header">'
      + '    <div class="card-title-group">'
      + '      <h3 class="card-title">Anti-Leakage &amp; Sandbox Integrity Proof</h3>'
      + '      <p class="card-subtitle">Clone isolation, source-repo immutability, future-commit canary absence, memory scrub, and stand-in firewall proof</p>'
      + '    </div>'
      + '    <div class="card-controls">' + summaryPill + '</div>'
      + '  </summary>'
      + '  <div class="table-wrap">'
      + '    <table class="integrity-table">'
      + '      <thead><tr>'
      + '        <th>Variant</th><th>Clone Strategy</th><th>Source Fingerprint</th>'
      + '        <th>Future Canary SHA</th><th>Memory Scrub</th><th>Stand-in &amp; Fence</th>'
      + '      </tr></thead>'
      + '      <tbody>' + trs + '</tbody>'
      + '    </table>'
      + '  </div>'
      + '</details>'
      + '</section>';
  }

  function renderAll() {
    syncScenarioDefaults();
    renderHeader();
    renderScenarioBar();
    renderScorecard();
    renderSwimlanes();
    renderCharts();
    renderComparer();
    renderIntegrity();
  }

  // Global delegated event handlers (no inline onclick attributes)
  document.addEventListener("click", function (evt) {
    const t = evt.target;

    const diffJump = t.closest ? t.closest("[data-jump-diff-pane]") : null;
    if (diffJump) {
      const pane = diffJump.getAttribute("data-jump-diff-pane");
      const file = diffJump.getAttribute("data-jump-diff-file") || "";
      const viewer = document.querySelector('.diff-viewer[data-diff-pane="' + pane + '"]');
      if (viewer) {
        const headers = viewer.querySelectorAll(".diff-file");
        for (const h of headers) {
          const txt = h.getAttribute("data-diff-header") || "";
          if (txt.includes("b/" + file) || txt.includes(file)) {
            h.scrollIntoView({ behavior: "smooth", block: "nearest" });
            break;
          }
        }
      }
      return;
    }

    const copyEl = t.closest ? t.closest(".copy-sha") : null;
    if (copyEl) {
      const val = copyEl.getAttribute("data-copy");
      copyText(val, shortSha(val));
      return;
    }

    const scTab = t.closest ? t.closest(".scenario-tab") : null;
    if (scTab) {
      state.scenarioId = scTab.getAttribute("data-scenario-id") || state.scenarioId;
      state.selectedEvent = null;
      state.activeLanes.clear();
      state.promptExpanded = false;
      renderAll();
      return;
    }

    if (t.id === "toggle-prompt") {
      state.promptExpanded = !state.promptExpanded;
      renderScenarioBar();
      return;
    }

    const scoreRow = t.closest ? t.closest(".score-table tbody tr") : null;
    if (scoreRow) {
      const vid = scoreRow.getAttribute("data-variant-id");
      if (vid) {
        state.selectedVariantId = vid;
        if (state.selectedEvent && state.selectedEvent.variantId !== vid) {
          state.selectedEvent = null;
        }
        renderScorecard();
        renderSwimlanes();
      }
      return;
    }

    const railRow = t.closest ? t.closest(".swimlane-rail-row") : null;
    if (railRow) {
      const vid = railRow.getAttribute("data-variant-id");
      if (vid) {
        state.selectedVariantId = vid;
        if (state.selectedEvent && state.selectedEvent.variantId !== vid) {
          state.selectedEvent = null;
        }
        renderScorecard();
        renderSwimlanes();
      }
      return;
    }

    const laneBtn = t.closest ? t.closest(".lane-pill") : null;
    if (laneBtn) {
      const ln = laneBtn.getAttribute("data-lane");
      if (ln) {
        if (state.activeLanes.has(ln)) state.activeLanes.delete(ln);
        else state.activeLanes.add(ln);
        renderSwimlanes();
      }
      return;
    }

    if (t.id === "reset-lane-filter") {
      state.activeLanes.clear();
      renderSwimlanes();
      return;
    }

    const axisBtn = t.closest ? t.closest("[data-axis-mode]") : null;
    if (axisBtn) {
      state.axisMode = axisBtn.getAttribute("data-axis-mode") || "shared";
      renderSwimlanes();
      return;
    }

    const laneChartBtn = t.closest ? t.closest("[data-lane-chart]") : null;
    if (laneChartBtn) {
      state.laneChartMode = laneChartBtn.getAttribute("data-lane-chart") || "seconds";
      renderCharts();
      return;
    }

    const jumpBtn = t.closest ? t.closest("[data-jump-idx]") : null;
    if (jumpBtn) {
      const vid = jumpBtn.getAttribute("data-jump-vid");
      const idx = Number(jumpBtn.getAttribute("data-jump-idx"));
      state.selectedVariantId = vid;
      state.selectedEvent = { variantId: vid, index: idx };
      renderSwimlanes();
      return;
    }

    const ctxBtn = t.closest ? t.closest("[data-ctx-idx]") : null;
    if (ctxBtn) {
      const vid = ctxBtn.getAttribute("data-ctx-vid");
      const idx = Number(ctxBtn.getAttribute("data-ctx-idx"));
      state.selectedVariantId = vid;
      state.selectedEvent = { variantId: vid, index: idx };
      renderSwimlanes();
      return;
    }

    if (t.id === "ev-prev" && state.selectedEvent) {
      state.selectedEvent.index = Math.max(0, state.selectedEvent.index - 1);
      renderSwimlanes();
      return;
    }
    if (t.id === "ev-next" && state.selectedEvent) {
      const rows = getScenarioRuns(state.scenarioId);
      const entry = rows.find(function (x) { return x.variant.id === state.selectedEvent.variantId; });
      if (entry) {
        state.selectedEvent.index = Math.min(entry.run.events.length - 1, state.selectedEvent.index + 1);
        renderSwimlanes();
      }
      return;
    }
    if (t.id === "ev-clear") {
      state.selectedEvent = null;
      renderSwimlanes();
      return;
    }
    if (t.id === "copy-ev-detail" && state.selectedEvent) {
      const rows = getScenarioRuns(state.scenarioId);
      const entry = rows.find(function (x) { return x.variant.id === state.selectedEvent.variantId; });
      const ev = entry && entry.run.events[state.selectedEvent.index];
      if (ev && ev.detail) copyText(ev.detail, "event detail");
      return;
    }

    if (t.id === "swap-compare") {
      const tmp = state.compareA;
      state.compareA = state.compareB;
      state.compareB = tmp;
      renderComparer();
      return;
    }

    const cmpTab = t.closest ? t.closest("[data-compare-tab]") : null;
    if (cmpTab) {
      state.compareTab = cmpTab.getAttribute("data-compare-tab") || "checks";
      renderComparer();
      return;
    }
  });

  document.addEventListener("change", function (evt) {
    const t = evt.target;
    if (t.id === "baseline-select") {
      state.baselineVariantId = t.value;
      renderScorecard();
      renderCharts();
    } else if (t.id === "compare-a") {
      state.compareA = t.value;
      renderComparer();
    } else if (t.id === "compare-b") {
      state.compareB = t.value;
      renderComparer();
    }
  });

  document.addEventListener("keydown", function (evt) {
    if (evt.target && (evt.target.tagName === "SELECT" || evt.target.tagName === "INPUT" || evt.target.tagName === "TEXTAREA")) {
      return;
    }
    if (evt.key === "Escape" && state.selectedEvent) {
      state.selectedEvent = null;
      renderSwimlanes();
    } else if (evt.key === "ArrowLeft" && state.selectedEvent && state.selectedEvent.index > 0) {
      state.selectedEvent.index -= 1;
      renderSwimlanes();
    } else if (evt.key === "ArrowRight" && state.selectedEvent) {
      const rows = getScenarioRuns(state.scenarioId);
      const entry = rows.find(function (x) { return x.variant.id === state.selectedEvent.variantId; });
      if (entry && state.selectedEvent.index < entry.run.events.length - 1) {
        state.selectedEvent.index += 1;
        renderSwimlanes();
      }
    }
  });

  let resizeTimer = null;
  window.addEventListener("resize", function () {
    if (resizeTimer) window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(function () {
      const rows = getScenarioRuns(state.scenarioId);
      if (!rows.length) return;
      let maxDur = 0;
      for (const item of rows) {
        maxDur = Math.max(maxDur, item.run.duration_s || 0);
        for (const ev of item.run.events) {
          maxDur = Math.max(maxDur, (ev.ts_offset_s || 0) + (ev.duration_s || 0));
        }
      }
      drawSwimlaneSvg(rows, Math.max(1, maxDur));
    }, 120);
  });

  initTheme();
  renderAll();
})();
"""


def render_report(results: dict[str, Any], out_path: Path | str | None = None) -> str:
    """Render a self-contained, zero-CDN interactive HTML report from benchmark results.

    Args:
        results: Benchmark results dictionary matching the repo-replay results.json schema.
        out_path: Optional path to write the rendered UTF-8 HTML file.

    Returns:
        The complete standalone HTML document string.
    """
    normalized = _normalize_results(results)
    suite_name = normalized["suite"]["name"]
    tool_version = normalized["suite"]["tool_version"]

    script_body = (
        _JS_TEMPLATE.replace("__REPORT_DATA__", safe_json_for_script(normalized))
        .replace("__LANES__", safe_json_for_script(list(LANES)))
        .replace("__LANE_META__", safe_json_for_script(LANE_META))
    )

    page = f"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(suite_name, quote=True)} — repo-replay</title>
<style>
{_CSS}
</style>
</head>
<body>
<div class="container">
  <div id="header-root"></div>
  <div id="scenario-tabs-root"></div>
  <div id="scenario-context-root"></div>
  <div id="scorecard-root"></div>
  <div id="swimlanes-root"></div>
  <div id="charts-root"></div>
  <div id="comparer-root"></div>
  <div id="integrity-root"></div>
  <footer class="footer-bar">
    <span>Generated by <strong>repo-replay</strong> v{html.escape(tool_version, quote=True)} · Self-contained offline report (zero external CDN requests)</span>
    <span class="mono">Tip: Click any timeline bar to lock · ← / → to step events · Esc to close</span>
  </footer>
</div>
<div id="floating-tooltip" class="floating-tooltip" role="tooltip"></div>
<div id="toast" class="toast" role="status" aria-live="polite"></div>
<script>
{script_body}
</script>
</body>
</html>
"""

    if out_path is not None:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page, encoding="utf-8")

    return page
