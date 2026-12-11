"""Normalized behavioral event trace, lane classifier, and thrash detector."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any

# Canonical behavioral swimlane categories
LANES: tuple[str, ...] = (
    "read",
    "search",
    "mcp",
    "edit",
    "test",
    "git",
    "shell",
    "fence_block",
    "nudge",
    "compaction",
    "error",
    "message",
)

LANE_META: dict[str, dict[str, str]] = {
    "read": {"label": "Read / Inspect", "color": "#38bdf8"},
    "search": {"label": "Search / Grep", "color": "#60a5fa"},
    "mcp": {"label": "MCP / External Tool", "color": "#a78bfa"},
    "edit": {"label": "Edit / Write", "color": "#34d399"},
    "test": {"label": "Build / Test", "color": "#10b981"},
    "git": {"label": "Git / Commit / Push", "color": "#14b8a6"},
    "shell": {"label": "Shell / CLI", "color": "#94a3b8"},
    "fence_block": {"label": "Fence Blocked", "color": "#f97316"},
    "nudge": {"label": "Auto-Nudge", "color": "#eab308"},
    "compaction": {"label": "Context Compaction", "color": "#c084fc"},
    "error": {"label": "Error / Failure", "color": "#f87171"},
    "message": {"label": "Assistant Note", "color": "#cbd5e1"},
}

_TEST_CMD_RE = re.compile(
    r"\b(pytest|unittest|cargo\s+test|cargo\s+check|npm\s+test|pnpm\s+test|vitest|jest|go\s+test|make\s+test|ruff|mypy|tsc)\b",
    re.IGNORECASE,
)
_GIT_CMD_RE = re.compile(r"(^|\s|&&|\|)git\s+", re.IGNORECASE)
_SEARCH_CMD_RE = re.compile(r"\b(rg|ripgrep|grep|ag|fd|find|bfs)\b", re.IGNORECASE)
_READ_CMD_RE = re.compile(r"\b(cat|head|tail|sed\s+-n|ls|stat|wc)\b", re.IGNORECASE)


def classify_lane(tool: str, summary: str = "", ok: bool = True, explicit: str = "") -> str:
    """Classify a tool call or agent event into one canonical behavioral lane."""
    if explicit in LANE_META:
        return explicit
    t = (tool or "").strip().lower()
    s = (summary or "").strip()

    if "fence" in t or t == "blocked":
        return "fence_block"
    if "nudge" in t:
        return "nudge"
    if "compact" in t:
        return "compaction"
    if t.startswith("mcp__") or t.startswith("mcp:") or "mcp" in t:
        return "mcp"
    if t in {"read", "read_file", "view_file", "open_file", "cat"}:
        return "read"
    if t in {"grep", "glob", "grep_search", "find_by_name", "search", "ripgrep", "list_dir"}:
        return "search"
    if t in {
        "edit",
        "write",
        "write_file",
        "edit_file",
        "multi_edit",
        "apply_patch",
        "notebookedit",
        "replace_file_content",
    }:
        return "edit"
    if t in {"bash", "shell", "run_command", "exec", "terminal", "command"}:
        if _TEST_CMD_RE.search(s):
            return "test" if ok else "error"
        if _GIT_CMD_RE.search(s):
            return "git" if ok else "error"
        if _SEARCH_CMD_RE.search(s):
            return "search"
        if _READ_CMD_RE.search(s):
            return "read"
        return "shell" if ok else "error"
    if t in {"assistant", "message", "text", "result"}:
        return "message"
    if not ok:
        return "error"
    return "shell"


@dataclass
class ReplayEvent:
    """One normalized behavioral event along a run's timeline."""

    ts_offset_s: float
    duration_s: float
    lane: str
    tool: str
    summary: str
    ok: bool = True
    turn: int = 1
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    detail: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReplayEvent":
        return cls(
            ts_offset_s=float(data.get("ts_offset_s", 0.0)),
            duration_s=float(data.get("duration_s", 0.0)),
            lane=str(data.get("lane", "shell")),
            tool=str(data.get("tool", "")),
            summary=str(data.get("summary", "")),
            ok=bool(data.get("ok", True)),
            turn=int(data.get("turn", 1)),
            tokens_in=int(data.get("tokens_in", 0)),
            tokens_out=int(data.get("tokens_out", 0)),
            cache_read_tokens=int(data.get("cache_read_tokens", 0)),
            cost_usd=float(data.get("cost_usd", 0.0)),
            detail=str(data.get("detail", "")),
            meta=dict(data.get("meta") or {}),
        )


def write_trace(path: Path, events: list[ReplayEvent]) -> None:
    """Persist normalized events as compact JSONL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")


def read_trace(path: Path) -> list[ReplayEvent]:
    """Load normalized events from JSONL."""
    if not path.is_file():
        return []
    events: list[ReplayEvent] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            events.append(ReplayEvent.from_dict(json.loads(line)))
    return events


def detect_thrash_loops(events: list[ReplayEvent]) -> list[dict[str, Any]]:
    """Detect repeated failing commands, fence-retry loops, or edit-fail-edit thrash."""
    loops: list[dict[str, Any]] = []
    # 1. Repeated identical failing summaries (2+ consecutive or 3+ total failures on same action)
    fail_counts: dict[str, list[float]] = {}
    for ev in events:
        if not ev.ok or ev.lane in ("error", "fence_block"):
            sig = f"{ev.lane}:{ev.tool}:{ev.summary.strip()[:80]}"
            fail_counts.setdefault(sig, []).append(ev.ts_offset_s)
    for sig, times in fail_counts.items():
        if len(times) >= 2:
            loops.append(
                {
                    "kind": "repeated_failure",
                    "signature": sig,
                    "count": len(times),
                    "first_s": round(times[0], 2),
                    "last_s": round(times[-1], 2),
                }
            )

    # 2. Edit -> Test(fail) -> Edit -> Test(fail) oscillation
    edit_fail_streak = 0
    streak_start = 0.0
    for ev in events:
        if ev.lane == "test" and not ev.ok:
            if edit_fail_streak == 0:
                streak_start = ev.ts_offset_s
            edit_fail_streak += 1
        elif ev.lane == "test" and ev.ok:
            if edit_fail_streak >= 3:
                loops.append(
                    {
                        "kind": "test_fail_streak",
                        "signature": f"{edit_fail_streak} consecutive failing test runs",
                        "count": edit_fail_streak,
                        "first_s": round(streak_start, 2),
                        "last_s": round(ev.ts_offset_s, 2),
                    }
                )
            edit_fail_streak = 0
    if edit_fail_streak >= 3:
        loops.append(
            {
                "kind": "test_fail_streak",
                "signature": f"{edit_fail_streak} consecutive failing test runs (unresolved)",
                "count": edit_fail_streak,
                "first_s": round(streak_start, 2),
                "last_s": round(events[-1].ts_offset_s if events else streak_start, 2),
            }
        )
    return loops


def summarize_trace(events: list[ReplayEvent]) -> dict[str, Any]:
    """Compute aggregate token, cost, lane time, and behavioral metrics."""
    lane_counts: dict[str, int] = {}
    lane_seconds: dict[str, float] = {}
    total_in = 0
    total_out = 0
    total_cache = 0
    total_cost = 0.0
    fence_blocks = 0
    nudges = 0
    compactions = 0
    errors = 0
    max_turn = 1

    for ev in events:
        lane_counts[ev.lane] = lane_counts.get(ev.lane, 0) + 1
        lane_seconds[ev.lane] = round(lane_seconds.get(ev.lane, 0.0) + max(ev.duration_s, 0.0), 3)
        total_in += ev.tokens_in
        total_out += ev.tokens_out
        total_cache += ev.cache_read_tokens
        total_cost += ev.cost_usd
        max_turn = max(max_turn, ev.turn)
        if ev.lane == "fence_block":
            fence_blocks += 1
        elif ev.lane == "nudge":
            nudges += 1
        elif ev.lane == "compaction":
            compactions += 1
        elif ev.lane == "error" or not ev.ok:
            errors += 1

    thrash_loops = detect_thrash_loops(events)
    cache_denom = total_in + total_cache
    cache_hit_ratio = round(total_cache / cache_denom, 4) if cache_denom > 0 else 0.0

    return {
        "event_count": len(events),
        "turns": max_turn,
        "lane_counts": lane_counts,
        "lane_seconds": lane_seconds,
        "tokens_in": total_in,
        "tokens_out": total_out,
        "cache_read_tokens": total_cache,
        "cache_hit_ratio": cache_hit_ratio,
        "cost_usd": round(total_cost, 6),
        "fence_blocks": fence_blocks,
        "nudges": nudges,
        "compactions": compactions,
        "errors": errors,
        "thrash_loops": thrash_loops,
        "thrash_count": len(thrash_loops),
    }
